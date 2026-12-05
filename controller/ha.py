'''
Several Load Balancers (high availability)
More than one controller can run the load balancer at the same time, all connected to s1. s1 only sends packets to
one of them (the OpenFlow "master"), the others are "slaves" that keep their health checks running and wait.
If the master stops, the lowest numbered load balancer that is still alive asks s1 to make it the master

How they find each other: every load balancer sends a small UDP heartbeat ({id, role}) to the others on localhost
every 0.5 s. A load balancer that has been silent for 2 s is dead. Rules:
  - after starting, listen for 2 s first so a load balancer that is already running keeps being master
  - nobody is master and I am the lowest id alive: I promote myself
  - I am master and a lower id is also master (they were apart and found each other again): I demote myself
  - a load balancer that comes back never takes over, it joins as a slave (no flapping)

The rules s1 installed stay in the switch when the master dies, so connections that are already open keep working
through the whole handover, only brand new connections have to wait for the new master (about 2-3 s)
'''

import json
import socket
import time

from os_ken.lib import hub

import lb_config


class HAGroup:
    '''
    One instance per load balancer process. It owns the heartbeats and decides the role, the controller is told through
    the callbacks and does the OpenFlow side (role request, rebuilding its state)
    '''
    def __init__(self, my_id, count, logger, on_promote, on_demote, on_decision):
        self.my_id = my_id
        self.peer_ids = [i for i in range(1, count + 1) if i != my_id]
        self.logger = logger
        self.on_promote = on_promote            # callback(), this load balancer just became the master
        self.on_demote = on_demote              # callback(), this load balancer just stopped being the master
        self.on_decision = on_decision          # callback(fresh), once after the listening period, fresh = nobody else was alive
        self.role = "slave"
        self.seen = {}                          # {peer id: (time of last heartbeat, its role)}
        self.grace_end = time.time() + lb_config.HEARTBEAT_TIMEOUT
        self.decided = False
        self.sock = None

    def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", lb_config.HEARTBEAT_BASE_PORT + self.my_id))
        hub.spawn(self._receive_loop)
        hub.spawn(self._send_and_elect_loop)
        self.logger.info("*** HA: load balancer %d of %d started, listening for peers %s for %.0f s before deciding a role",
                         self.my_id, len(self.peer_ids) + 1, self.peer_ids, lb_config.HEARTBEAT_TIMEOUT)

    def alive_peers(self):
        now = time.time()
        return {pid: role for pid, (seen_at, role) in self.seen.items() if now - seen_at < lb_config.HEARTBEAT_TIMEOUT}

    def peer_summary(self):
        '''
        For the live view: every other load balancer and whether it is alive and what it is doing
        '''
        alive = self.alive_peers()
        return [{"id": pid, "alive": pid in alive, "role": alive.get(pid)} for pid in self.peer_ids]

    def _receive_loop(self):
        while True:
            try:
                data, _ = self.sock.recvfrom(1024)
                beat = json.loads(data)
                if beat.get("id") in self.peer_ids:
                    self.seen[beat["id"]] = (time.time(), beat.get("role", "slave"))
            except (ValueError, OSError):
                hub.sleep(0.1)

    def _send_and_elect_loop(self):
        while True:
            message = json.dumps({"id": self.my_id, "role": self.role}).encode()
            for pid in self.peer_ids:
                try:
                    self.sock.sendto(message, ("127.0.0.1", lb_config.HEARTBEAT_BASE_PORT + pid))
                except OSError:
                    pass
            self._elect()
            hub.sleep(lb_config.HEARTBEAT_INTERVAL)

    def _elect(self):
        if time.time() < self.grace_end:
            return
        alive = self.alive_peers()
        if not self.decided:
            self.decided = True
            # A new run if nobody is master yet and I'm the lowest id alive (the same test as promoting below),
            # so exactly one load balancer clears the log however close together they were started
            self.on_decision(fresh="master" not in alive.values() and self.my_id == min(list(alive) + [self.my_id]))

        masters = [pid for pid, role in alive.items() if role == "master"]
        if self.role == "master":
            if masters and min(masters) < self.my_id:
                self.logger.warning("*** HA: load balancer %d is also master and has the lower id, stepping down", min(masters))
                self.role = "slave"
                self.on_demote()
        elif not masters:
            # Nobody is master, the lowest id that is alive takes it so two slaves never both promote
            if self.my_id == min(list(alive) + [self.my_id]):
                self.logger.warning("*** HA: no master among the load balancers, load balancer %d takes over", self.my_id)
                self.role = "master"
                self.on_promote()
