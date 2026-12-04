'''
Websocket Backend Service
The second service behind the VIP (port 8080). It is a small echo/counter service over a websocket, written with
the standard library only so there is nothing extra to install

Every connection belongs to a session (the client picks the id, /ws?session=alice). The session's message count lives in the
state store (services/state_store.py), not in this process, so when this backend dies the next one a client
connects to carries on from the same count. That handover is what the "session_resumed" event records

    ws://<vip>:8080/ws?session=<id>     the websocket, any text message is answered with the new count
    GET http://<vip>:8080/health        200, used by the controller's health checks

Run by hand with:  python3 services/ws_backend.py <hostname> [state store url]
'''

import base64
import hashlib
import json
import socket
import socketserver
import struct
import sys
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlparse

# services/ is on the path because this file is run as a script from it
from live_monitor.logging_helpers import generate_log, set_log_file

HOSTNAME = sys.argv[1] if len(sys.argv) > 1 else socket.gethostname()
STORE_URL = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:9000"
PORT = 8080
PING_EVERY = 5                  # Seconds of silence before we ping, also keeps the switch's rules for the connection alive
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"    # Fixed string from the websocket standard, used in the handshake

set_log_file(f"/tmp/{HOSTNAME}-events.jsonl")       # Same file the web service on this host writes to

local_sessions = {}             # Only used if the state store cannot be reached
local_lock = threading.Lock()


# State store access
def load_session(sid):
    '''
    Returns the stored state of a session, or None if it is new. Falls back to this process's own memory
    if the store is down, in that case the state dies with the backend and the log says so
    '''
    try:
        with urllib.request.urlopen(f"{STORE_URL}/session/{sid}", timeout=1.5) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
    except Exception:
        pass
    generate_log("store_unreachable", backend=HOSTNAME, session=sid)
    with local_lock:
        return local_sessions.get(sid)


def save_session(sid, state):
    with local_lock:
        local_sessions[sid] = state
    try:
        req = urllib.request.Request(f"{STORE_URL}/session/{sid}", data=json.dumps(state).encode(), method="PUT",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=1.5).read()
    except Exception:
        generate_log("store_unreachable", backend=HOSTNAME, session=sid)


# Websocket framing, only what a text echo needs
def send_frame(sock, opcode, payload=b""):
    '''
    Server frames are never masked. Length is 7 bits, or 2 or 8 extra bytes when it does not fit
    '''
    header = bytes([0x80 | opcode])
    if len(payload) < 126:
        header += bytes([len(payload)])
    elif len(payload) < 65536:
        header += bytes([126]) + struct.pack(">H", len(payload))
    else:
        header += bytes([127]) + struct.pack(">Q", len(payload))
    sock.sendall(header + payload)


def read_exact(sock, n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


def read_frame(sock):
    '''
    Returns (opcode, payload) for one frame from the client, client frames are always masked
    '''
    first, second = read_exact(sock, 2)
    opcode = first & 0x0F
    length = second & 0x7F
    if length == 126:
        length = struct.unpack(">H", read_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack(">Q", read_exact(sock, 8))[0]
    mask = read_exact(sock, 4) if second & 0x80 else b"\x00\x00\x00\x00"
    payload = bytearray(read_exact(sock, length))
    for i in range(length):
        payload[i] ^= mask[i % 4]
    return opcode, bytes(payload)


class WsHandler(socketserver.BaseRequestHandler):
    def read_request_head(self):
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 8192:
            chunk = self.request.recv(1024)
            if not chunk:
                return None
            data += chunk
        return data.split(b"\r\n\r\n")[0].decode(errors="replace")

    def http_reply(self, status, body):
        data = json.dumps(body).encode()
        self.request.sendall(f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n"
                             f"Connection: close\r\n\r\n".encode() + data)

    def handle(self):
        head = self.read_request_head()
        if head is None:
            return
        lines = head.split("\r\n")
        try:
            method, target, _ = lines[0].split(" ", 2)
        except ValueError:
            return
        headers = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:])}
        url = urlparse(target)

        if url.path == "/health":
            self.http_reply("200 OK", {"backend": HOSTNAME, "healthy": True})
            return
        if url.path != "/ws" or "sec-websocket-key" not in headers:
            self.http_reply("400 Bad Request", {"error": "connect a websocket to /ws?session=<id>"})
            return

        accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] + WS_GUID).encode()).digest()).decode()
        self.request.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                              f"Sec-WebSocket-Accept: {accept}\r\nX-Backend: {HOSTNAME}\r\n\r\n").encode())
        self.run_session(parse_qs(url.query).get("session", ["anonymous"])[0])

    def run_session(self, sid):
        peer = self.client_address
        client = f"{peer[0]}:{peer[1]}"
        sock = self.request
        sock.settimeout(PING_EVERY)

        # Load what the previous backend left behind, if any, and take the session over
        state = load_session(sid)
        resumed_from = None
        if state is None:
            state = {"owner": HOSTNAME, "count": 0, "moves": 0}
            generate_log("session_open", backend=HOSTNAME, session=sid, client=client)
        else:
            if state.get("owner") != HOSTNAME:
                resumed_from = state.get("owner")
                state["moves"] = state.get("moves", 0) + 1
                generate_log("session_resumed", backend=HOSTNAME, session=sid, client=client,
                             from_backend=resumed_from, count=state.get("count", 0))
            else:
                generate_log("session_open", backend=HOSTNAME, session=sid, client=client, reconnect=True)
            state["owner"] = HOSTNAME
        save_session(sid, state)

        try:
            send_frame(sock, 0x1, json.dumps({"event": "welcome", "backend": HOSTNAME, "session": sid,
                                              "count": state["count"], "resumed_from": resumed_from}).encode())
            while True:
                try:
                    opcode, payload = read_frame(sock)
                except socket.timeout:
                    send_frame(sock, 0x9)       # Quiet for a while, ping so the connection (and its rules on s1) stays alive
                    continue
                if opcode == 0x8:               # Close
                    send_frame(sock, 0x8)
                    break
                if opcode == 0x9:               # Ping from the client
                    send_frame(sock, 0xA, payload)
                elif opcode == 0x1:             # Text message, count it and tell the client the new number
                    state["count"] += 1
                    save_session(sid, state)
                    send_frame(sock, 0x1, json.dumps({"event": "echo", "backend": HOSTNAME, "session": sid,
                                                      "count": state["count"],
                                                      "msg": payload.decode(errors="replace")}).encode())
                    generate_log("ws_message", backend=HOSTNAME, session=sid, client=client, count=state["count"])
        except (ConnectionError, OSError):
            pass
        generate_log("session_closed", backend=HOSTNAME, session=sid, client=client, count=state["count"])


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    Server(("0.0.0.0", PORT), WsHandler).serve_forever()
