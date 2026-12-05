'''
Core SDN Load Balancer Controller

This exposes the virtual IP (10.0.0.100) to clients by answering their ARP requests on a virtual MAC
It then selects a healthy backend from the pool and rewrites the destination IP and MAC to that backend
Also Handles the health checking of the backends and updates their health status in the pool
The VIP offers more than one service (web on port 80, websockets on port 8080), each with its own pool and health checks
Several copies of this controller can run side by side, see ha.py
'''
import os
import signal
import sys
import time
from functools import partial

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
from ha import HAGroup
from health import HealthChecker
from lb_net import SUBNET, VIP, host_ip     # Virtual IP that clients connect to (10.0.0.100 unless LB_SUBNET changes it)
from policies import Backend, Service, ServerPool

VMAC = "00:00:00:00:01:00"          # Virtual MAC we answer ARP requests for the VIP with
LB_PRIORITY = 10                    # Above the L2 learning rules (5), below nothing else we install
STATE_INTERVAL = 1                  # Seconds between pool snapshots written for the live view
STATS_POLL_EVERY = 2                # Every this many snapshots we also ask s1 for its meter, port and flow counters
ALL_COOKIE_BITS = 0xFFFFFFFFFFFFFFFF
BACKEND_PORTS = range(1, 5)         # s1 ports of the backends h1-h4
CLIENT_PORTS = range(5, 7)          # s1 ports of the clients h5-h6


def cookie_for(service, backend):
    '''
    Every rule we install for a connection carries a cookie that says which service and which backend it belongs to
    The service index is in the upper bits and the backend's port on s1 in the lowest 8
    That lets us delete all of one backend's rules for one service in a single message, and tells the
    flow-removed and flow statistics handlers whose connection a rule is
    '''
    return (service.index << 8) | backend.port

