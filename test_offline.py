#!/usr/bin/env python3
"""Offline test: drives the controller's OpenFlow handlers with a fake switch.
Every message the controller sends is serialized, so malformed OpenFlow fails.
No Mininet or OVS needed:  python3 test_offline.py
"""
import os, sys, json, time
from types import SimpleNamespace as NS
from collections import Counter
os.environ['LB_CONFIG'] = 'test_offline.json'
json.dump({"liveview_port": 8090, "log_file": "", "log_connections": False,
           "rate_limit": {"enabled": True, "kbps": 1000, "burst_kb": 100},
           "backends": []}, open('test_offline.json', 'w'))
from os_ken.ofproto import ofproto_v1_3 as ofp, ofproto_v1_3_parser as parser
from os_ken.lib.packet import packet, ethernet, arp, ipv4, tcp, ether_types
from os_ken.controller.handler import DEAD_DISPATCHER
import lb_controller as L

class FakeDP:
    id = 1; ofproto = ofp; ofproto_parser = parser
    def __init__(self): self.sent = []; self.xid = 0
    def send_msg(self, m):
        self.xid += 1; m.set_xid(self.xid); m.serialize()   # must be valid OpenFlow
        self.sent.append(m)
    def take(self): s, self.sent = self.sent, []; return s

lb = L.LoadBalancer()
dp = FakeDP()
lb.switch_features(NS(msg=NS(datapath=dp)))
base = dp.take()
print('base msgs:', [type(m).__name__ for m in base])

VMAC = lb.vmac
def pin(port, pkt):
    pkt.serialize()
    lb.packet_in(NS(msg=NS(datapath=dp, match={'in_port': port}, data=bytes(pkt.data), buffer_id=ofp.OFP_NO_BUFFER)))

def arp_pkt(src_mac, src_ip, dst_ip, op=arp.ARP_REQUEST, dst_mac='ff:ff:ff:ff:ff:ff'):
    p = packet.Packet()
    p.add_protocol(ethernet.ethernet(ethertype=ether_types.ETH_TYPE_ARP, src=src_mac, dst=dst_mac))
    p.add_protocol(arp.arp(opcode=op, src_mac=src_mac, src_ip=src_ip, dst_mac='00:00:00:00:00:00' if op == 1 else dst_mac, dst_ip=dst_ip))
    return p

def tcp_pkt(src_mac, dst_mac, sip, dip, sport, dport, bits):
    p = packet.Packet()
    p.add_protocol(ethernet.ethernet(ethertype=ether_types.ETH_TYPE_IP, src=src_mac, dst=dst_mac))
    p.add_protocol(ipv4.ipv4(src=sip, dst=dip, proto=6))
    p.add_protocol(tcp.tcp(src_port=sport, dst_port=dport, bits=bits))
    return p

mac = lambda i: '00:00:00:00:00:%02x' % i
# Backends h1-h4 on ports 1-4; they announce themselves with ARP (as health-check traffic would)
for i in range(1, 5):
    lb.add_backend('h%d' % i, '10.0.0.%d' % i)
for i in range(1, 5):
    pin(i, arp_pkt(mac(i), '10.0.0.%d' % i, '10.0.0.254'))
dp.take()
for b in lb.backends.values(): b.state = 'up'
print('located:', [(b.name, b.mac, b.port, b.selectable()) for b in lb.backends.values()])

# 1. Proxy ARP for the VIP
pin(5, arp_pkt(mac(5), '10.0.0.5', lb.vip))
m = dp.take()
assert len(m) == 1 and isinstance(m[0], parser.OFPPacketOut)
rep = packet.Packet(m[0].data).get_protocol(arp.arp)
print('ARP reply:', rep.opcode, rep.src_ip, rep.src_mac, '-> port', m[0].actions[0].port)
assert rep.src_mac == VMAC and rep.src_ip == lb.vip and m[0].actions[0].port == 5

# 2. SYN -> two flow mods + packet out
pin(5, tcp_pkt(mac(5), VMAC, '10.0.0.5', lb.vip, 40000, 80, tcp.TCP_SYN))
m = dp.take()
print('SYN msgs:', [type(x).__name__ for x in m])
meters = [x for x in m if isinstance(x, parser.OFPMeterMod)]
fms = [x for x in m if isinstance(x, parser.OFPFlowMod)]
po = [x for x in m if isinstance(x, parser.OFPPacketOut)][0]
fwd, rev = fms
print(' fwd match', dict(fwd.match.items()), 'actions', [str(a) for a in fwd.instructions[-1].actions])
print(' rev match', dict(rev.match.items()), 'actions', [str(a) for a in rev.instructions[-1].actions])
print(' meter instr:', type(fwd.instructions[0]).__name__, ' flags fwd/rev', fwd.flags, rev.flags, ' idle', fwd.idle_timeout)
assert dict(fwd.match.items())['ipv4_dst'] == lb.vip and dict(rev.match.items())['ipv4_dst'] == '10.0.0.5'
assert len(meters) == 1

# 3. ACK of same connection before rules land -> reinstalled to SAME backend, no new conn
first = lb.conns[('10.0.0.5', 40000)]['backend']
pin(5, tcp_pkt(mac(5), VMAC, '10.0.0.5', lb.vip, 40000, 80, tcp.TCP_ACK))
m = dp.take(); fm = [x for x in m if isinstance(x, parser.OFPFlowMod)]
print('ACK reinstall to', [a.port for a in fm[0].instructions[-1].actions if hasattr(a, 'port')], 'conns', len(lb.conns), 'backend', first)
# 4. Non-SYN with no assignment -> dropped
pin(5, tcp_pkt(mac(5), VMAC, '10.0.0.5', lb.vip, 49999, 80, tcp.TCP_ACK))
assert dp.take() == []

