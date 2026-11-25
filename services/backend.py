'''
Backend Web Service
Just a Flask server inside each Mininet host that responds to health checks and returns its hostname for testing purposes
'''

import socket
import sys
from flask import Flask, jsonify

app = Flask(__name__)
HOSTNAME = sys.argv[1] if len(sys.argv) > 1 else socket.gethostname()

@app.route("/")
def index():
    return jsonify({"backend": HOSTNAME, "status": "ok"}), 200


@app.route("/health")
def health():
    return jsonify({"backend": HOSTNAME, "healthy": True}), 200


if __name__ == "__main__":
    # threaded=True lets each backend handle concurrent requests during flood tests
    app.run(host="0.0.0.0", port=80, threaded=True)