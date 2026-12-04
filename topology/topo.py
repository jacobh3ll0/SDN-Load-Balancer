'''
Mininet Topology for SDN Load Balancer
This file basically builds the single switch with the backends and clients that get attached to it

Launch Topology:        sudo .venv/bin/python topology/topo.py
To Close:               exit
'''

import glob
import os
import subprocess
import sys
import time
from functools import partial
from mininet.cli import CLI
from mininet.link import TCLink
from mininet.log import info, setLogLevel
from mininet.net import Mininet
from mininet.node import OVSKernelSwitch, OVSSwitch, RemoteController
from mininet.topo import Topo

# Need to set up the project root so our paths work no matter where we launch the script from
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_SCRIPT = os.path.join(PROJECT_ROOT, "services", "backend.py")
WS_BACKEND_SCRIPT = os.path.join(PROJECT_ROOT, "services", "ws_backend.py")
STATE_STORE_SCRIPT = os.path.join(PROJECT_ROOT, "services", "state_store.py")

# The addresses come from lb_net.py (repo root) so they match the controller and client.py
sys.path.insert(0, PROJECT_ROOT)
from lb_net import S1_IP, STATE_STORE_PORT, SUBNET, VIP, host_ip


def subnet_in_use(subnet: str) -> list[str]:
    '''
    Returns the addresses this machine already has in the lab's range, from the machine's own interfaces
    The health checks run on this machine, so if its real network uses the same range they get sent out the real
    network card instead of to s1, and something else (like your router, which is often 10.0.0.1) answers them
    Run before the topology is started, so anything found here is not ours
    '''
    out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, text=True).stdout
    return [line.split()[1] + " " + line.split()[3] for line in out.splitlines()
            if len(line.split()) > 3 and line.split()[3].startswith(subnet + ".")]

class LoadBalancerTopo(Topo):
    def __init__(self, **opts):
        super().__init__(**opts)

        # Switch will drop packets until the controller is connected
        s1 = self.addSwitch("s1", protocols="OpenFlow13", failMode="secure")

        # Set up 4 backend servers for now, they're on ports 1-4 of s1
        for i in range(1, 5):
            host = self.addHost(f"h{i}", ip=f"{host_ip(i)}/24")
            self.addLink(host, s1, port2=i)

        # Set up 2 clients on ports 5-6 of s1
        # Ik that this is a copy of the above but its just so that im seperating the clients from the servers
        for i in range (5, 7):
            host = self.addHost(f"h{i}", ip=f"{host_ip(i)}/24")
            self.addLink(host, s1, port2=i)

TOPOS = {"lb_topo": (lambda: LoadBalancerTopo())}

def start_lab():
    '''
    Builds and starts everything (switch, hosts, session store, both services on every backend)
    Returns what stop_lab needs. Split from run() so a script can drive the lab without the CLI
    '''
    # Warn before starting if this machine already uses the lab's range, see subnet_in_use
    clash = subnet_in_use(SUBNET)
    if clash:
        info(f"*** WARNING: this machine already has addresses in {SUBNET}.0/24: {', '.join(clash)}\n")
        info("*** The health checks will go out that network instead of to the backends, so the backends will look up when they are not.\n")
        info("*** Stop the controller and this script and start both again with a free range, e.g.  export LB_SUBNET=10.77.0\n")
        info("*** (if the only match is an s1 interface left from a crashed run, clear it with: sudo mn -c)\n")
    info(f"*** Using subnet {SUBNET}.0/24, VIP {VIP}\n")

    topo = LoadBalancerTopo()

    # WSL2 has no Open vSwitch kernel module, so the normal kernel switch hangs there
    # Start with LB_USERSPACE=1 to use the userspace datapath instead (also needs ovs-vswitchd running)
    userspace = os.environ.get("LB_USERSPACE") == "1"
    switch_class = partial(OVSSwitch, datapath="user") if userspace else OVSKernelSwitch

    # Throw away the logs from the last run so the live view only shows this one
    for old in glob.glob("/tmp/h*-events.jsonl") + glob.glob("/tmp/h*-requests.log") + glob.glob("/tmp/h*-ws.log"):
        os.remove(old)

    # Raw OpenFlow 1.3 TCP socket to our external OS-Ken process only
    # all backend selection, Proxy ARP, and flow-rule updates are implemented manually in controller/lb_app.py.
    net = Mininet(
        topo=topo,
        controller=None,
        switch=switch_class,
        link=TCLink,
        autoSetMacs=True,
    )

    # With LB_COUNT=2 (or more) s1 connects to that many load balancers, the first on port 6653, the next on 6654 ...
    # Start them with LB_ID=1, LB_ID=2 ..., see the README. Without it there is one controller like before
    lb_count = max(int(os.environ.get("LB_COUNT", "1") or 1), 1)
    for n in range(lb_count):
        net.addController(f"c{n}", controller=RemoteController, ip="127.0.0.1", port=6653 + n)
    info(f"*** Connecting s1 to {lb_count} load balancer controller(s), ports 6653-{6653 + lb_count - 1}\n")

    net.start()

    if userspace:
        # The userspace switch drops TCP from interfaces that have checksum offload on, so turn it off everywhere
        for node in list(net.hosts) + list(net.switches):
            for intf in node.intfNames():
                if intf != "lo":
                    node.cmd(f"ethtool -K {intf} tx off rx off sg off tso off gso off gro off")

    # Expose s1 local interface in the lab subnet so we can do the health checks
    s1 = net.get("s1")
    s1.cmd(f"ifconfig s1 {S1_IP}/24 up")

    # The session store the websocket backends keep their state in. It runs here (next to the controller), not in a
    # host, so it outlives any backend. The backends reach it through s1's address
    info(f"*** Starting the session state store on port {STATE_STORE_PORT}\n")
    state_store = subprocess.Popen([sys.executable, STATE_STORE_SCRIPT, str(STATE_STORE_PORT)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Launch both services on each backend: the Flask web service (port 80) and the websocket service (port 8080)
    backends = [net.get(f"h{i}") for i in range(1, 5)]
    info("*** Starting backend servers on h1-h4 (web on 80, websocket on 8080)\n")
    for host in backends:
        cmd = f'"{sys.executable}" "{BACKEND_SCRIPT}" {host.name} > /tmp/{host.name}.log 2>&1 &'
        host.cmd(cmd)
        cmd = f'"{sys.executable}" "{WS_BACKEND_SCRIPT}" {host.name} http://{S1_IP}:{STATE_STORE_PORT} > /tmp/{host.name}-ws.log 2>&1 &'
        host.cmd(cmd)

    time.sleep(1)
    info(f"*** Topology ready. Virtual IP for controller is {VIP}\n")

    return net, backends, state_store


def stop_lab(net, backends, state_store):
    info("*** Stopping backend servers and cleaning up network\n")
    for host in backends:
        host.cmd("pkill -f backend.py")      # Matches ws_backend.py too
    state_store.terminate()
    net.stop()


def run():
    net, backends, state_store = start_lab()
    CLI(net)
    stop_lab(net, backends, state_store)

if __name__ == "__main__":
    setLogLevel("info")
    run()