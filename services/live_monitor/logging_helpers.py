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

def read_log(path, offset=0):
    """
    Reads the events that were added to a log file after the given byte offset
    Returns (events, new_offset), the monitor keeps the new offset and passes it back next time
    so every event is only read once. A half written last line is left for the next call.
    If the file got smaller than the offset it was cleared (new run), so we start from the top again
    """
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            if f.tell() < offset:
                offset = 0
            f.seek(offset)
            data = f.read()
    except FileNotFoundError:
        return [], 0

    # Only use the data up to the last newline, anything after it is a line still being written
    end = data.rfind(b"\n")
    if end == -1:
        return [], offset

    events = []
    for line in data[:end].splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue    # A damaged line, skip it instead of breaking the monitor
    return events, offset + end + 1

def clear_file():
    """Clears the jsonl log file"""
    with open(LOG_DIR, "w") as f:
        f.write("")

if __name__ == "__main__":
    generate_log("test", client=1, test=2)
