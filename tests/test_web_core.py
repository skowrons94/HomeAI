"""Core web API: login, requests from other sites, compression, bad input, stopping, history writes.
Run: python tests/test_web_core.py"""

import asyncio
import gzip
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from hub.core import Entity, Hub  # noqa: E402
from hub.store import Store  # noqa: E402
from hub.web import WebServer  # noqa: E402


def with_web(fn, password=""):
    async def go():
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "static").mkdir()
            (root / "static" / "a.js").write_text("export default 1;\n" * 200)
            (root / "static" / "a.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'>" + "<g/>" * 500 + "</svg>")
            (root / "static" / "a.json").write_text(json.dumps({"k": "v" * 3000}))
            hub = Hub({"homekit": {"enabled": False}}, root / "data") if (root / "data").mkdir() is None else None
            hub.add_entity(Entity(id="t.x", name="X", kind="sensor", plugin="t", state={}))
            server = WebServer(hub, {"password": password}, root / "static")
            async with TestClient(TestServer(server.build()), auto_decompress=False) as client:
                await fn(client, server, hub)
            hub.store.close()
    asyncio.run(go())


def test_login_accents():
    async def t(c, server, hub):
        assert (await c.post("/api/login", json={"password": "citta"})).status in (401, 403)
        assert (await c.get("/api/state")).status == 401
        assert (await c.post("/api/login", json={"password": "città"})).status == 200
    with_web(t, "città")


def test_other_sites_refused():
    async def t(c, server, hub):
        async def post(**headers):
            headers = {k.replace("_", "-"): v for k, v in headers.items()}
            return (await c.post("/api/notifications/clear", headers=headers)).status
        own = f"{c.host}:{c.port}"
        assert await post(Origin="http://evil.example") == 403
        assert await post(Origin="null") == 403
        assert await post(Origin="http://evil.example", Sec_Fetch_Site="cross-site") == 403
        assert await post(Origin="http://evil.example", Sec_Fetch_Site="same-site") == 403
        assert await post() == 200                                   # curl, the Deck agent
        assert await post(Origin=f"http://{own}") == 200
        # behind a proxy
        assert await post(Origin="https://casa.example", X_Forwarded_Host="casa.example") == 200
        assert await post(Origin="https://casa.example", Sec_Fetch_Site="same-origin") == 200
        # plugin routes are covered too
        r = await c.post("/api/p/media/download", headers={"Origin": "http://evil.example"}, data="{}")
        assert r.status == 403
    with_web(t)


def test_compressed_once():
    async def t(c, server, hub):
        for name in ("a.js", "a.svg", "a.json"):
            r = await c.get(f"/static/{name}", headers={"Accept-Encoding": "gzip"})
            raw = await r.read()
            assert r.headers.getall("Content-Encoding") == ["gzip"], (name, r.headers)
            assert gzip.decompress(raw) == (server.static_dir / name).read_bytes(), name
            r2 = await c.get(f"/static/{name}", headers={"Accept-Encoding": "gzip", "If-None-Match": r.headers["ETag"]})
            assert r2.status == 304 and not await r2.read()
            plain = await c.get(f"/static/{name}", headers={"Accept-Encoding": "identity"})
            assert await plain.read() == (server.static_dir / name).read_bytes()
        hub.store.add_notification("x" * 3000)
        r = await c.get("/api/notifications", headers={"Accept-Encoding": "gzip"})
        assert json.loads(gzip.decompress(await r.read()))[0]["title"] == "x" * 3000
        # an edited file is served at once
        (server.static_dir / "a.js").write_text("changed" * 300)
        r = await c.get("/static/a.js", headers={"Accept-Encoding": "gzip"})
        assert gzip.decompress(await r.read()) == b"changed" * 300
    with_web(t)


def test_bad_input_is_400():
    async def t(c, server, hub):
        for method, url, body in (("patch", "/api/entities/t.x", {"hidden": "false"}),
                                  ("patch", "/api/entities/t.x", {"name": 123}),
                                  ("patch", "/api/entities/t.x", ["a"]),
                                  ("post", "/api/entities/t.x/on", [1]),
                                  ("put", "/api/settings/core/web", {"values": [1]})):
            r = await getattr(c, method)(url, json=body)
            assert r.status == 400, (method, url, body, r.status)
        for hours in ("inf", "nan", "-1", "x"):
            assert (await c.get(f"/api/history/t.x?hours={hours}")).status == 400, hours
        assert hub.entities["t.x"].name == "X"
    with_web(t)


def test_stop_with_open_tab():
    async def t(c, server, hub):
        async with c.get("/api/events", timeout=aiohttp.ClientTimeout(total=None)) as r:
            assert r.status == 200
            for _i in range(100):
                if server._streams:
                    break
                await asyncio.sleep(0.01)
            assert len(server._streams) == 1
            t0 = time.monotonic()
            await server.stop()
            await asyncio.wait_for(r.content.read(), 5)     # the stream ends
            assert time.monotonic() - t0 < 5 and not server._streams
    with_web(t)


def test_history_queue():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "h.db"
        s = Store(path)
        now = time.time()
        # another thread is busy writing: a sample from the event loop must not wait for it
        held, release = threading.Event(), threading.Event()

        def hog():
            with s.lock:
                held.set()
                release.wait(5)
        th = threading.Thread(target=hog)
        th.start()
        held.wait()
        t0 = time.monotonic()
        s.add_history("a", "v", 1.0, now)
        waited = time.monotonic() - t0
        release.set()
        th.join()
        assert waited < 0.5, waited
        s.add_history("a", "v", 3.0, now)
        assert s.history("a", "v", now - 3600)[0][1:] == [2.0, 1.0, 3.0]     # a read sees them at once
        s.add_history("a", "v", 5.0, now)
        s.close()                                                            # nothing lost on stop
        s = Store(path)
        assert s.history("a", "v", now - 3600)[0][1:] == [3.0, 1.0, 5.0]
        # old rows are pruned, recent ones kept
        sid = s._series[("a", "v")]
        s.execute("INSERT INTO h1m VALUES(?,?,1,1,1,1)", (sid, int(now) - 3 * 86400))
        s._last_prune = 0
        s.add_history("a", "v", 5.0, now)
        s.flush_history()
        assert s.query("SELECT COUNT(*) AS n FROM h1m")[0]["n"] == 1
        s.close()


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"{len(tests)} tests passed")
