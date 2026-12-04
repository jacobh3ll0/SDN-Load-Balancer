#!/usr/bin/env python3
"""
Websocket client for the second service (port 8080). Runs inside a Mininet client host.

Keeps one session open through the VIP, sends a message every second and prints which backend answered and the
session's message count. If the connection breaks (for example the backend was killed) it reconnects with the
same session id, so the load balancer sends it to a healthy backend and that backend continues the count from
the state store.

    h5 python3 ws_client.py --session alice       # runs until Ctrl+C
    h5 python3 ws_client.py --session alice --duration 60   # stops after a minute
    h5 python3 ws_client.py --interval 0.5

Output when a backend dies mid-session looks like:
    [  4.0s] h3  count=4
    [  5.0s] connection lost (timed out), reconnecting
    [  9.3s] resumed on h1 (was h3), count continues from 4
    [ 10.3s] h1  count=5
"""
import argparse
import base64
import json
import os
import socket
import struct
import time

from lb_net import VIP, WS_PORT

p = argparse.ArgumentParser()
p.add_argument('--vip', default=VIP)
p.add_argument('--port', type=int, default=WS_PORT)
p.add_argument('--session', default=None, help='session id, defaults to one made from the process id')
p.add_argument('--interval', type=float, default=1.0, help='seconds between messages')
p.add_argument('--duration', type=float, default=0, help='seconds to run, 0 = until Ctrl+C')
p.add_argument('--timeout', type=float, default=3.0, help='seconds to wait for an answer before giving up on a connection')
args = p.parse_args()

session = args.session or 'session-%d' % os.getpid()
t0 = time.time()


def say(text):
    print('[%5.1fs] %s' % (time.time() - t0, text), flush=True)


def read_exact(sock, n):
    data = b''
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError('closed by the other side')
        data += chunk
    return data


def send_text(sock, text):
    '''
    Client frames have to be masked, a random mask is fine
    '''
    payload = text.encode()
    mask = os.urandom(4)
    header = bytes([0x81])
    if len(payload) < 126:
        header += bytes([0x80 | len(payload)])
    else:
        header += bytes([0x80 | 126]) + struct.pack('>H', len(payload))
    sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def read_message(sock):
    '''
    Returns the next text message, answering pings on the way. Raises socket.timeout if nothing arrives in time
    '''
    while True:
        first, second = read_exact(sock, 2)
        opcode, length = first & 0x0F, second & 0x7F
        if length == 126:
            length = struct.unpack('>H', read_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack('>Q', read_exact(sock, 8))[0]
        payload = read_exact(sock, length)
        if opcode == 0x1:
            return json.loads(payload)
        if opcode == 0x9:
            sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))   # Empty pong
        if opcode == 0x8:
            raise ConnectionError('closed by the backend')


def connect():
    sock = socket.create_connection((args.vip, args.port), timeout=args.timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(('GET /ws?session=%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                  'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n' % (session, args.vip, key)).encode())
    head = b''
    while b'\r\n\r\n' not in head:
        chunk = sock.recv(1024)
        if not chunk:
            raise ConnectionError('closed during the handshake')
        head += chunk
    if b' 101 ' not in head.split(b'\r\n')[0]:
        raise ConnectionError('handshake refused: ' + head.split(b'\r\n')[0].decode())
    return sock, read_message(sock)


def main():
    deadline = time.time() + args.duration if args.duration > 0 else None
    last_backend, last_count = None, 0
    sock = None
    try:
        while deadline is None or time.time() < deadline:
            if sock is None:
                try:
                    sock, welcome = connect()
                except Exception as e:
                    say('could not connect (%s), retrying' % e.__class__.__name__)
                    time.sleep(1)
                    continue
                if welcome.get('resumed_from'):
                    say('resumed on %s (was %s), count continues from %d' % (
                        welcome['backend'], welcome['resumed_from'], welcome['count']))
                else:
                    say('connected to %s, session %s at count %d' % (welcome['backend'], session, welcome['count']))
                last_backend = welcome['backend']
            try:
                send_text(sock, 'hello from %s' % session)
                msg = read_message(sock)
                last_backend, last_count = msg['backend'], msg['count']
                say('%-4s count=%d' % (msg['backend'], msg['count']))
                time.sleep(args.interval)
            except (OSError, ConnectionError, ValueError) as e:
                say('connection lost (%s) while on %s, reconnecting' % (e.__class__.__name__, last_backend))
                try:
                    sock.close()
                except OSError:
                    pass
                sock = None
    except KeyboardInterrupt:
        pass
    print('session %s ended at count %d' % (session, last_count))


if __name__ == '__main__':
    main()