class SDNLoadBalancer(app_manager.OSKenApp):
    '''
    SDN Load Balancer Controller
    '''
    # Force OpenFlow 1.3
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # os-ken's green threads catch KeyboardInterrupt, so a Ctrl-C during a flood was logged and ignored.
        # SIG_DFL lets the kernel end the process instead
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        self.mac_to_port = {}  # {dpid: {mac: port}} for each switch

        # Backends h1-h4, mininet autoSetMacs makes h<i> MAC 00:00:00:00:00:0<i> and the topology puts h<i> on port i
        # Weights only matter for the weighted_round_robin policy, anything not listed in LB_WEIGHTS gets 1
        # Every service has its own pool (and its own health checks) over the same four hosts, so a host can be
        # healthy for the web service and down for the websocket service
        weights = lb_config.read_weights()
        self.services = []
        for index, cfg in enumerate(lb_config.SERVICES):
            backends = [Backend(f"h{i}", host_ip(i), f"00:00:00:00:00:0{i}", i, weights.get(f"h{i}", 1)) for i in BACKEND_PORTS]
            pool = ServerPool(backends, policy=lb_config.read_policy())
            service = Service(index, cfg["name"], cfg["port"], pool, cfg["idle_timeout"])
            service.health = HealthChecker(pool, self.logger, on_change=partial(self.on_backend_change, service),
                                           port=service.port, label=service.name)
            self.services.append(service)
        self.services_by_port = {s.port: s for s in self.services}      # Look up the service a packet is for by its TCP port
        self.services_by_index = {s.index: s for s in self.services}    # ... and the service a rule belongs to by its cookie
        first_pool = self.services[0].pool
        self.logger.info("*** Policy: %s, weights: %s", first_pool.policy, {b.name: b.weight for b in first_pool.backends.values()})
        self.logger.info("*** Services: %s", {s.name: s.port for s in self.services})
        self.logger.info("*** Addresses: VIP %s, backends %s (topology must use the same LB_SUBNET)", VIP, list(first_pool.order))

        self.datapath = None  # Gets set when s1 connects, we need it to send the flow deletions from the health checker

        # Which backend each open connection is pinned to, {(client ip, client tcp port, service port): Backend}
        # Used so a repeated SYN doesnt get counted twice, and so flow removals can free the right backend
        self.connections = {}

        # Rate limiting, every client gets its own meter on s1 so one flooding client cant use up everyone elses share
        # 0 kbps means rate limiting is off
        self.rate_kbps = lb_config.RATE_LIMIT_KBPS
        self.client_meters = {}         # {client ip: meter id on s1}
        self.meter_dropped = {}         # {client ip: packets the meter has dropped so far}, so we can see when it grows
        self.limited_clients = set()    # Clients that were being dropped at the last meter check
        self.state_thread = None        # Green thread that writes the pool snapshots, started when s1 connects

        # Statistics read back from s1, filled in by the reply handlers further down
        self.port_prev = {}             # {port: (time, from_host_bytes, to_host_bytes)} of the last poll, for the rates
        self.port_traffic = {}          # {port: counters and rates of that port of s1}
        self.flow_traffic = {}          # {(service index, backend port): {"flows": n, "bytes": n, "packets": n}}
        self.flow_stats_buf = []        # Flow statistics replies can arrive in several parts, collected here until the last
        self.rebuild_pending = False    # True when the next flow statistics reply should also rebuild self.connections

        # One load balancer on its own is always the master. With LB_ID set we start as a slave and ha.py decides
        # (slaves keep their health checks going but leave the switch alone, the master is the only one s1 talks to)
        self.role = "master"
        self.ha = None
        if lb_config.LB_ID > 0:
            self.role = "slave"
            self.ha = HAGroup(lb_config.LB_ID, lb_config.LB_COUNT, self.logger,
                              on_promote=self.on_promoted, on_demote=self.on_demoted, on_decision=self.on_ha_decision)
            self.ha.start()
        else:
            # Start the live view log fresh for this run, the old events belong to the last run
            # (with several load balancers this is decided in on_ha_decision, a load balancer joining late must not wipe it)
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
        self.logger.info("*** Switch %s connected (this load balancer is %s)", datapath.id,
                         "on its own" if self.ha is None else f"{self.role} {lb_config.LB_ID} of {lb_config.LB_COUNT}")
        if self.ha is None:
            generate_log("switch_connected", dpid=datapath.id) # live-monitor, the page starts a fresh run on this event

        # Start the health checks once the switch is up since the backends can only be reached through it
        # A slave runs them too, so when it has to take over it already knows which backends are healthy
        for service in self.services:
            service.health.start()

        # Start writing the pool snapshots the live view reads, only once even if the switch reconnects
        if self.state_thread is None:
            self.state_thread = hub.spawn(self.publish_state_loop)

        if self.ha is not None:
            # Tell s1 what we are, a new connection starts as "equal" and would get every packet the master gets
            self.request_role(self.role)
        if self.role == "master":
            self.activate_master()

    def activate_master(self):
        '''
        Everything the master has to do to own the switch: the catch-all rule, and getting its picture of the switch right
        A load balancer that just took over knows nothing about the connections and meters the old master made,
        but they are all still on s1, so we read them back instead of starting from zero
        '''
        datapath = self.datapath
        if datapath is None:
            return
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        # Empty OFPMatch() matches every packet that didnt hit a higher priority rule
        # OFPCML_NO_BUFFER forces s1 to send the full raw packet bytes to our controller.
        catch_all_match = parser.OFPMatch()
        send_to_controller = [parser.OFPActionOutput(ofproto.OFPP_CONTROLLER, ofproto.OFPCML_NO_BUFFER)]
        self.install_rule(datapath, priority=0, match=catch_all_match, actions=send_to_controller)
        self.logger.info("*** Catch-all rule installed on switch %s", datapath.id)

        # Forget what we thought was installed, the answers to the two requests below put the real state back
        self.connections.clear()
        for service in self.services:
            for backend in service.pool.backends.values():
                backend.active_connections = 0
        self.client_meters.clear()
        self.meter_dropped.clear()
        self.limited_clients.clear()
        self.rebuild_pending = True
        datapath.send_msg(parser.OFPMeterConfigStatsRequest(datapath, 0, ofproto.OFPM_ALL))
        self.request_flow_stats()

        # Backends that went down while we were not the master still have rules on s1 pointing at them
        for service in self.services:
            for backend in service.pool.backends.values():
                if not backend.healthy:
                    self.remove_backend_flows(service, backend)

    # Several Load Balancers
    def request_role(self, role):
        '''
        Asks s1 to make this controller its master or a slave (OpenFlow role request)
        s1 only sends packets to the master and refuses flow changes from slaves. When one controller becomes master
        s1 turns the old one into a slave by itself. The generation id has to go up every time, the time in ms does
        '''
        datapath = self.datapath
        if datapath is None:
            return
        ofproto = datapath.ofproto
        wanted = ofproto.OFPCR_ROLE_MASTER if role == "master" else ofproto.OFPCR_ROLE_SLAVE
        datapath.send_msg(datapath.ofproto_parser.OFPRoleRequest(datapath, wanted, int(time.time() * 1000)))

    def on_promoted(self):
        '''
        ha.py decided this load balancer is the master now
        '''
        self.role = "master"
        self.logger.warning("*** HA: load balancer %d is now the MASTER", lb_config.LB_ID)
        generate_log("lb_master", lb=lb_config.LB_ID) # live-monitor
        self.request_role("master")
        self.activate_master()

    def on_demoted(self):
        self.role = "slave"
        self.logger.warning("*** HA: load balancer %d is now a SLAVE", lb_config.LB_ID)
        generate_log("lb_slave", lb=lb_config.LB_ID) # live-monitor
        self.request_role("slave")

    def on_ha_decision(self, fresh):
        '''
        Called once, after the listening period. If nobody was master and this is the lowest id alive, this load balancer
        starts a new run, so start the live view log from scratch like a single load balancer does. Otherwise we joined a run
        that is going (or another load balancer is starting it), leave its log alone
        '''
        if fresh:
            clear_file()
            generate_log("switch_connected", dpid=self.datapath.id if self.datapath else None) # live-monitor
        else:
            self.logger.info("*** HA: joined load balancers that are already running")

    @set_ev_cls(ofp_event.EventOFPRoleReply, MAIN_DISPATCHER)
    def on_role_reply(self, ev):
        msg = ev.msg
        ofproto = msg.datapath.ofproto
        names = {ofproto.OFPCR_ROLE_MASTER: "master", ofproto.OFPCR_ROLE_SLAVE: "slave", ofproto.OFPCR_ROLE_EQUAL: "equal"}
        self.logger.info("*** HA: s1 says this load balancer is now its %s", names.get(msg.role, msg.role))

    @set_ev_cls(ofp_event.EventOFPErrorMsg, [CONFIG_DISPATCHER, MAIN_DISPATCHER])
    def on_error(self, ev):
        '''
        s1 answers a request it refuses with an error, for example a slave trying to change a rule
        '''
        msg = ev.msg
        self.logger.warning("*** s1 refused a message: type=%s code=%s", msg.type, msg.code)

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

        # A dead link takes the host out of every service, each one has its own pool
        backends = [(service, service.pool.get_by_port(port_no)) for service in self.services]
        backends = [(service, backend) for service, backend in backends if backend is not None]
        if not backends:
            return

        for service, backend in backends:
            if link_down or msg.reason == ofproto.OFPPR_DELETE:
                service.health.mark_down_now(backend.ip, f"port {port_no} link down")
        if not (link_down or msg.reason == ofproto.OFPPR_DELETE):
            self.logger.info("*** Port %s (%s) link is up, waiting on health checks", port_no, backends[0][1].name)

    # Error Recovery
    def on_backend_change(self, service, backend, healthy):
        '''
        The health checker calls this whenever a backend flips between healthy and unhealthy for one service
        Down: clear the flows pointing at it and complain if the pool is empty
        Up: nothing to install, select_backend picks it up again for new connections
        Only the master touches the switch and writes events, a slave just keeps its own picture of the health up to date
        '''
        remaining = len(service.pool.get_healthy_backends())
        if self.role == "master":
            generate_log("backend_up" if healthy else "backend_down", backend=backend.name, service=service.name,
                         healthy_count=remaining, pool_size=len(service.pool.order)) # live-monitor

        if not healthy:
            if self.role == "master":
                self.remove_backend_flows(service, backend)
            # Forget the connections pinned to it, the pool already reset its active count
            self.connections = {k: b for k, b in self.connections.items() if b is not backend}
            if remaining == 0:
                self.logger.error("*** POOL: %s has no healthy backends left, new connections cannot be served", service.name)
            else:
                self.logger.info("*** POOL: %s/%s removed, %d of %d backends still healthy", service.name, backend.name,
                                 remaining, len(service.pool.order))
        else:
            self.logger.info("*** POOL: %s/%s rejoined, %d of %d backends healthy", service.name, backend.name,
                             remaining, len(service.pool.order))

    def remove_backend_flows(self, service, backend):
        '''
        Deletes every flow on s1 that belongs to this backend for this service, both directions
        Without this a client that is already pinned to the dead backend keeps getting sent to it
        Now their next packet misses the tables, goes to the controller and gets a new backend
        Both rules of a connection carry the same cookie (see cookie_for) so one delete with a cookie mask gets both,
        and it leaves the other service's rules on the same host alone
        '''
        datapath = self.datapath
        if datapath is None:
            return
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        datapath.send_msg(parser.OFPFlowMod(
            datapath=datapath, cookie=cookie_for(service, backend), cookie_mask=ALL_COOKIE_BITS,
            command=ofproto.OFPFC_DELETE, out_port=ofproto.OFPP_ANY, out_group=ofproto.OFPG_ANY,
            match=parser.OFPMatch()))

        self.logger.info("*** Cleared %s flows for %s on port %s", service.name, backend.name, backend.port)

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
        The id is the last number of the client's IP, so every load balancer picks the same id for the same client and
        a load balancer that takes over can tell which client a meter on s1 belongs to
        '''
        if self.rate_kbps <= 0:
            return None
        if client_ip in self.client_meters:
            return self.client_meters[client_ip]

        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        meter_id = int(client_ip.rsplit(".", 1)[1])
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

    @set_ev_cls(ofp_event.EventOFPMeterConfigStatsReply, MAIN_DISPATCHER)
    def on_meter_config(self, ev):
        '''
        The meters that already exist on s1. Only asked for when this load balancer becomes master, to pick up the
        meters the previous master made. The first drop counter we read for them is only a starting point
        '''
        for config in ev.msg.body:
            client = f"{SUBNET}.{config.meter_id}"
            if client not in self.client_meters:
                self.client_meters[client] = config.meter_id
                self.meter_dropped[client] = None
                self.logger.info("*** RATE: found existing meter %d on s1 for %s", config.meter_id, client)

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
            previous = self.meter_dropped.get(client, 0)
            self.meter_dropped[client] = dropped
            if previous is None:
                continue        # A meter we only just found, this count is the baseline
            grew_by = dropped - previous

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

    # Flow and Port Statistics
    def request_stats(self):
        '''
        Asks s1 for all of its counters: meters (rate limit drops), ports (bytes in and out of every host) and flows
        (what every connection rule has carried). The answers come back in the three handlers below
        '''
        datapath = self.datapath
        if datapath is None:
            return
        parser = datapath.ofproto_parser
        if self.client_meters:
            datapath.send_msg(parser.OFPMeterStatsRequest(datapath, 0, datapath.ofproto.OFPM_ALL))
        datapath.send_msg(parser.OFPPortStatsRequest(datapath, 0, datapath.ofproto.OFPP_ANY))
        self.request_flow_stats()

    def request_flow_stats(self):
        datapath = self.datapath
        if datapath is not None:
            parser = datapath.ofproto_parser
            datapath.send_msg(parser.OFPFlowStatsRequest(datapath, 0, datapath.ofproto.OFPTT_ALL,
                                                        datapath.ofproto.OFPP_ANY, datapath.ofproto.OFPG_ANY))

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def on_port_stats(self, ev):
        '''
        s1 counts the bytes of every port. For a host's port "from host" is what the host sent into the switch and
        "to host" is what the switch sent to the host. For a backend that is its responses and the requests it got
        The rate is worked out from how much the counters grew since the last reply
        '''
        now = time.time()
        for stat in ev.msg.body:
            if stat.port_no > 1000:
                continue        # The switch's own ports (local, controller), not a host
            previous = self.port_prev.get(stat.port_no)
            from_bps = to_bps = 0
            if previous is not None and now > previous[0]:
                elapsed = now - previous[0]
                from_bps = max(stat.rx_bytes - previous[1], 0) * 8 / elapsed
                to_bps = max(stat.tx_bytes - previous[2], 0) * 8 / elapsed
            self.port_prev[stat.port_no] = (now, stat.rx_bytes, stat.tx_bytes)
            self.port_traffic[stat.port_no] = {
                "from_host_bytes": stat.rx_bytes, "to_host_bytes": stat.tx_bytes,
                "from_host_packets": stat.rx_packets, "to_host_packets": stat.tx_packets,
                "from_host_kbps": round(from_bps / 1000, 1), "to_host_kbps": round(to_bps / 1000, 1)}

    @set_ev_cls(ofp_event.EventOFPFlowStatsReply, MAIN_DISPATCHER)
    def on_flow_stats(self, ev):
        '''
        What the connection rules on s1 have carried so far. The cookie of a rule says which service and backend it
        belongs to, so adding them up gives the traffic per backend per service. A big answer comes in several
        parts, we wait for the last one
        '''
        msg = ev.msg
        self.flow_stats_buf.extend(msg.body)
        if msg.flags & msg.datapath.ofproto.OFPMPF_REPLY_MORE:
            return
        stats, self.flow_stats_buf = self.flow_stats_buf, []

        traffic = {}
        for stat in stats:
            if stat.priority != LB_PRIORITY:
                continue
            service = self.services_by_index.get(stat.cookie >> 8)
            backend = service.pool.get_by_port(stat.cookie & 0xFF) if service else None
            if backend is None:
                continue
            entry = traffic.setdefault((service.index, backend.port), {"flows": 0, "bytes": 0, "packets": 0})
            entry["bytes"] += stat.byte_count
            entry["packets"] += stat.packet_count

            # The forward rule of a connection is the one that matches the VIP as destination
            if stat.match.get("ipv4_dst") == VIP:
                entry["flows"] += 1
                key = (stat.match["ipv4_src"], stat.match["tcp_src"], stat.match["tcp_dst"])
                # After a takeover this puts the connections the old master made back, so the counts and the
                # flow-removed handling carry on as if this load balancer had made them
                if self.rebuild_pending and key not in self.connections and backend.healthy:
                    self.connections[key] = backend
                    backend.active_connections += 1
                    backend.total_connections += 1
        self.flow_traffic = traffic
        if self.rebuild_pending:
            self.rebuild_pending = False
            self.logger.info("*** Read %d existing connections back from s1", len(self.connections))

    # Live View
    def backend_view(self, service, backend):
        '''
        One backend of one service as the live view gets it, with the switch counters for its port added
        '''
        port = self.port_traffic.get(backend.port, {})
        flows = self.flow_traffic.get((service.index, backend.port), {})
        return {"name": backend.name, "ip": backend.ip, "healthy": backend.healthy, "weight": backend.weight,
                "active": backend.active_connections, "total": backend.total_connections,
                "flows": flows.get("flows", 0), "flow_bytes": flows.get("bytes", 0),
                "requests_kbps": port.get("to_host_kbps", 0), "responses_kbps": port.get("from_host_kbps", 0),
                "requests_bytes": port.get("to_host_bytes", 0), "responses_bytes": port.get("from_host_bytes", 0)}

    def publish_state_loop(self):
        '''
        Runs forever in a green thread, once a second it writes the whole state of the pool to the log
        The live view reads this so it always knows the real health, counts and weights even if it
        started after the controller, and doesnt have to work them out from individual events
        Only the master writes the pool state (slaves would make the numbers jump between two pictures), every load
        balancer writes lb_state so the view can show who is master and who is alive
        '''
        tick = 0
        while True:
            generate_log("lb_state", lb=lb_config.LB_ID, role=self.role,
                         peers=self.ha.peer_summary() if self.ha else [])
            if self.role == "master":
                services = [{"name": s.name, "port": s.port,
                             "backends": [self.backend_view(s, s.pool.backends[ip]) for ip in s.pool.order]}
                            for s in self.services]
                generate_log("pool_state", policy=self.services[0].pool.policy, rate_kbps=self.rate_kbps,
                             limited=sorted(self.limited_clients), lb=lb_config.LB_ID,
                             backends=services[0]["backends"],       # The first service, what the live view showed before there were several
                             services=services,
                             ports={str(p): {"host": f"h{p}", **self.port_traffic.get(p, {})}
                                    for p in list(BACKEND_PORTS) + list(CLIENT_PORTS)})
                tick += 1
                if tick % STATS_POLL_EVERY == 0:
                    self.request_stats()
            hub.sleep(STATE_INTERVAL)

    # Load Balancing
    def handle_vip_traffic(self, datapath, in_port, packet_bytes, pkt, eth, ip):
        '''
        Handles a packet from a client that is addressed to the VIP and has no rules on s1 yet
        A new connection (a SYN) gets a backend from the pool and two rules, one for each direction
        Anything else that isnt a SYN to one of the services' ports is dropped
        '''
        ofproto = datapath.ofproto
        parser = datapath.ofproto_parser

        segment = pkt.get_protocol(tcp.tcp)
        service = self.services_by_port.get(segment.dst_port) if segment is not None else None
        if service is None:
            self.logger.debug("*** LB: dropped packet from %s to the VIP, no service on that port", ip.src)
            return

        key = (ip.src, segment.src_port, segment.dst_port)
        backend = self.connections.get(key)

        if backend is None:
            # Only a SYN can start a connection, a stray ACK or FIN with no rules is left to die
            if not (segment.bits & tcp.TCP_SYN):
                self.logger.debug("*** LB: dropped non-SYN packet from %s:%s with no rules", ip.src, segment.src_port)
                return

            backend = service.pool.select_backend()
            if backend is None:
                self.logger.error("*** LB: no healthy %s backends, dropped connection from %s:%s", service.name, ip.src, segment.src_port)
                generate_log("conn_rejected", client=f"{ip.src}:{segment.src_port}", service=service.name)
                return
            self.connections[key] = backend
            self.logger.info("*** LB: %s:%s -> %s/%s (%s, %d active)", ip.src, segment.src_port, service.name,
                             backend.name, service.pool.policy, backend.active_connections)
            generate_log("conn_assigned", client=f"{ip.src}:{segment.src_port}", backend=backend.name, service=service.name,
                         policy=service.pool.policy, active=backend.active_connections)

        # Each client has its own meter (or None if rate limiting is off), the meter has to exist before a rule points at it
        meter_id = self.get_client_meter(datapath, ip.src)
        cookie = cookie_for(service, backend)

        # Forward rule: client -> VIP becomes client -> backend
        # Matching the whole 5-tuple means every new connection is balanced on its own
        forward_match = parser.OFPMatch(
            in_port=in_port, eth_type=ether_types.ETH_TYPE_IP, ip_proto=6,
            ipv4_src=ip.src, ipv4_dst=VIP, tcp_src=segment.src_port, tcp_dst=service.port)
        forward_actions = [
            parser.OFPActionSetField(eth_dst=backend.mac),
            parser.OFPActionSetField(ipv4_dst=backend.ip),
            parser.OFPActionOutput(backend.port)]
        # The flow-removed flag is only on this rule so each connection is counted once when it expires
        # The cookie says which service and backend the rule is for, the removal handler and the statistics use it
        self.install_rule(datapath, LB_PRIORITY, forward_match, forward_actions,
                          idle_timeout=service.idle_timeout, notify_on_expire=True, cookie=cookie, meter_id=meter_id)

        # Reverse rule: backend -> client becomes VIP -> client so the client only ever sees the VIP
        reverse_match = parser.OFPMatch(
            in_port=backend.port, eth_type=ether_types.ETH_TYPE_IP, ip_proto=6,
            ipv4_src=backend.ip, ipv4_dst=ip.src, tcp_src=service.port, tcp_dst=segment.src_port)
        reverse_actions = [
            parser.OFPActionSetField(eth_src=VMAC),
            parser.OFPActionSetField(eth_dst=eth.src),
            parser.OFPActionSetField(ipv4_src=VIP),
            parser.OFPActionOutput(in_port)]
        self.install_rule(datapath, LB_PRIORITY, reverse_match, reverse_actions,
                          idle_timeout=service.idle_timeout, cookie=cookie, meter_id=meter_id)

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

        service = self.services_by_index.get(msg.cookie >> 8)
        if service is None:
            return
        backend = service.pool.get_by_port(msg.cookie & 0xFF)
        key = (msg.match["ipv4_src"], msg.match["tcp_src"], msg.match["tcp_dst"])
        if backend is not None and self.connections.get(key) is backend:
            del self.connections[key]
            service.pool.release_connection(backend.ip)
            self.logger.info("*** LB: %s:%s closed on %s/%s, %d active", key[0], key[1], service.name,
                             backend.name, backend.active_connections)
            # Counters come from the forward rule only, so this is client -> backend traffic
            # duration_sec includes the idle wait before the rule expired, so take it off
            generate_log("conn_closed", client=f"{key[0]}:{key[1]}", backend=backend.name, service=service.name,
                         active=backend.active_connections, client_packets=msg.packet_count,
                         client_bytes=msg.byte_count,
                         duration=max(msg.duration_sec - service.idle_timeout, 0)) # live-monitor

    # Main Packet Dispatcher
    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def on_packet_received(self, ev):
        '''
        This is the point where s1 sends a packet without a matched backend to the controller so it can handle it
        ARP for the VIP and TCP to the VIP are ours, everything else is normal L2 switching
        '''
        if self.role != "master":
            return      # s1 should not send us packets as a slave, but right after connecting it still does for a moment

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
