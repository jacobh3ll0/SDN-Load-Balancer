'''
Core SDN Load Balancer Controller

This exposes the virtual IP (10.0.0.100) to clients by answering their ARP requests on a virtual MAC
It then selects a healthy backend from the pool and rewrites the destination IP and MAC to that backend
Also Handles the health checking of the backends and updates their health status in the pool
'''
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from os_ken.lib.packet import ether_types, ethernet, packet
from os_ken.ofproto import ofproto_v1_3

from health import HealthChecker
from policies import Backend, ServerPool

class SDNLoadBalancer(app_manager.OSKenApp):
    '''
    SDN Load Balancer Controller
    '''
    # Force OpenFlow 1.3
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mac_to_port = {}  # {dpid: {mac: port}} for each switch

        # Backends h1-h4, mininet autoSetMacs makes h<i> MAC 00:00:00:00:00:0<i> and the topology puts h<i> on port i
        backends = [Backend(f"h{i}", f"10.0.0.{i}", f"00:00:00:00:00:0{i}", i) for i in range(1, 5)]
        self.pool = ServerPool(backends, policy="round_robin")
        self.health = HealthChecker(self.pool, self.logger, on_change=self.on_backend_change)

        self.datapath = None  # Gets set when s1 connects, we need it to send the flow deletions from the health checker

    # Switch Connection Setup
    # This @ thing basically tells the controller to run this function when the switch connects
    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def on_switch_connected(self, ev):
        '''
        Runs once when s1 connects
        '''
        datapath = ev.msg.datapath              # Represents the s1 switch
        self.datapath = datapath
        ofproto = datapath.ofproto              # OpenFlow protocol version
        parser = datapath.ofproto_parser        # OpenFlow message parser

        # Empty OFPMatch() matches every packet that didnt hit a higher priority rule
        # OFPCML_NO_BUFFER forces s1 to send the full raw packet bytes to our controller.
        catch_all_match = parser.OFPMatch()
        send_to_controller = [parser.OFPActionOutput(ofproto.OFPP_CONTROLLER, ofproto.OFPCML_NO_BUFFER)]

        self.install_rule(datapath, priority=0, match=catch_all_match, actions=send_to_controller)
        self.logger.info("*** Switch %s connected, catch-all rule installed", datapath.id)

        # Start the health checks once the switch is up since the backends can only be reached through it
        self.health.start()

    @set_ev_cls(ofp_event.EventOFPPortStatus, MAIN_DISPATCHER)
    def on_port_status(self, ev):
        '''
        s1 tells us when a port goes up or down, if a backend's link drops we pull it out of the pool right away
        When it comes back up we dont just trust it, it has to pass the health checks first
        '''
        msg = ev.msg
        ofproto = msg.datapath.ofproto
        port_no = msg.desc.port_no
        link_down = bool(msg.desc.state & ofproto.OFPPS_LINK_DOWN)

        backend = self.pool.get_by_port(port_no)
        if backend is None:
            return

        if link_down or msg.reason == ofproto.OFPPR_DELETE:
            self.health.mark_down_now(backend.ip, f"port {port_no} link down")
        else:
            self.logger.info("*** Port %s (%s) link is up, waiting on health checks", port_no, backend.name)

    # Error Recovery
    def on_backend_change(self, backend, healthy):
        '''
        The health checker calls this whenever a backend flips between healthy and unhealthy
        Down: clear the flows pointing at it and complain if the pool is empty
        Up: nothing to install, select_backend picks it up again for new connections
        '''
        remaining = len(self.pool.get_healthy_backends())

        if not healthy:
            self.remove_backend_flows(backend)
            if remaining == 0:
                self.logger.error("*** POOL: no healthy backends left, new connections cannot be served")
            else:
                self.logger.info("*** POOL: %s removed, %d of %d backends still healthy", backend.name, remaining, len(self.pool.order))
        else:
            self.logger.info("*** POOL: %s rejoined, %d of %d backends healthy", backend.name, remaining, len(self.pool.order))

    def remove_backend_flows(self, backend):
        '''
        Deletes every flow on s1 that sends traffic to or gets traffic from the backend's port
        Without this a client that is already pinned to the dead backend keeps getting sent to it
        Now their next packet misses the tables, goes to the controller and gets a new backend
        '''
        datapath = self.datapath
        if datapath is None:
            return
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        # Flows that output to the backend port (forward direction)
        # The match is empty so the out_port filter is what decides what gets deleted
        # The priority 0 catch-all is safe because it outputs to the controller, not this port
        to_backend = parser.OFPFlowMod(
            datapath=datapath, command=ofproto.OFPFC_DELETE,
            out_port=backend.port, out_group=ofproto.OFPG_ANY,
            match=parser.OFPMatch())
        datapath.send_msg(to_backend)

        # Flows for traffic coming in from the backend port (reverse direction)
        from_backend = parser.OFPFlowMod(
            datapath=datapath, command=ofproto.OFPFC_DELETE,
            out_port=ofproto.OFPP_ANY, out_group=ofproto.OFPG_ANY,
            match=parser.OFPMatch(in_port=backend.port))
        datapath.send_msg(from_backend)

        self.logger.info("*** Cleared flows for %s on port %s", backend.name, backend.port)

    def install_rule(self, datapath, priority, match, actions, idle_timeout=0, notify_on_expire=False):
        '''
        Sends a OFPFlowMod message to write a new forwarding rule into s1
        '''

        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        instructions = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS, actions)]
        flags = ofproto.OFPFF_SEND_FLOW_REM if notify_on_expire else 0

        flow_mod = parser.OFPFlowMod(
            datapath=datapath,
            priority=priority,
            match=match,
            instructions=instructions,
            idle_timeout=idle_timeout,
            flags=flags
        )
        datapath.send_msg(flow_mod)

    def forward_packet(self, datapath, in_port, actions, packet_bytes):
        '''
        Sends a packet out of s1 to specified port
        '''
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        packet_out = parser.OFPPacketOut(
            datapath=datapath,
            buffer_id=ofproto.OFP_NO_BUFFER,
            in_port=in_port,
            actions=actions,
            data=packet_bytes,
        )
        datapath.send_msg(packet_out)

    # L2 Mac-Learning Switch
    def learn_and_forward_l2(self, datapath, in_port, packet_bytes, eth):
        '''
        Learns source MAC
        port mappings and forwards normal L2 traffic at priority=5
        '''
        dpid = datapath.id
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        # Store which ports this source MAC arrived on
        self.mac_to_port.setdefault(dpid, {})
        self.mac_to_port[dpid][eth.src] = in_port

        # Look up the destination port
        # We flood all ports if we havent seen the dst MAC yet
        out_port = self.mac_to_port[dpid].get(eth.dst, ofproto.OFPP_FLOOD)
        actions = [parser.OFPActionOutput(out_port)]

        # Install a short lived L2 rule once both MACs are known, 
        # this lets future frames between the two hosts bypass the controller and go straight through s1
        if out_port != ofproto.OFPP_FLOOD:
            match = parser.OFPMatch(in_port=in_port, eth_dst=eth.dst, eth_src=eth.src)
            self.install_rule(datapath, priority=5, match=match, actions=actions, idle_timeout=30)

        self.forward_packet(datapath, in_port, actions, packet_bytes)

    # Main Packet Dispatcher
    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def on_packet_received(self, ev):
        '''
        This is the point where s1 sends a packet without a matched backend to the controller so it can handle it
        '''
        msg = ev.msg
        datapath = msg.datapath
        in_port = msg.match["in_port"]

        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)
        if eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return  # Ignore background Link Layer Discovery frames

        self.learn_and_forward_l2(datapath, in_port, msg.data, eth)