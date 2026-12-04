'''
Backend Pool State and Selection Policies
This basically defines the backend class that we can use to keep track of the state of each server and some other info on it
Also used to implement the selection policies for picking which backend to give a new connection to
'''

import time

class Backend:
    '''
    This will represent a single backend web sever in MiniNet
    Will store the static network addressing info as well as live traffic and health counters
    '''
    def __init__(self, name: str, ip: str, mac: str, port: int, weight: int = 1):
        self.name = name                        # hostname
        self.ip = ip                            # IP address
        self.mac = mac                          # MAC address
        self.port = port                        # Port on s1
        self.weight = weight                    # Share of new connections for weighted round robin
        self.current_weight = 0                 # Running score used by weighted round robin, see select_backend
        self.healthy = True                     # Is this backend healthy or not
        self.active_connections = 0             # Current open connections to this backend
        self.total_connections = 0              # Total connections to this backend since controller start
        self.last_state_change = 0.0            # Timestamp of last state change (healthy/unhealthy)


class Service:
    '''
    One service the VIP offers (for example web on port 80, websockets on port 8080)
    Every service has its own pool, so a backend can be healthy for one service and down for another
    The index is part of the flow cookie, see lb_app.cookie_for, so the switch's counters can be told apart per service
    '''
    def __init__(self, index: int, name: str, port: int, pool: "ServerPool", idle_timeout: int):
        self.index = index                      # Position in the service list, 0 for the first
        self.name = name                        # Short name used in the logs, e.g. "web"
        self.port = port                        # TCP port clients use on the VIP, also the port on the backends
        self.pool = pool
        self.idle_timeout = idle_timeout        # Seconds of silence before s1 removes a connection's rules
        self.health = None                      # The HealthChecker for this service, set by the controller


class ServerPool:
    '''
    Will manage the server pool and implement selection policies manually
    '''
    def __init__(self, backends: list[Backend], policy: str = "round_robin"):
         # Dictionary for quick look ups, {str, Backend}, holds IP and Backend object for each backend
        self.backends = {b.ip: b for b in backends}        

        # We want a seperate list of backend IPs in the order they were added to the pool
        # This is so we can implement Round Robin selection without having to sort the dictionary each time
        self.order: list[str] = [b.ip for b in backends]

        # Selection policy, default is round_robin but we will probably add more later
        # Alex: added least_connections, we only need random now
        self.policy = policy

        # Track the next slot in round robin selection, this is a simple integer index into the order list
        self.rr_index = 0

    def get_healthy_backends(self) -> list[Backend]:
        '''
        Returns a list of healthy backends in the pool
        We call it with the orders list so we can maintain the order of backends (important for round robin)
        '''
        return [self.backends[ip] for ip in self.order if self.backends[ip].healthy]

    def select_backend(self) -> Backend | None:
        '''
        Picks one healthy backend for a new TCP connection and increments its counters
        Returns None if there is no healthy backend available
        '''
        healthy = self.get_healthy_backends()
        if not healthy:
            return None

        # TODO: Implement more selection policies here, right now i just have round robin but we can add least connections or random etc
        # Alex: did least connections, we only need random now
        if self.policy == "round_robin":
            # Default to Round Robin Policy
            # Round robin just cycles through the healthy backends in order and picks the next one for each new connection
            chosen = healthy[self.rr_index % len(healthy)]
            self.rr_index += 1
        elif self.policy == "least_connections":
            # Least connections picks the healthy backend with the fewest open connections right now
            # If theres a tie we go with whoever has served the fewest in total, otherwise short connections
            # keep everyone at 0 active and it would always land on the first backend
            # min() keeps the first match so a tie after that goes to whoever is first in the pool order
            chosen = min(healthy, key=lambda b: (b.active_connections, b.total_connections))
        elif self.policy == "weighted_round_robin":
            # Smooth weighted round robin: every pick, each healthy backend adds its weight to its score,
            # the highest score wins and then pays back the total weight of the healthy backends
            # Over one full cycle each backend is picked exactly weight times, and the picks are spread out
            # (3,1,1,1 gives h1 h1 h2 h1 h3 h4 instead of h1 h1 h1 h2 h3 h4)
            total = sum(b.weight for b in healthy)
            for b in healthy:
                b.current_weight += b.weight
            chosen = max(healthy, key=lambda b: b.current_weight)
            chosen.current_weight -= total
        else:
            raise NotImplementedError(f"Selection policy {self.policy} is not implemented yet")

        chosen.active_connections += 1
        chosen.total_connections += 1
        return chosen

    def release_connection(self, backend_ip: str):
        '''
        Decrements the active connection counter for a backend when a connection is closed
        '''
        backend = self.backends.get(backend_ip)
        if backend and backend.active_connections > 0:
            backend.active_connections -= 1

    def set_health(self, backend_ip: str, healthy: bool):
        '''
        Swaps the health state of a backend and updates the last_state_change timestamp
        Only returns true if the health state actually changes, otherwise its false
        '''
        backend = self.backends.get(backend_ip)

        # if backend dont exist or if its already at the state its trying to be set to
        if not backend or backend.healthy == healthy:
            return False

        backend.healthy = healthy
        backend.last_state_change = time.time()

        # The weighted round robin score only makes sense while the backend is in the rotation, start fresh either way
        backend.current_weight = 0

        # Anything that was open on a backend that just went down is dead, so reset the count
        # If we dont, least connections would avoid it after it recovers because of the old number
        if not healthy:
            backend.active_connections = 0
        return True

    def get_by_port(self, port: int) -> Backend | None:
        '''
        Returns the backend object for a given port on s1
        '''
        for backend in self.backends.values():
            if backend.port == port:
                return backend
        return None