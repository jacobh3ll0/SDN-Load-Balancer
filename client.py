#!/usr/bin/env python3
"""
Load generator for HGSH-SDN. Runs inside a Mininet client host.

Every request opens a NEW TCP connection, so every request is a new
connection for the load balancer to assign.

    python3 client.py                         # 1 request, print who served it
    python3 client.py --duration 30 -c 10     # 10 parallel workers for 30 s
    python3 client.py --requests 200 -c 4     # 200 requests total
    python3 client.py --path "/blob?kb=512" -c 20 --duration 30   # heavy, uses real bandwidth
    python3 client.py --method POST --path /work -c 20 --duration 30   # slow, each request holds a backend for 2 s

Prints one line per second (requests, errors, which backends answered) and
a summary at the end.
"""
import argparse
import http.client
import json
import signal
import threading
import time
from collections import Counter

from lb_net import VIP   # same address the controller uses, 10.0.0.100 unless LB_SUBNET is set

p = argparse.ArgumentParser()
p.add_argument('--vip', default=VIP)
p.add_argument('--port', type=int, default=80)
p.add_argument('--path', default='/')
p.add_argument('--method', default='GET', choices=['GET', 'POST'],
               help='POST is needed for /work')
p.add_argument('--data', default='{}',
               help='JSON body sent with POST requests')
p.add_argument('--duration', type=float, default=0,
               help='seconds to run (0 = use --requests)')
p.add_argument('--requests', type=int, default=1,
               help='total requests when --duration is 0')
p.add_argument('-c', '--concurrency', type=int, default=1)
p.add_argument('--delay', type=float, default=0.0,
               help='pause between requests per worker, seconds')
p.add_argument('--timeout', type=float, default=3.0)
p.add_argument('--quiet', action='store_true', help='no per-second lines')
args = p.parse_args()

lock = threading.Lock()
stop = threading.Event()
ok_by_backend = Counter()
errors = Counter()
second = {'ok': 0, 'err': 0, 'bytes': 0, 'backends': Counter()}
totals = {'sent': 0, 'bytes': 0, 'latency': 0.0}


def one_request():
    start = time.time()
    conn = http.client.HTTPConnection(args.vip, args.port,
                                      timeout=args.timeout)
    try:
        headers = {'Connection': 'close'}
        body = None
        if args.method == 'POST':
            headers['Content-Type'] = 'application/json'
            body = args.data
        conn.request(args.method, args.path, body=body, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        backend = resp.getheader('X-Backend')
        if backend is None and body[:1] == b'{':
            backend = json.loads(body).get('backend')
        return resp.status, backend or '?', len(body), time.time() - start
    finally:
        conn.close()


def take_ticket():
    with lock:
        if stop.is_set():
            return False
        if args.duration <= 0 and totals['sent'] >= args.requests:
            return False
        totals['sent'] += 1
        return True


def worker():
    while take_ticket():
        try:
            status, backend, size, latency = one_request()
            with lock:
                if status == 200:
                    ok_by_backend[backend] += 1
                    second['ok'] += 1
                    second['backends'][backend] += 1
                    totals['latency'] += latency
                else:
                    errors['HTTP %d' % status] += 1
                    second['err'] += 1
                second['bytes'] += size
                totals['bytes'] += size
            if args.requests == 1 and args.duration <= 0:
                print('HTTP %d from %s in %.0f ms' % (status, backend,
                                                      latency * 1000))
        except Exception as e:
            with lock:
                errors[e.__class__.__name__] += 1
                second['err'] += 1
        if args.delay:
            time.sleep(args.delay)


def reporter():
    t0 = time.time()
    while not stop.wait(1.0):
        with lock:
            ok, err, nbytes = second['ok'], second['err'], second['bytes']
            spread = ' '.join('%s:%d' % kv for kv in
                              sorted(second['backends'].items()))
            second.update(ok=0, err=0, bytes=0, backends=Counter())
        if not args.quiet:
            print('[%5.1fs] ok=%-4d err=%-3d %7.1f kB/s  %s' % (
                time.time() - t0, ok, err, nbytes / 1024.0, spread),
                flush=True)


def main():
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    single = args.duration <= 0 and args.requests == 1
    workers = [threading.Thread(target=worker, daemon=True)
               for _ in range(max(1, args.concurrency))]
    rep = None
    if not single:
        rep = threading.Thread(target=reporter, daemon=True)
        rep.start()
    t0 = time.time()
    for w in workers:
        w.start()
    try:
        deadline = t0 + args.duration if args.duration > 0 else None
        while any(w.is_alive() for w in workers):
            if deadline and time.time() >= deadline:
                stop.set()
            time.sleep(0.1)
    except KeyboardInterrupt:
        stop.set()
    stop.set()
    for w in workers:
        w.join(args.timeout + 1)
    if single:
        if errors:
            print('Request failed: %s' % ', '.join(errors))
        return

    elapsed = time.time() - t0
    ok = sum(ok_by_backend.values())
    err = sum(errors.values())
    print('\n--- %d requests in %.1fs (%.1f req/s), %d ok, %d failed ---'
          % (ok + err, elapsed, (ok + err) / max(elapsed, 0.001), ok, err))
    for backend, n in sorted(ok_by_backend.items()):
        print('  %-6s %6d  %5.1f%%  %s' % (backend, n, 100.0 * n / max(ok, 1),
                                          '#' * int(40.0 * n / max(ok, 1))))
    if ok:
        print('  average latency %.1f ms, %.1f kB/s'
              % (1000 * totals['latency'] / ok,
                 totals['bytes'] / 1024.0 / max(elapsed, 0.001)))
    for e, n in errors.most_common():
        print('  error %-24s %d' % (e, n))


if __name__ == '__main__':
    main()
