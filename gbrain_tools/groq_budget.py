"""Serialize local Groq requests against the account's one-minute output budget."""

import fcntl
import json
import time
from pathlib import Path
from contextlib import contextmanager

STATE = Path.home() / ".local/state/gbrain"


@contextmanager
def slot():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "groq.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stamp = STATE / "groq-last-request.json"
        last = json.loads(stamp.read_text()).get("at", 0) if stamp.exists() else 0
        remaining = 62 - (time.time() - last)
        if remaining > 0:
            time.sleep(remaining)
        try:
            yield
        finally:
            stamp.write_text(json.dumps({"at": time.time()}))
