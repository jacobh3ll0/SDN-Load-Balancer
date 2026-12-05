'''
Live view monitoring service
A flask based service that reads the logs written by all components on mininet
and shows the load balancer as it works in a browser

Run it outside of mininet (a normal terminal, same venv as the controller):
    python services/live_monitor/live-monitor.py
Then open http://localhost:8000

It reads /tmp/log.jsonl (written by the controller) and /tmp/h*-events.jsonl (written by each backend)
It never writes to them, so it can be started or restarted at any time
'''

import glob
import threading
import time
from collections import Counter, deque

from flask import Flask, jsonify, render_template

import logging_helpers

CONTROLLER_LOG = "/tmp/log.jsonl"
BACKEND_LOGS = "/tmp/h*-events.jsonl"

HISTORY_SECONDS = 60        # How much of the per second graph we keep
RATE_WINDOW = 5             # Requests per second is averaged over this many seconds
FEED_SIZE = 40              # Events shown in the feed
ASSIGNMENTS_KEPT = 100      # Recent connection assignments kept for the node view's dots
POLL_INTERVAL = 0.5         # How often the log files are checked for new lines
STALE_AFTER = 3.5           # Controller counts as offline if its last pool snapshot is older than this (seconds)
STORE_ERROR_GAP = 10        # store_unreachable events closer together than this share one feed row

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True # forces HTML files to be reloaded when THEY are saved


