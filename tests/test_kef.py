"""KEF plugin against a fake speaker on 127.0.0.1: register decoding, lost/split replies,
availability and logging while it is off, and no write of default settings before the first read."""
import asyncio
import logging
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub.core import Hub  # noqa: E402
from hub.plugins import kef  # noqa: E402


class Speaker:
    def __init__(self):
        self.regs = {kef.REG_SOURCE: 2 + 64, kef.REG_VOLUME: 30, kef.REG_CONTROL: 0}  # Wifi, R/L, 20 min
        self.mode, self.writes = "ok", []

    async def handle(self, reader, writer):
        while True:
            msg = await reader.read(100)
            if not msg:
                break
            if self.mode == "silent":
                continue
            if msg[0] == ord("S"):
                self.writes.append((msg[1], msg[3]))
                self.regs[msg[1]] = msg[3]
                writer.write(kef.OK)
                continue
            reply = bytes([82, msg[1], 0x81, self.regs[msg[1]], 0])
            if self.mode == "split":
                self.mode = "ok"
                writer.write(reply[:2])
                await writer.drain()
                await asyncio.sleep(0.05)
                writer.write(reply[2:])
            else:
                writer.write(reply)
        writer.close()


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))


def run(body):
    async def go():
        sp = Speaker()
        srv = await asyncio.start_server(sp.handle, "127.0.0.1", 0)
        kef.PORT, kef.TIMEOUT = srv.sockets[0].getsockname()[1], 0.2
        with tempfile.TemporaryDirectory() as d:
            hub = Hub({"homekit": {"enabled": False}}, Path(d))
            p = kef.KefPlugin(hub, {"host": "127.0.0.1", "poll_interval": 3600})
            log = Records()
            p.log.addHandler(log)
            p.log.setLevel(logging.INFO)
            try:
                await body(sp, p, hub.entities, log)
            finally:
                await p.stop()
                p.log.removeHandler(log)
                srv.close()
    asyncio.run(go())


def test_off_speaker_logs_once_and_does_not_flap():
    async def body(sp, p, ents, log):
        await p.start()
        assert ents[p.eid].available and ents[p.eid].state["volume"] == 30
        sp.mode = "silent"
        await p.client.close()
        await p.poll()
        assert ents[p.eid].available, "one lost reply must not mark it unavailable"
        for _ in range(3):
            await p.poll()
        assert not ents[p.eid].available
        assert [lv for lv, _m in log.lines] == ["WARNING"], log.lines
        assert not log.lines[0][1].endswith(": "), "a timeout has no message of its own"
        try:
            await p.set_volume(10)
            raise AssertionError("no error")
        except ConnectionError as err:
            assert str(err)
        sp.mode = "ok"
        await p.poll()
        assert ents[p.eid].available and log.lines[-1][0] == "INFO"
    run(body)


def test_split_reply_does_not_desync():
    async def body(sp, p, ents, log):
        await p.start()
        sp.mode = "split"
        try:
            await p.client.get(kef.REG_SOURCE)
        except ConnectionError:
            pass
        await asyncio.sleep(0.1)
        assert await p.client.get(kef.REG_VOLUME) == 30
    run(body)


def test_first_command_keeps_standby_and_orientation():
    async def body(sp, p, ents, log):
        sp.mode = "silent"
        await p.start()
        sp.mode = "ok"
        await p.turn_on("Opt")
        assert sp.writes == [(kef.REG_SOURCE, kef.SOURCES["Opt"] + 64)], sp.writes
    run(body)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
