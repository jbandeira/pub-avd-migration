"""In-memory feed of what the app runs in the background (Azure REST calls, Azure CLI commands, migration
step commands and their output), shown in the console docked at the bottom of the page.

Only text that is already safe to display goes in: no tokens, no request bodies, step output masked by the executor.
"""
import itertools
import threading
from collections import deque
from datetime import datetime

MAX_ENTRIES = 5000

_lock = threading.Lock()
_seq = itertools.count(1)
_entries = deque(maxlen=MAX_ENTRIES)


def log(source, kind, text):
    """kind: cmd (a command or request), out (its output), ok, err, info."""
    with _lock:
        for line in str(text).splitlines() or [""]:
            _entries.append({"seq": next(_seq), "time": datetime.now().strftime("%H:%M:%S"),
                             "source": source, "kind": kind, "text": line[:2000]})


def since(seq, limit=1000):
    with _lock:
        newer = [e for e in _entries if e["seq"] > seq]
        last = _entries[-1]["seq"] if _entries else 0
    return {"entries": newer[-limit:], "last": last, "truncated": len(newer) > limit}
