'''
Core SDN Load Balancer Controller

This exposes the virtual IP (10.0.0.100) to clients by answering their ARP requests on a virtual MAC
It then selects a healthy backend from the pool and rewrites the destination IP and MAC to that backend
Also Handles the health checking of the backends and updates their health status in the pool
'''
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# Repo root, so "services.live_monitor" can be imported when started with osken-manager
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from os_ken.lib import hub
from os_ken.lib.packet import arp, ether_types, ethernet, ipv4, packet, tcp
from os_ken.ofproto import ofproto_v1_3
from services.live_monitor.logging_helpers import clear_file, generate_log

import lb_config
from health import HealthChecker
from lb_net import VIP, host_ip     # Virtual IP that clients connect to (10.0.0.100 unless LB_SUBNET changes it)
from policies import Backend, ServerPool

VMAC = "00:00:00:00:01:00"          # Virtual MAC we answer ARP requests for the VIP with
VIP_PORT = 80                       # Only TCP port 80 is load balanced
LB_PRIORITY = 10                    # Above the L2 learning rules (5), below nothing else we install
FLOW_IDLE_TIMEOUT = 10              # Seconds of silence before s1 removes a connection's rules
STATE_INTERVAL = 1                  # Seconds between pool snapshots written for the live view
METER_POLL_EVERY = 2                # Every this many snapshots we also ask s1 for the meter drop counters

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
        # Weights only matter for the weighted_round_robin policy, anything not listed in LB_WEIGHTS gets 1
        weights = lb_config.read_weights()
        backends = [Backend(f"h{i}", host_ip(i), f"00:00:00:00:00:0{i}", i, weights.get(f"h{i}", 1)) for i in range(1, 5)]
        self.pool = ServerPool(backends, policy=lb_config.read_policy())
        self.health = HealthChecker(self.pool, self.logger, on_change=self.on_backend_change)
        self.logger.info("*** Policy: %s, weights: %s", self.pool.policy, {b.name: b.weight for b in backends})
        self.logger.info("*** Addresses: VIP %s, backends %s (topology must use the same LB_SUBNET)", VIP, [b.ip for b in backends])

        self.datapath = None  # Gets set when s1 connects, we need it to send the flow deletions from the health checker

        # Which backend each open connection is pinned to, {(client ip, client tcp port): Backend}
        # Used so a repeated SYN doesnt get counted twice, and so flow removals can free the right backend
        self.connections = {}

        # Rate limiting, every client gets its own meter on s1 so one flooding client cant use up everyone elses share
        # 0 kbps means rate limiting is off
        self.rate_kbps = lb_config.RATE_LIMIT_KBPS
        self.client_meters = {}         # {client ip: meter id on s1}
        self.meter_dropped = {}         # {client ip: packets the meter has dropped so far}, so we can see when it grows
        self.limited_clients = set()    # Clients that were being dropped at the last meter check
        self.state_thread = None        # Green thread that writes the pool snapshots, started when s1 connects

        # Start the live view log fresh for this run, the old events belong to the last run
        clear_file()
        if self.rate_kbps > 0:
            self.logger.info("*** Rate limit: %d kbit/s per client (burst %d kbit)", self.rate_kbps, lb_config.RATE_BURST_KB)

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
        generate_log("switch_connected", dpid=datapath.id) # live-monitor

        # A switch that just (re)connected has no meters or old connections, so forget what we thought was installed
        self.client_meters.clear()
        self.meter_dropped.clear()
        self.limited_clients.clear()

        # Start the health checks once the switch is up since the backends can only be reached through it
        self.health.start()

        # Start writing the pool snapshots the live view reads, only once even if the switch reconnects
        if self.state_thread is None:
            self.state_thread = hub.spawn(self.publish_state_loop)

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
        generate_log("backend_up" if healthy else "backend_down", backend=backend.name,
                     healthy_count=remaining, pool_size=len(self.pool.order)) # live-monitor

        if not healthy:
            self.remove_backend_flows(backend)
            # Forget the connections pinned to it, the pool already reset its active count
            self.connections = {k: b for k, b in self.connections.items() if b is not backend}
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

    def install_rule(self, datapath, priority, match, actions, idle_timeout=0, notify_on_expire=False, cookie=0, meter_id=None):
        '''
        Sends a OFPFlowMod message to write a new forwarding rule into s1
        The cookie is just a tag we can read back later, the forward rules use it to store the backend port
        If a meter_id is given the packets go through that meter first and the ones over the limit are dropped
        '''

        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        instructions = [parser.OFPInstructionActions(ofproto.OFPIT_APPLY_ACTIONS, actions)]
        if meter_id is not None:
            # The meter instruction has to come before the actions so the drop happens before the packet is sent on
            instructions.insert(0, parser.OFPInstructionMeter(meter_id))
        flags = ofproto.OFPFF_SEND_FLOW_REM if notify_on_expire else 0

        flow_mod = parser.OFPFlowMod(
            datapath=datapath,
            cookie=cookie,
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

    # ARP Proxy
    def reply_to_vip_arp(self, datapath, in_port, request):
        '''
        Nobody owns the VIP so we answer the ARP request ourselves with the virtual MAC
        The reply is built by hand and sent back out the port the request came in on
        '''
        parser = datapath.ofproto_parser
        ofproto = datapath.ofproto

        reply = packet.Packet()
        reply.add_protocol(ethernet.ethernet(
            dst=request.src_mac, src=VMAC, ethertype=ether_types.ETH_TYPE_ARP))
        reply.add_protocol(arp.arp(
            opcode=arp.ARP_REPLY,
            src_mac=VMAC, src_ip=VIP,
            dst_mac=request.src_mac, dst_ip=request.src_ip))
        reply.serialize()

        # OFPP_IN_PORT means send it back out of whichever port in_port is
        actions = [parser.OFPActionOutput(ofproto.OFPP_IN_PORT)]
        self.forward_packet(datapath, in_port, actions, reply.data)
        self.logger.info("*** ARP: told %s that %s is at %s", request.src_ip, VIP, VMAC)

    # Rate Limiting
    def get_client_meter(self, datapath, client_ip):
        '''
        Returns the meter id for this client, making the meter on s1 the first time we see the client
        Returns None when rate limiting is off
        A meter is a counter on the switch that drops packets once the traffic goes over the rate
        Both of a client's rules (to the backend and back) share the same meter so it limits the whole conversation
        '''
        if self.rate_kbps <= 0:
            return None
        if client_ip in self.client_meters:
            return self.client_meters[client_ip]

        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        meter_id = len(self.client_meters) + 1
        # KBPS means the rate is in kbit/s, BURST means burst_size is how many kbit can go through above the rate, STATS keeps drop counters
        band = parser.OFPMeterBandDrop(rate=self.rate_kbps, burst_size=lb_config.RATE_BURST_KB)
        datapath.send_msg(parser.OFPMeterMod(
            datapath=datapath, command=ofproto.OFPMC_ADD,
            flags=ofproto.OFPMF_KBPS | ofproto.OFPMF_BURST | ofproto.OFPMF_STATS,
            meter_id=meter_id, bands=[band]))

        self.client_meters[client_ip] = meter_id
        self.meter_dropped[client_ip] = 0
        self.logger.info("*** RATE: meter %d created for %s (%d kbit/s)", meter_id, client_ip, self.rate_kbps)
        generate_log("meter_created", client=client_ip, meter=meter_id, kbps=self.rate_kbps) # live-monitor
        return meter_id

    def request_meter_stats(self):
        '''
        Asks s1 for the counters of every meter, the answer comes back in on_meter_stats
        '''
        datapath = self.datapath
        if datapath is None or not self.client_meters:
            return
        parser = datapath.ofproto_parser
        datapath.send_msg(parser.OFPMeterStatsRequest(datapath, 0, datapath.ofproto.OFPM_ALL))

    @set_ev_cls(ofp_event.EventOFPMeterStatsReply, MAIN_DISPATCHER)
    def on_meter_stats(self, ev):
        '''
        Compares each meter's dropped packet count with the last time we asked
        If it grew the client is being limited right now, if it stopped growing the client is back under the limit
        We only log when that changes so a long flood is not one log line per check
        '''
        meter_to_client = {meter: client for client, meter in self.client_meters.items()}

        for stat in ev.msg.body:
            client = meter_to_client.get(stat.meter_id)
            if client is None or not stat.band_stats:
                continue

            dropped = stat.band_stats[0].packet_band_count
            grew_by = dropped - self.meter_dropped.get(client, 0)
            self.meter_dropped[client] = dropped

            if grew_by > 0 and client not in self.limited_clients:
                self.limited_clients.add(client)
                self.logger.warning("*** RATE: %s is over %d kbit/s, dropping its excess traffic (%d packets so far)",
                                    client, self.rate_kbps, dropped)
                generate_log("client_limited", client=client, dropped_packets=dropped,
                             dropped_bytes=stat.band_stats[0].byte_band_count, kbps=self.rate_kbps) # live-monitor
            elif grew_by == 0 and client in self.limited_clients:
                self.limited_clients.discard(client)
                self.logger.info("*** RATE: %s is back under the limit", client)
                generate_log("client_ok", client=client, dropped_packets=dropped) # live-monitor

    # Live View
    def publish_state_loop(self):
        '''
        Runs forever in a green thread, once a second it writes the whole state of the pool to the log
        The live view reads this so it always knows the real health, counts and weights even if it
        started after the controller, and doesnt have to work them out from individual events
        '''
        tick = 0
        while True:
            generate_log("pool_state", policy=self.pool.policy, rate_kbps=self.rate_kbps,
                         limited=sorted(self.limited_clients),
                         backends=[{"name": b.name, "ip": b.ip, "healthy": b.healthy, "weight": b.weight,
                                    "active": b.active_connections, "total": b.total_connections}
                                   for b in (self.pool.backends[ip] for ip in self.pool.order)])
            tick += 1
            if tick % METER_POLL_EVERY == 0:
                self.request_meter_stats()
            hub.sleep(STATE_INTERVAL)

    # Load Balancing
    def handle_vip_traffic(self, datapath, in_port, packet_bytes, pkt, eth, ip):
        '''
        Handles a packet from a client that is addressed to the VIP and has no rules on s1 yet
        A new connection (a SYN) gets a backend from the pool and two rules, one for each direction
        Anything else that isnt a SYN to port 80 is dropped
        '''
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        segment = pkt.get_protocol(tcp.tcp)
        if segment is None or segment.dst_port != VIP_PORT:
            self.logger.debug("*** LB: dropped non-TCP/80 packet from %s to the VIP", ip.src)
            return

        key = (ip.src, segment.src_port)
        backend = self.connections.get(key)

        if backend is None:
            # Only a SYN can start a connection, a stray ACK or FIN with no rules is left to die
            if not (segment.bits & tcp.TCP_SYN):
                self.logger.debug("*** LB: dropped non-SYN packet from %s:%s with no rules", ip.src, segment.src_port)
                return

            backend = self.pool.select_backend()
            if backend is None:
                self.logger.error("*** LB: no healthy backends, dropped connection from %s:%s", ip.src, segment.src_port)
                generate_log("conn_rejected", client=f"{ip.src}:{segment.src_port}")
                return
            self.connections[key] = backend
            self.logger.info("*** LB: %s:%s -> %s (%s, %d active)", ip.src, segment.src_port,
                             backend.name, self.pool.policy, backend.active_connections)
            generate_log("conn_assigned", client=f"{ip.src}:{segment.src_port}", backend=backend.name,
                         policy=self.pool.policy, active=backend.active_connections)

        # Each client has its own meter (or None if rate limiting is off), the meter has to exist before a rule points at it
        meter_id = self.get_client_meter(datapath, ip.src)

        # Forward rule: client -> VIP becomes client -> backend
        # Matching the whole 5-tuple means every new connection is balanced on its own
        forward_match = parser.OFPMatch(
            in_port=in_port, eth_type=ether_types.ETH_TYPE_IP, ip_proto=6,
            ipv4_src=ip.src, ipv4_dst=VIP, tcp_src=segment.src_port, tcp_dst=VIP_PORT)
        forward_actions = [
            parser.OFPActionSetField(eth_dst=backend.mac),
            parser.OFPActionSetField(ipv4_dst=backend.ip),
            parser.OFPActionOutput(backend.port)]
        # The flow-removed flag is only on this rule so each connection is counted once when it expires
        # The cookie holds the backend port so the removal handler knows which backend to free up
        self.install_rule(datapath, LB_PRIORITY, forward_match, forward_actions,
                          idle_timeout=FLOW_IDLE_TIMEOUT, notify_on_expire=True, cookie=backend.port, meter_id=meter_id)

        # Reverse rule: backend -> client becomes VIP -> client so the client only ever sees the VIP
        reverse_match = parser.OFPMatch(
            in_port=backend.port, eth_type=ether_types.ETH_TYPE_IP, ip_proto=6,
            ipv4_src=backend.ip, ipv4_dst=ip.src, tcp_src=VIP_PORT, tcp_dst=segment.src_port)
        reverse_actions = [
            parser.OFPActionSetField(eth_src=VMAC),
            parser.OFPActionSetField(eth_dst=eth.src),
            parser.OFPActionSetField(ipv4_src=VIP),
            parser.OFPActionOutput(in_port)]
        self.install_rule(datapath, LB_PRIORITY, reverse_match, reverse_actions,
                          idle_timeout=FLOW_IDLE_TIMEOUT, meter_id=meter_id)

        # The rules only catch the packets after this one, so send this packet on through the same actions
        self.forward_packet(datapath, in_port, forward_actions, packet_bytes)

    @set_ev_cls(ofp_event.EventOFPFlowRemoved, MAIN_DISPATCHER)
    def on_flow_removed(self, ev):
        '''
        s1 tells us when a forward rule expires, that means the connection is over so the backend has one less
        Removals caused by our own deletes (backend went down) are ignored, the pool already reset those counts
        '''
        msg = ev.msg
        ofproto = msg.datapath.ofproto
        if msg.reason not in (ofproto.OFPRR_IDLE_TIMEOUT, ofproto.OFPRR_HARD_TIMEOUT):
            return
        if msg.priority != LB_PRIORITY:
            return

        backend = self.pool.get_by_port(msg.cookie)
        key = (msg.match["ipv4_src"], msg.match["tcp_src"])
        if backend is not None and self.connections.get(key) is backend:
            del self.connections[key]
            self.pool.release_connection(backend.ip)
            self.logger.info("*** LB: %s:%s closed on %s, %d active", key[0], key[1],
                             backend.name, backend.active_connections)
            # Counters come from the forward rule only, so this is client -> backend traffic
            # duration_sec includes the idle wait before the rule expired, so take it off
            generate_log("conn_closed", client=f"{key[0]}:{key[1]}", backend=backend.name,
                         active=backend.active_connections, client_packets=msg.packet_count,
                         client_bytes=msg.byte_count,
                         duration=max(msg.duration_sec - FLOW_IDLE_TIMEOUT, 0)) # live-monitor

    # Main Packet Dispatcher
    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def on_packet_received(self, ev):
        '''
        This is the point where s1 sends a packet without a matched backend to the controller so it can handle it
        ARP for the VIP and TCP to the VIP are ours, everything else is normal L2 switching
        '''
        msg = ev.msg
        datapath = msg.datapath
        in_port = msg.match["in_port"]

        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)
        if eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return  # Ignore background Link Layer Discovery frames

        # Remember where every sender is, even the ones the load balancer handles
        self.mac_to_port.setdefault(datapath.id, {})[eth.src] = in_port

        arp_pkt = pkt.get_protocol(arp.arp)
        if arp_pkt is not None and arp_pkt.opcode == arp.ARP_REQUEST and arp_pkt.dst_ip == VIP:
            self.reply_to_vip_arp(datapath, in_port, arp_pkt)
            return

        ip = pkt.get_protocol(ipv4.ipv4)
        if ip is not None and ip.dst == VIP:
            self.handle_vip_traffic(datapath, in_port, msg.data, pkt, eth, ip)
            return

        self.learn_and_forward_l2(datapath, in_port, msg.data, eth)