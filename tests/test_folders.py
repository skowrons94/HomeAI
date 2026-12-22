"""A NAS that is off must not freeze the hub: folder checks answer at once, one pending check per folder."""

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub import folders  # noqa: E402


def test_healthy():
    with tempfile.TemporaryDirectory() as d:
        sub = os.path.join(d, "movies")
        assert folders.folder_ok(sub) is False
        os.mkdir(sub)
        assert folders.folder_ok(sub) is True       # seen at the next call, nothing is cached for long
        os.rmdir(sub)
        assert folders.folder_ok(sub) is False
    assert folders.folder_ok("") is False and folders.folder_ok(None) is False


def test_silent_share():
    go, calls, real, grace = threading.Event(), [], os.path.isdir, folders.GRACE

    def isdir(p):
        calls.append(p)
        go.wait(10)
        return True

    os.path.isdir, folders.GRACE = isdir, 0.3
    try:
        t0 = time.monotonic()
        assert folders.folder_ok("/nas/x") is True      # not known yet: no false alarm
        time.sleep(0.4)
        t1 = time.monotonic()
        assert not any(folders.folder_ok("/nas/x") for _ in range(50))
        assert time.monotonic() - t1 < 0.1 and t1 - t0 < 1 and calls == ["/nas/x"]
        go.set()
        for _ in range(50):
            if folders.folder_ok("/nas/x"):
                break
            time.sleep(0.02)
        assert folders.folder_ok("/nas/x") is True      # the NAS is back
    finally:
        os.path.isdir, folders.GRACE = real, grace


for name, fn in list(globals().items()):
    if name.startswith("test_"):
        fn()
        print("ok", name)
