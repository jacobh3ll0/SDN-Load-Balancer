# Live Demo

## Terminal Config
Setup the 4 terminals, `tmux` preferred.

Start the monitor:
```sh
.venv/bin/python services/live_monitor/live-monitor.py
```

Start Mininet
```sh
sudo env LB_SUBNET=10.77.0 LB_COUNT=2 .venv/bin/python topology/topo.py
```

Start the load balancers
```sh
LB_SUBNET=10.77.0 LB_ID=1 .venv/bin/osken-manager --ofp-tcp-listen-port 6653 controller/lb_app.py
```
```sh
LB_SUBNET=10.77.0 LB_ID=2 .venv/bin/osken-manager --ofp-tcp-listen-port 6654 controller/lb_app.py
```

## Scenario 1: Single Request
Single request: `h5 curl 10.77.0.100`

Show the controllers rules it just made for that tcp connection
```sh
sh ovs-ofctl -O OpenFlow13 dump-flows s1 | grep priority=10
```

## Scenario 2: Many Requests
We're going to wrap the whole thing in py so both h5 and h6 can send requests at the same time.

```sh
py h5.cmd('python3 client.py --duration 15 -c 4 --quiet > /dev/null 2>&1 &'), h6.cmd('python3 client.py --duration 15 -c 4 --quiet > /dev/null 2>&1 &')
```

## Scenario 3 + 4: Failure During a Flood

Start two 45 s floods
```sh
h5 python3 client.py --duration 45 -c 4 --quiet > /dev/null 2>&1 &
```
```sh
h6 python3 client.py --duration 45 -c 4 --quiet > /dev/null 2>&1 &
```

Kill whatever is listening on TCP port 80
```sh
h2 fuser -k 80/tcp
```

Restore h2
```sh
h2 .venv/bin/python services/backend.py 'h2' > /tmp/h2.log 2>&1 &
```

Take h3’s link down, it leaves the pool right away instead of waiting for the health checks
```sh
link s1 h3 down
```

Bring it back, it rejoins after 2 passing health checks
```sh
link s1 h3 up
```

## Scenario 5: Websocket Session Survives a Failure
Open a websocket session called alice, in the background so the CLI stays free
```sh
h5 python3 ws_client.py --session alice > /tmp/alice.log 2>&1 &
```

Watch it in the spare terminal, it shows which backend has the session
```sh
tail -f /tmp/alice.log
```

Kill whatever is listening on TCP port 8080 on the backend that has alice (h2 here, use whichever one the log shows)
```sh
h2 fuser -k 8080/tcp
```

The log shows `resumed on h3 (was h2), count continues from N`

h2 only left the websocket pool, its web server still answers
```sh
h6 for i in 1 2 3 4; do curl -s 10.77.0.100; echo; done
```

Restore h2’s websocket server
```sh
h2 .venv/bin/python services/ws_backend.py h2 http://10.77.0.254:9000 > /tmp/h2-ws.log 2>&1 &
```

Leave alice running for scenario 6

## Scenario 6: Load Balancer Failover
Check which load balancer s1 has as its master
```sh
sh ovs-vsctl --columns=target,role list controller
```

Start two 45 s floods
```sh
h5 python3 client.py --duration 45 -c 4 --quiet > /dev/null 2>&1 &
```
```sh
h6 python3 client.py --duration 45 -c 4 --quiet > /dev/null 2>&1 &
```

Stop the master with Ctrl+C in LB 1’s terminal. About 2 s later LB 2 logs `*** HA: load balancer 2 is now the MASTER`, the floods lose about 3 s of new connections and alice keeps counting

Check s1 switched masters
```sh
sh ovs-vsctl --columns=target,role list controller
```

Start LB 1 again, it joins as a slave and does not take the master role back

LB 1’s terminal:
```sh
LB_SUBNET=10.77.0 LB_ID=1 .venv/bin/osken-manager --ofp-tcp-listen-port 6653 controller/lb_app.py
```

Stop alice
```sh
h5 pkill -f ws_client.py
```

## Scenario 7: Selection Policies
Restart both balancers with weighted round robin, h1 gets 3 of every 6 connections

LB 1’s terminal:
```sh
LB_SUBNET=10.77.0 LB_POLICY=weighted_round_robin LB_WEIGHTS=h1=3 LB_ID=1 .venv/bin/osken-manager --ofp-tcp-listen-port 6653 controller/lb_app.py
```

LB 2’s terminal:
```sh
LB_SUBNET=10.77.0 LB_POLICY=weighted_round_robin LB_WEIGHTS=h1=3 LB_ID=2 .venv/bin/osken-manager --ofp-tcp-listen-port 6654 controller/lb_app.py
```

Start a flood, Share of requests in the live view settles at about 50% for h1
```sh
h5 python3 client.py --duration 30 -c 4 --quiet > /dev/null 2>&1 &
```

## Scenario 8: Rate Limiting
Restart both balancers with rate limiting

*Each client is capped at 2000kbits/s

*every download is 512kb

*so h5 can get (at most) 1 every 2 seconds

LB 1’s terminal:

```sh
LB_SUBNET=10.77.0 LB_RATE_KBPS=2000 LB_ID=1 .venv/bin/osken-manager --ofp-tcp-listen-port 6653 controller/lb_app.py
```

LB 2’s terminal:
```sh
LB_SUBNET=10.77.0 LB_RATE_KBPS=2000 LB_ID=2 .venv/bin/osken-manager --ofp-tcp-listen-port 6654 controller/lb_app.py
```

Now start flooding with large downloads (`/blob`) (kb = kilobytes). 8 Workers, each requesting 512kb.
```sh
h5 python3 client.py --path "/blob?kb=512" -c 8 --duration 30 --quiet > /dev/null 2>&1 &
```

```sh
h6 python3 client.py --delay 0.1 --duration 30 --quiet > /dev/null 2>&1 &
```
