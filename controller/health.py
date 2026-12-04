'''
Backend Health Checker
Runs inside the controller and pings the /health endpoint on every backend once a second
It counts fails and passes in a row so one dropped request doesnt knock a backend out of the pool
'''

import urllib.request

from os_ken.lib import hub

class HealthChecker:
    '''
    Runs one checking loop per backend and tells the ServerPool when a backend changes state
    Detection time for a dead backend is usually 2-3 seconds, worst case is around 5.5 (3 fails x (1s interval + 0.8s timeout))
    '''
    def __init__(self, pool, logger, interval=1.0, timeout=0.8, fail_threshold=3, success_threshold=2, on_change=None,
                 port=80, label="web"):
        self.pool = pool
        self.logger = logger
        self.port = port                            # Port of the service's /health endpoint on the backends
        self.label = label                          # Service name, only used so the log lines say which service
        self.interval = interval                    # How often we check each backend (seconds)
        self.timeout = timeout                      # How long we wait before a check counts as failed (seconds)
        self.fail_threshold = fail_threshold        # Fails in a row before we mark a backend down
        self.success_threshold = success_threshold  # Passes in a row before a down backend comes back

        # Optional callback(backend, healthy) so the controller can react when a backend changes state
        # Right now that is just the flow cleanup but the live view can hook in here later
        self.on_change = on_change

        # {backend ip: fails in a row} and {backend ip: passes in a row}
        self.fail_count = {ip: 0 for ip in pool.order}
        self.success_count = {ip: 0 for ip in pool.order}

        self.threads = []
        self.started = False

    def start(self):
        '''
        Starts one green thread per backend, calling it twice does nothing
        '''
        if self.started:
            return
        self.started = True
        for ip in self.pool.order:
            self.threads.append(hub.spawn(self._check_loop, ip))
        self.logger.info("*** Health checker started (%s, port %d): interval=%ss timeout=%ss down after %d fails, up after %d passes",
                         self.label, self.port, self.interval, self.timeout, self.fail_threshold, self.success_threshold)

    def probe(self, ip):
        '''
        Sends one GET to http://ip:port/health, only a 200 counts as a pass
        '''
        try:
            with urllib.request.urlopen(f"http://{ip}:{self.port}/health", timeout=self.timeout) as resp:
                return resp.status == 200
        except Exception:
            # Timeout, refused, host unreachable, bad status, they all just count as a fail
            return False

    def _check_loop(self, ip):
        while True:
            self.record_result(ip, self.probe(ip))
            hub.sleep(self.interval)

    def record_result(self, ip, ok):
        '''
        Updates the counters for one backend and flips its health once it hits a threshold
        '''
        backend = self.pool.backends[ip]

        if ok:
            self.fail_count[ip] = 0
            self.success_count[ip] += 1
            if not backend.healthy and self.success_count[ip] >= self.success_threshold:
                if self.pool.set_health(ip, True):
                    self.logger.info("*** HEALTH: %s/%s (%s) is UP after %d successful checks", self.label, backend.name, ip, self.success_count[ip])
                    self._notify(backend, True)
        else:
            self.success_count[ip] = 0
            self.fail_count[ip] += 1
            if backend.healthy and self.fail_count[ip] >= self.fail_threshold:
                if self.pool.set_health(ip, False):
                    self.logger.warning("*** HEALTH: %s/%s (%s) is DOWN after %d failed checks", self.label, backend.name, ip, self.fail_count[ip])
                    self._notify(backend, False)

    def mark_down_now(self, ip, reason):
        '''
        Skips the fail threshold and marks the backend down right away
        Used when the switch tells us the link dropped so we dont have to wait for 3 failed checks
        '''
        backend = self.pool.backends.get(ip)
        if backend is None:
            return
        self.success_count[ip] = 0
        self.fail_count[ip] = self.fail_threshold
        if self.pool.set_health(ip, False):
            self.logger.warning("*** HEALTH: %s/%s (%s) is DOWN immediately (%s)", self.label, backend.name, ip, reason)
            self._notify(backend, False)

    def _notify(self, backend, healthy):
        if self.on_change:
            self.on_change(backend, healthy)
