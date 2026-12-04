import json
import time

LOG_DIR = "/tmp/log.jsonl"

def set_log_file(path):
    """
    Needed to append to /tmp/log.jsonl
    """
    global LOG_DIR
    LOG_DIR = path

def generate_log(event_name, **fields):

    # write to the file with buffering=1 so it only writes when a "\n" is sent
    with open(LOG_DIR, "a", buffering=1) as f:
        f.write(json.dumps({"time": time.time(), "event_name": event_name,
                            **fields}) + "\n")

def read_log():
    pass
    # returns a list of dict objects pulled directly from the

def clear_file():
    """Clears the jsonl log file"""
    with open(LOG_DIR, "w") as f:
        f.write("")

if __name__ == "__main__":
    generate_log("test", client=1, test=2)