class Monitor:
    '''
    Keeps everything the page needs in memory and updates it from new log lines
    All access goes through the lock because the reader thread and the web requests run at the same time
    '''
    def __init__(self):
        self.lock = threading.Lock()
        self.offsets = {}                   # {log file path: how far we have read}
        self.pool = None                    # The newest pool_state event from the controller
        self.served = Counter()             # {backend name: requests it answered}
        self.per_second = {}                # {backend name: Counter({second: requests})} for the graph
        self.clients = {}                   # {client ip: {"requests": n, "rejected": n, "limited": bool, "dropped": n}}
        self.client_per_second = {}         # {client ip: Counter({second: requests})} for each client's req/s
        self.rejected = 0                   # Connections dropped because no backend was healthy
        self.feed = deque(maxlen=FEED_SIZE)
        self.run_started = 0                # time of the last "switch connected", earlier requests belong to an old run
        self.assignments = deque(maxlen=ASSIGNMENTS_KEPT)   # [{"time", "client", "backend"}] newest last, for the dots
        self.store_errors = {}              # {backend: (its ERROR feed row, count, time of the last one)}

    def client(self, ip):
        return self.clients.setdefault(ip, {"requests": 0, "rejected": 0, "limited": False, "dropped": 0})

    def poll_once(self):
        '''
        Reads whatever was added to the log files since the last call
        '''
        for path in [CONTROLLER_LOG] + sorted(glob.glob(BACKEND_LOGS)):
            events, self.offsets[path] = logging_helpers.read_log(path, self.offsets.get(path, 0))
            with self.lock:
                for event in events:
                    self.handle(event)

    def handle(self, e):
        '''
        Updates the state for one event, the feed only gets the ones that mean something to a person
        (a request event happens hundreds of times a second during a flood so those are only counted)
        '''
        name = e.get("event_name")
        when = e.get("time", time.time())
        if when < self.run_started:     # backend logs are never cleared, so skip old runs or a monitor restart re-counts them
            return

        if name == "pool_state":
            self.pool = e
        elif name == "request":
            backend = e.get("backend")
            self.served[backend] += 1
            self.per_second.setdefault(backend, Counter())[int(when)] += 1
            ip = e.get("client", "?:?").rsplit(":", 1)[0]          # "10.77.0.5:52998" -> "10.77.0.5"
            self.client(ip)["requests"] += 1
            self.client_per_second.setdefault(ip, Counter())[int(when)] += 1
        elif name == "conn_assigned":
            # Kept out of the feed (it would flood it), the node view draws a dot for each one instead
            self.assignments.append({"time": when, "client": e["client"].rsplit(":", 1)[0], "backend": e["backend"]})
        elif name == "conn_rejected":
            self.rejected += 1
            self.client(e["client"].rsplit(":", 1)[0])["rejected"] += 1
            self.add_feed(when, "rejected", f"{e['client']} dropped, no healthy backend")
        elif name == "backend_down":
            self.add_feed(when, "down", f"{self.where(e)} is DOWN ({e['healthy_count']} of {e['pool_size']} healthy)")
        elif name == "backend_up":
            self.add_feed(when, "up", f"{self.where(e)} is UP ({e['healthy_count']} of {e['pool_size']} healthy)")
        elif name == "client_limited":
            client = self.client(e["client"])
            client["limited"], client["dropped"] = True, e.get("dropped_packets", 0)
            self.add_feed(when, "limited", f"{e['client']} is over {e.get('kbps')} kbit/s, excess dropped")
        elif name == "client_ok":
            self.client(e["client"])["limited"] = False
            self.add_feed(when, "ok", f"{e['client']} is back under the limit")
        elif name == "meter_created":
            self.add_feed(when, "info", f"rate limit meter {e['meter']} created for {e['client']} ({e['kbps']} kbit/s)")
        elif name == "lb_master":
            self.add_feed(when, "master", f"load balancer {e['lb']} is now the master, new connections go to it")
        elif name == "lb_slave":
            self.add_feed(when, "slave", f"load balancer {e['lb']} joined as a backup")
        elif name == "session_resumed":
            self.add_feed(when, "resumed", f"session {e['session']} ({e['client']}) moved from {e.get('from_backend')} "
                                           f"to {e['backend']}, carried on at message {e.get('count', 0)}")
        elif name == "store_unreachable":
            # Logged once per websocket message while the store is down, so one outage is one row that counts up
            backend = e["backend"]
            row, count, last = self.store_errors.get(backend, (None, 0, 0))
            if when - last > STORE_ERROR_GAP:
                row, count = self.add_feed(when, "error", ""), 0
            count += 1
            row["text"] = f"{backend} can't reach the session store (failed {count}x, last for session {e['session']})"
            self.store_errors[backend] = (row, count, when)
        elif name == "switch_connected":
            self.run_started = when
            # A new run starts here (the controller clears its log on start), so forget the counts from the last one
            self.served.clear()
            self.per_second.clear()
            self.clients.clear()
            self.client_per_second.clear()
            self.assignments.clear()
            self.store_errors.clear()
            self.rejected = 0
            self.feed.clear()
            # With several load balancers this is written when the first one decides it starts a new run,
            # which can be before s1 has connected, then dpid is None
            self.add_feed(when, "info", f"switch s1 connected (dpid {e['dpid']})" if e.get("dpid") else "new run started")

    def add_feed(self, when, kind, text):
        row = {"time": when, "kind": kind, "text": text}
        self.feed.appendleft(row)
        return row

    @staticmethod
    def where(e):
        '''
        "web on h2" when the event names its service (each backend runs web and websockets, each with its own health
        checks, so one dead host gives two DOWN events), just "h2" from a controller that has a single service
        '''
        return f"{e['service']} on {e['backend']}" if e.get("service") else e["backend"]

    def snapshot(self):
        '''
        Builds the JSON the page shows, called once a second per open page
        '''
        now = time.time()
        with self.lock:
            pool = self.pool or {}
            online = bool(pool) and now - pool.get("time", 0) < STALE_AFTER

            # {backend name: {service name: healthy}}, so a card can show a websocket-only outage
            health = {}
            for service in pool.get("services", []):
                for sb in service["backends"]:
                    health.setdefault(sb["name"], {})[service["name"]] = sb["healthy"]

            backends = []
            for b in pool.get("backends", []):
                counts = self.per_second.get(b["name"], Counter())
                series = [counts.get(int(now) - age, 0) for age in range(HISTORY_SECONDS - 1, -1, -1)]
                # The newest second is still filling up, so the rate skips it
                recent = series[-RATE_WINDOW - 1:-1]
                backends.append({**b, "served": self.served[b["name"]], "series": series,
                                 "rps": round(sum(recent) / max(len(recent), 1), 1),
                                 "services": health.get(b["name"], {})})

            # Each client's req/s, over the same last RATE_WINDOW full seconds as the backends
            clients = []
            for ip, c in sorted(self.clients.items()):
                counts = self.client_per_second.get(ip, Counter())
                recent = [counts.get(int(now) - age, 0) for age in range(1, RATE_WINDOW + 1)]
                clients.append({"ip": ip, **c, "rps": round(sum(recent) / RATE_WINDOW, 1)})

            # Prune the per second counters so they dont grow forever
            for counts in list(self.per_second.values()) + list(self.client_per_second.values()):
                for second in [s for s in counts if s < int(now) - HISTORY_SECONDS - 5]:
                    del counts[second]

            return {
                "now": now,
                "controller_online": online,
                "policy": pool.get("policy"),
                "rate_kbps": pool.get("rate_kbps", 0),
                "limited": pool.get("limited", []),
                "backends": backends,
                "healthy": sum(1 for b in backends if b["healthy"]),
                "total_served": sum(self.served.values()),
                "rejected": self.rejected,
                "clients": clients,
                "feed": list(self.feed),
                "assignments": list(self.assignments),
            }


monitor = Monitor()


def read_logs_forever():
    while True:
        try:
            monitor.poll_once()
        except Exception as error:      # Never let a bad log line stop the monitor
            print("monitor read error:", error)
        time.sleep(POLL_INTERVAL)


@app.route("/")
def dashboard():
    return render_template("dashboard.html")


@app.route("/api/state")
def state():
    return jsonify(monitor.snapshot())


if __name__ == "__main__":
    threading.Thread(target=read_logs_forever, daemon=True).start()
    # threaded=True so several browsers can watch at once, no reloader because it would run the reader twice
    app.run(host="0.0.0.0", port=8000, threaded=True)
