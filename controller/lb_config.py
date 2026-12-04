'''
Controller Settings
Everything that changes between demo runs is read from environment variables here, so nothing in the
controller code has to be edited to try a different policy, weights or rate limit

    LB_POLICY=round_robin | least_connections | weighted_round_robin     (default round_robin)
    LB_WEIGHTS=h1=3,h2=1,h3=1,h4=1                                         (default every backend weight 1)
    LB_RATE_KBPS=2000                                                      (per client limit in kbit/s, 0 turns it off)
    LB_RATE_BURST_KB=100                                                   (how much a client can burst above the limit, in kilobits)

Example:  LB_POLICY=weighted_round_robin LB_WEIGHTS=h1=3 osken-manager controller/lb_app.py
'''

import os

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
