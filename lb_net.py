'''
Network Addresses
The one place that decides which IP addresses the lab uses, so the controller, the topology and the client all agree

Default is 10.0.0.x (VIP 10.0.0.100). If your real network or VM already uses that range the lab clashes with it,
for example the controller's health checks to h1 (10.0.0.1) go out your real network card and your router answers them.
Set LB_SUBNET to the first three numbers of a range nothing else uses, in every terminal before starting anything:

    export LB_SUBNET=10.77.0

Then the VIP is 10.77.0.100, backends are 10.77.0.1-4, clients 10.77.0.5-6 and the switch's own address is 10.77.0.254
'''

import os
import re

DEFAULT_SUBNET = "10.0.0"


def read_subnet() -> str:
    subnet = os.environ.get("LB_SUBNET", DEFAULT_SUBNET).strip().rstrip(".")
    octets = subnet.split(".")
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){2}", subnet) or any(int(o) > 255 for o in octets):
        raise ValueError(f"LB_SUBNET must be the first three numbers of an address like 10.77.0, got '{subnet}'")
    return subnet


SUBNET = read_subnet()
VIP = f"{SUBNET}.100"           # Virtual IP that clients connect to
S1_IP = f"{SUBNET}.254"         # Address of s1's own interface, the controller's health checks come from here


def host_ip(i: int) -> str:
    '''
    IP of host h<i>, backends are h1-h4 and clients are h5-h6
    '''
    return f"{SUBNET}.{i}"


# Services the VIP offers, told apart by the TCP port the client connects to
WEB_PORT = 80                   # HTTP service (services/backend.py), also what the health checks call
WS_PORT = 8080                  # Websocket service (services/ws_backend.py)
STATE_STORE_PORT = 9000         # Shared session store the websocket backends keep their state in (services/state_store.py)
