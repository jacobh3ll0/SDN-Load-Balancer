'''
Backend Web Service
Just a Flask server inside each Mininet host that responds to health checks and
returns its hostname for testing purposes
'''

import socket
import sys
from flask import Flask, jsonify, request, g
import time
import logging
# services/ is on the path because this file is run as a script from it
from live_monitor.logging_helpers import generate_log, set_log_file

# Setup the logger for logging requests
logger = logging.getLogger("backend")
logger.setLevel(logging.INFO)


app = Flask(__name__)
HOSTNAME = sys.argv[1] if len(sys.argv) > 1 else socket.gethostname()
set_log_file(f"/tmp/{HOSTNAME}-events.jsonl") # live-monitor, i.e. /tmp/h1-events.jsonl

# Where the logging gets saved to
LOGGING_DIR = f"/tmp/{HOSTNAME}-requests.log"
handler = logging.FileHandler(LOGGING_DIR)
handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
logger.addHandler(handler)


# How long (in seconds the backend should 'process' a request for)
PROCESSING_TIME = 2

@app.route("/")
def index():
    return jsonify({"backend": HOSTNAME, "status": "ok"}), 200


@app.route("/health")
def health():
    return jsonify({"backend": HOSTNAME, "healthy": True}), 200


# Example curl for mininet
# h5 curl -H "Content-Type: application/json" -d '{"txt": "12"}' 10.0.0.100/work
@app.route('/work', methods = ['POST'])
def work():
    time.sleep(PROCESSING_TIME)
    return jsonify({"backend": HOSTNAME, "ms_took": (PROCESSING_TIME)*1000}), 200

# Logging - Start the timer
@app.before_request
def start_timer():
    g.start = time.time()

# After the request has finished, log it
# Logs end up in /tmp/{HOSTNAME}-requests.log
# i.e. /tmp/h1-requests.log
@app.after_request
def log(response):
    if request.path != "/health":
        sec = (time.time() - g.start) * 1000
        logger.info("%s %s %s %d %.0fms", request.remote_addr, request.method,
                    request.path, response.status_code, sec)
        # client is ip:port so it matches the controller's conn_assigned/conn_closed events
        generate_log("request", backend=HOSTNAME,
                     client=f"{request.remote_addr}:{request.environ.get('REMOTE_PORT')}",
                     method=request.method, path=request.path,
                     status=response.status_code, ms=round(sec)) # live-monitor
    return response




if __name__ == "__main__":
    # threaded=True lets each backend handle concurrent requests during flood tests
    app.run(host="0.0.0.0", port=80, threaded=True, use_reloader=True)
    # app.run(host="0.0.0.0", port=80, threaded=True) # remove use_reloader for demo