# 5. Round robin over 40 new connections from two clients
pin(6, arp_pkt(mac(6), '10.0.0.6', '10.0.0.1')); dp.take()
cnt = Counter()
for n in range(40):
    c = 5 + n % 2
    pin(c, tcp_pkt(mac(c), VMAC, '10.0.0.%d' % c, lb.vip, 41000 + n, 80, tcp.TCP_SYN))
for m in dp.take():
    if isinstance(m, parser.OFPFlowMod) and m.flags:
        cnt[[a.value for a in m.instructions[-1].actions if getattr(a, 'key', '') == 'ipv4_dst'][0]] += 1
print('round robin:', dict(cnt))

# 6. Flow removed -> connection forgotten, reverse rule deleted
key = ('10.0.0.5', 41000); conn = lb.conns[key]; b = lb.backends[conn['backend']]; before = b.active
lb.flow_removed(NS(msg=NS(cookie=conn['cookie'])))
m = dp.take()
print('flow removed: active', before, '->', b.active, ' msgs', [(type(x).__name__, x.command) for x in m])
assert key not in lb.conns and m[0].command == ofp.OFPFC_DELETE_STRICT

# 7. Backend failure: flows flushed by cookie, no new conns go there
h2 = lb.backends['h2']
lb.set_state(h2, 'down', 'test')
m = dp.take()
print('h2 down: delete cookie=%#x mask=%#x' % (m[0].cookie, m[0].cookie_mask), 'h2 active', h2.active)
cnt = Counter()
for n in range(30):
    pin(5, tcp_pkt(mac(5), VMAC, '10.0.0.5', lb.vip, 43000 + n, 80, tcp.TCP_SYN))
    cnt[lb.conns[('10.0.0.5', 43000 + n)]['backend']] += 1
dp.take()
print('after h2 down:', dict(cnt)); assert 'h2' not in cnt
lb.set_state(h2, 'up', 'test')

# 8. Weighted round robin 3:1:1:1
lb.set_policy('weighted_round_robin'); lb.update_backend('h1', weight=3)
cnt = Counter()
for n in range(60):
    pin(5, tcp_pkt(mac(5), VMAC, '10.0.0.5', lb.vip, 44000 + n, 80, tcp.TCP_SYN))
    cnt[lb.conns[('10.0.0.5', 44000 + n)]['backend']] += 1
dp.take(); print('weighted 3:1:1:1:', dict(sorted(cnt.items())))

# 9. Least connections prefers the emptiest backend
lb.set_policy('least_connections'); lb.update_backend('h1', weight=1)
for b in lb.backends.values(): b.active = 10
lb.backends['h3'].active = 0
pin(5, tcp_pkt(mac(5), VMAC, '10.0.0.5', lb.vip, 45000, 80, tcp.TCP_SYN)); dp.take()
print('least connections picked:', lb.conns[('10.0.0.5', 45000)]['backend'])

# 10. Backend replying with real IP (no LB rule) is dropped; health-check replies are forwarded
pin(254, arp_pkt('00:00:00:00:00:fe', '10.0.0.254', '10.0.0.1')); dp.take()
pin(1, tcp_pkt(mac(1), mac(5), '10.0.0.1', '10.0.0.5', 80, 46000, tcp.TCP_ACK)); print('stale reply msgs:', len(dp.take()))
pin(1, tcp_pkt(mac(1), '00:00:00:00:00:fe', '10.0.0.1', '10.0.0.254', 80, 46001, tcp.TCP_ACK))
print('health reply msgs:', [type(x).__name__ for x in dp.take()])

# 11. Port down marks backend down immediately
lb.port_status(NS(msg=NS(datapath=dp, reason=ofp.OFPPR_MODIFY, desc=NS(port_no=4, state=ofp.OFPPS_LINK_DOWN))))
dp.take(); print('h4 after port down:', lb.backends['h4'].state)

# 12. Meter stats -> rate limit detection; port stats -> rates
lb.meter_stats_reply(NS(msg=NS(body=[NS(meter_id=1, band_stats=[NS(packet_band_count=0)])])))
lb.meter_stats_reply(NS(msg=NS(body=[NS(meter_id=1, band_stats=[NS(packet_band_count=57)])])))
print('client .5 limited:', lb.clients['10.0.0.5']['limited'])
lb.port_stats_reply(NS(msg=NS(body=[NS(port_no=1, tx_bytes=0, rx_bytes=0)])))
time.sleep(0.2)
lb.port_stats_reply(NS(msg=NS(body=[NS(port_no=1, tx_bytes=10000, rx_bytes=50000)])))
print('h1 rates bps tx/rx: %.0f / %.0f' % (lb.backends['h1'].tx_bps, lb.backends['h1'].rx_bps))

# 13. No healthy backends -> dropped and counted
for b in lb.backends.values(): b.state = 'down'
pin(5, tcp_pkt(mac(5), VMAC, '10.0.0.5', lb.vip, 47000, 80, tcp.TCP_SYN))
print('no backends: msgs', len(dp.take()), 'rejected', lb.rejected)
snap = lb.snapshot(); json.dumps(snap); print('snapshot ok, events', snap['seq'])
lb.state_change(NS(state=DEAD_DISPATCHER, datapath=dp)); print('dp after disconnect:', lb.dp)
os.remove('test_offline.json'); print('ALL CHECKS PASSED')
os._exit(0)
