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

class SDNLoadBalancer(app_manager.OSKenApp):
    '''
    SDN Load Balancer Controller
    '''
    # Force OpenFlow 1.3
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mac_to_port = {}  # {dpid: {mac: port}} for each switch

    # Switch Connection Setup
    # This @ thing basically tells the controller to run this function when the switch connects
    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def on_switch_connected(self, ev):
        '''
        Runs once when s1 connects
        '''
        datapath = ev.msg.datapath              # Represents the s1 switch
        ofproto = datapath.ofproto              # OpenFlow protocol version
        parser = datapath.ofproto_parser        # OpenFlow message parser

        # Empty OFPMatch() matches every packet that didnt hit a higher priority rule
        # OFPCML_NO_BUFFER forces s1 to send the full raw packet bytes to our controller.
        catch_all_match = parser.OFPMatch()
        send_to_controller = [parser.OFPActionOutput(ofproto.OFPP_CONTROLLER, ofproto.OFPCML_NO_BUFFER)]

        self.install_rule(datapath, priority=0, match=catch_all_match, actions=send_to_controller)
        self.logger.info("*** Switch %s connected, catch-all rule installed", datapath.id)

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

    