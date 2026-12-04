'''
Session State Store
A tiny HTTP key/value service that keeps the websocket sessions' state outside of the backends
When a backend dies its sessions are not lost, the next backend a client lands on reads the state from here
and carries on where the dead one stopped

It runs on the same machine as the controller (topo.py starts it), so the backends reach it through
s1's own address (10.0.0.254 unless LB_SUBNET changes it) on port 9000

    GET /session/<id>       the stored state of one session, 404 if there is none
    PUT /session/<id>       replaces the state of one session (JSON body)
    GET /sessions           every session, for looking at it by hand
    GET /health             200, so it can be checked like the other services

Run by hand with:  python3 services/state_store.py [port]
'''

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = 9000

sessions = {}                   # {session id: state dict}
lock = threading.Lock()


class StoreHandler(BaseHTTPRequestHandler):
    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def session_id(self):
        prefix = "/session/"
        return self.path[len(prefix):] if self.path.startswith(prefix) and len(self.path) > len(prefix) else None

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"healthy": True, "sessions": len(sessions)})
        elif self.path == "/sessions":
            with lock:
                self.reply(200, dict(sessions))
        elif self.session_id():
            with lock:
                state = sessions.get(self.session_id())
            self.reply(200, state) if state is not None else self.reply(404, {"error": "no such session"})
        else:
            self.reply(404, {"error": "not found"})

    def do_PUT(self):
        sid = self.session_id()
        if not sid:
            self.reply(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            state = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self.reply(400, {"error": "body is not JSON"})
            return
        with lock:
            sessions[sid] = state
        self.reply(200, state)

    def log_message(self, *args):
        pass            # One line per message would drown everything else


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PORT
    ThreadingHTTPServer(("0.0.0.0", port), StoreHandler).serve_forever()
