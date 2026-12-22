"""Apple TV remote: presses answer at once, a dead connection is replaced."""

import asyncio
import gc
import sys
import tempfile
import time
import weakref
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub.core import Hub  # noqa: E402
from hub.plugins import appletv  # noqa: E402


class FakeRemote:
    def __init__(self, log, hang=False):
        self.log, self.hang = log, hang

    def __getattr__(self, key):
        async def press():
            if self.hang:
                await asyncio.sleep(60)  # dead socket: never answers
            self.log.append(key)
        return press


class FakeATV:
    def __init__(self, log, hang=False):
        self.remote_control = FakeRemote(log, hang)


def make(tmp):
    hub = Hub({"homekit": {"enabled": False}}, Path(tmp))
    p = appletv.AppleTVPlugin(hub, {})
    p.creds, p.identifier = {"Companion": "x"}, "id"
    hub.add_entity(appletv.Entity(p.eid, "Apple TV", "media_player", "appletv"))
    return hub, p


def test_presses_are_queued_and_sent_in_order():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            hub, p = make(d)
            sent = []
            p.atv = FakeATV(sent)
            worker = asyncio.ensure_future(p._press_worker())
            t = time.monotonic()
            for k in ("down", "down", "select"):
                assert await p.remote(k) == {"queued": True}
            assert time.monotonic() - t < 0.05  # the app never waits for the TV
            await asyncio.sleep(0.05)
            assert sent == ["down", "down", "select"]
            worker.cancel()
    asyncio.run(run())


def test_dead_connection_is_replaced_and_press_retried():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            hub, p = make(d)
            sent = []
            p.atv = FakeATV(sent, hang=True)
            reconnects = []

            async def ensure():
                if p.atv is None:
                    reconnects.append(1)
                    p.atv = FakeATV(sent)

            async def disconnect():
                p.atv = None

            p._ensure_connected, p._disconnect = ensure, disconnect
            appletv.PRESS_TIMEOUT = 0.1
            worker = asyncio.ensure_future(p._press_worker())
            await p.remote("select")
            await asyncio.sleep(0.4)
            assert reconnects == [1] and sent == ["select"]
            worker.cancel()
    asyncio.run(run())


def test_stale_presses_dropped():
    async def run():
        with tempfile.TemporaryDirectory() as d:
            hub, p = make(d)
            sent = []
            p.atv = FakeATV(sent)
            p._presses.put_nowait(("up", time.monotonic() - 60))
            await p.remote("down")
            worker = asyncio.ensure_future(p._press_worker())
            await asyncio.sleep(0.05)
            assert sent == ["down"]
            worker.cancel()
    asyncio.run(run())



def test_two_callers_connect_once():
    """The watchdog and a key press arriving together used to open two connections and leak one."""
    async def run():
        with tempfile.TemporaryDirectory() as d:
            hub, p = make(d)
            made = []

            class Conf:
                name, address = "tv", "h"
                device_info = type("I", (), {"model": "x"})()

                def set_credentials(self, *a):
                    pass

            async def scan(timeout=5):
                await asyncio.sleep(0.02)
                return [Conf()]

            async def connect(conf, loop):
                atv = type("A", (), {})()
                atv.push_updater = type("U", (), {"start": lambda s: None})()
                atv.metadata = type("M", (), {"playing": lambda s: asyncio.sleep(0)})()
                made.append(atv)
                return atv

            async def update(playing):
                pass

            p._scan, p._update_from = scan, update
            import pyatv
            real, pyatv.connect = pyatv.connect, connect
            try:
                await asyncio.gather(p._ensure_connected(), p._ensure_connected())
            finally:
                pyatv.connect = real
            assert len(made) == 1, len(made)
    asyncio.run(run())



def test_listeners_survive_garbage_collection():
    """pyatv keeps weak references: listeners created inline were collected at once, so
    now-playing, power and connection-lost events never arrived."""
    async def run():
        with tempfile.TemporaryDirectory() as d:
            hub, p = make(d)

            class Producer:   # like pyatv's StateProducer
                _ref = None
                listener = property(lambda s: s._ref() if s._ref else None,
                                    lambda s, v: setattr(s, "_ref", weakref.ref(v)))

            class ATV(Producer):
                def __init__(self):
                    self.push_updater = type("U", (Producer,), {"start": lambda s: None, "stop": lambda s: None})()
                    self.power = Producer()
                    self.metadata = type("M", (), {"playing": lambda s: asyncio.sleep(0)})()

                def close(self):
                    return set()

            class Conf:
                name, address = "tv", "h"
                device_info = type("I", (), {"model": "x"})()

                def set_credentials(self, *a):
                    pass

            async def scan(timeout=5):
                return [Conf()]

            async def connect(conf, loop):
                return ATV()

            seen = []

            async def update(playing):
                seen.append(playing)

            p._scan, p._update_from = scan, update
            import pyatv
            from pyatv.const import PowerState
            real, pyatv.connect = pyatv.connect, connect
            try:
                await p._ensure_connected()
                first = p.atv
                seen.clear()
                gc.collect()
                assert first.listener and first.push_updater.listener and first.power.listener
                first.push_updater.listener.playstatus_update(None, "song")
                await asyncio.sleep(0.01)
                assert seen == ["song"], seen
                first.power.listener.powerstate_update(PowerState.Off, PowerState.On)
                assert hub.entities[p.eid].state["on"] is True
                old_push, old_power = first.push_updater.listener, first.power.listener
                await p._disconnect()
                await p._ensure_connected()
                seen.clear()
                old_push.playstatus_update(None, "late")
                old_power.powerstate_update(PowerState.On, PowerState.Off)
                await asyncio.sleep(0.01)
                assert seen == [] and hub.entities[p.eid].state["on"] is True
                first = p.atv
                first.listener.connection_lost(None)
                assert p.atv is None and not hub.entities[p.eid].available
            finally:
                pyatv.connect = real
    asyncio.run(run())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
