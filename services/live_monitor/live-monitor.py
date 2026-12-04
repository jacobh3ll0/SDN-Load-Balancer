'''
Live view monitoring service
A flask based service that will read the logs written by all components on
mininet
'''

from flask import Flask, jsonify, request, g
import logging_helpers

app = Flask(__name__)


@app.route("/")
def index():
    return "test"


if __name__ == "__main__":
    # threaded=True lets each backend handle concurrent requests during flood tests
    logging_helpers.clear_file()
    print("LOG FILE CLEARED")
    app.run(host="0.0.0.0", port=8000, threaded=True, use_reloader=True)
    # app.run(host="0.0.0.0", port=80, threaded=True) # remove use_reloader for demo