'''
Controller Settings
Everything that changes between demo runs is read from environment variables here, so nothing in the
controller code has to be edited to try a different policy, weights or rate limit

    LB_POLICY=round_robin | least_connections | weighted_round_robin     (default round_robin)
    LB_WEIGHTS=h1=3,h2=1,h3=1,h4=1                                         (default every backend weight 1)
    LB_RATE_KBPS=2000                                                      (per client limit in kbit/s, 0 turns it off)
    LB_RATE_BURST_KB=100                                                   (how much a client can burst above the limit, in kilobits)
    LB_ID=1                                                                (1, 2, ... starts this controller as one of several load balancers, 0 = single, default)
    LB_COUNT=2                                                             (how many load balancers there are when LB_ID is set)

Example:  LB_POLICY=weighted_round_robin LB_WEIGHTS=h1=3 osken-manager controller/lb_app.py
'''

import os

from lb_net import WEB_PORT, WS_PORT

VALID_POLICIES = ("round_robin", "least_connections", "weighted_round_robin")


def read_policy() -> str:
    policy = os.environ.get("LB_POLICY", "round_robin").strip()
    return policy if policy in VALID_POLICIES else "round_robin"


def read_weights() -> dict:
    '''
    Turns "h1=3,h2=1" into {"h1": 3, "h2": 1}, anything that is not name=positive number is skipped
    '''
    weights = {}
    for part in os.environ.get("LB_WEIGHTS", "").split(","):
        name, _, value = part.partition("=")
        if name.strip() and value.strip().isdigit() and int(value) > 0:
            weights[name.strip()] = int(value)
    return weights


def read_int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value.isdigit() else default


RATE_LIMIT_KBPS = read_int("LB_RATE_KBPS", 0)
RATE_BURST_KB = read_int("LB_RATE_BURST_KB", 100)


# The services the VIP offers, {name, port, idle timeout}. Every service runs on every backend host (h1-h4)
# The websocket connections are long lived, so their rules get a longer idle timeout than a web request's
SERVICES = [
    {"name": "web", "port": WEB_PORT, "idle_timeout": 10},
    {"name": "ws", "port": WS_PORT, "idle_timeout": 30},
]

# Several load balancers: LB_ID picks which one this process is, they find each other with UDP heartbeats
# on localhost (HEARTBEAT_BASE_PORT + id). 0 means one load balancer on its own, nothing changes
LB_ID = read_int("LB_ID", 0)
LB_COUNT = max(read_int("LB_COUNT", 2), 1)
HEARTBEAT_BASE_PORT = 7000
HEARTBEAT_INTERVAL = 0.5        # Seconds between heartbeats
HEARTBEAT_TIMEOUT = 2.0         # A load balancer is considered dead after this long without one
