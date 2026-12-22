"""Is a folder there? Asked without ever stopping the hub.

On a network share whose NAS is off, one ``os.path.isdir`` hangs for 10 s or more. Called from the
event loop (every ``/api/state`` did) it froze the whole app until the NAS came back.
"""

import os
import threading
import time

WAIT = 0.1      # how long a caller may wait: a healthy folder answers well within it
GRACE = 5.0     # a check still running after this means "not reachable" (a NAS waking up its disks is not)

_lock = threading.Lock()
_known: dict[str, bool] = {}
_running: dict[str, tuple[float, threading.Event]] = {}


def _check(path: str, done: threading.Event) -> None:
    ok = False
    try:
        ok = os.path.isdir(path)
    finally:
        with _lock:
            _known[path] = ok
            _running.pop(path, None)
        done.set()


def folder_ok(path) -> bool:
    """``os.path.isdir`` that answers within 0.1 s; at most one check per folder is ever pending."""
    path = os.fspath(path or "")
    if not path:
        return False
    now = time.monotonic()
    with _lock:
        started, done = _running.get(path, (0.0, None))
        fresh = done is None
        if fresh:
            started, done = now, threading.Event()
            _running[path] = (now, done)
    if fresh:
        threading.Thread(target=_check, args=(path, done), name="folder check", daemon=True).start()
        done.wait(WAIT)
    with _lock:
        if path in _running and now - started > GRACE:
            return False
        return _known.get(path, True)
