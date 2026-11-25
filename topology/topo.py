'''
Mininet Topology for SDN Load Balancer
This file basically builds the single switch with the backends and clients that get attached to it

Launch Topology:        sudo .venv/bin/python topology/topo.py
To Close:               exit
'''

import os
import sys
import time
from mininet.cli import CLI
from mininet.link import TCLink
from mininet.log import info, setLogLevel
from mininet.net import Mininet
from mininet.node import OVSKernelSwitch, RemoteController
from mininet.topo import Topo

# Need to set up the project root so our paths work no matter where we launch the script from
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_SCRIPT = os.path.join(PROJECT_ROOT, "services", "backend.py")

class LoadBalancerTopo(Topo):
    def __init__(self, **opts):
        super().__init__(**opts)

        # Switch will drop packets until the controller is connected
        s1 = self.addSwitch("s1", protocols="OpenFlow13", failMode="secure")

        # Set up 4 backend servers for now, they're on ports 1-4 of s1
        for i in range(1, 5):
            host = self.addHost(f"h{i}", ip=f"10.0.0.{i}/24")
            self.addLink(host, s1, port2=i)

        # Set up 2 clients on ports 5-6 of s1
        # Ik that this is a copy of the above but its just so that im seperating the clients from the servers
        for i in range (5, 7):
            host = self.addHost(f"h{i}", ip=f"10.0.0.{i}/24")
            self.addLink(host, s1, port2=i)

TOPOS = {"lb_topo": (lambda: LoadBalancerTopo())}

def run():
    topo = LoadBalancerTopo()
    # Raw OpenFlow 1.3 TCP socket to our external OS-Ken process only
    # all backend selection, Proxy ARP, and flow-rule updates are implemented manually in controller/lb_app.py.
    net = Mininet(
        topo=topo,
        controller=lambda name: RemoteController(name, ip="127.0.0.1", port=6653),
        switch=OVSKernelSwitch,
        link=TCLink,
        autoSetMacs=True,
    )

    net.start()

    # Expose s1 local interface in 10.0.0.0/24 so we can do the health checks
    s1 = net.get("s1")
    s1.cmd("ifconfig s1 10.0.0.254/24 up")

    # Launch Flask webservers on each backend
    backends = [net.get(f"h{i}") for i in range(1, 5)]
    info("*** Starting backend servers on h1-h4\n")
    for host in backends:
        cmd = f'"{sys.executable}" "{BACKEND_SCRIPT}" {host.name} > /tmp/{host.name}.log 2>&1 &'
        host.cmd(cmd)

    time.sleep(1)
    info("*** Topology ready. Virtual IP for controller is 10.0.0.100\n")

    CLI(net)

    info("*** Stopping backend servers and cleaning up network\n")
    for host in backends:
        host.cmd("pkill -f backend.py")
    net.stop()

if __name__ == "__main__":
    setLogLevel("info")
    run()