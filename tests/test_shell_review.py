"""Regression tests for the shell review: notes, sync, system (Python) and the web app shell in
headless Chrome (skipped where Chrome isn't installed)."""

import asyncio
import base64  # noqa: F401
import itertools
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import aiohttp  # noqa: E402

from hub.core import Hub  # noqa: E402
from hub.web import WebServer  # noqa: E402

CHROME = next((c for c in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                           shutil.which("chromium"), shutil.which("google-chrome")) if c and Path(c).exists()), None)


def make_hub(tmp):
    return Hub({"homekit": {"enabled": False}, "plugins": {"notes": {}}}, Path(tmp))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------- Python

def test_saving_a_note_does_not_wait_for_the_phones():
    async def main(tmp):
        hub = make_hub(tmp)
        await hub.start_plugin("notes")

        async def slow(*a, **k):
            await asyncio.sleep(30)
        hub.notify.send = slow

        class Req:
            headers = {}

            async def json(self):
                return {"text": "milk"}
        await asyncio.wait_for(hub.plugins["notes"].r_create(Req()), 2)
        await hub.stop_plugin("notes")
        hub.store.close()
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(main(tmp))


def test_system_sample_updates_entities_on_the_event_loop():
    async def main(tmp):
        hub = make_hub(tmp)
        hub.every = lambda *a, **k: None
        from hub.plugins import system
        p = system.PLUGIN(hub, {})
        await p.start()
        p.last_latency = time.time()   # no internet check in a test
        threads = []
        hub.listeners.append(lambda e: threads.append(threading.get_ident()))
        await p.poll()
        assert threads and set(threads) == {threading.get_ident()}
        assert "usage" in hub.entities["system.cpu"].state
        hub.store.close()
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(main(tmp))


def test_sync_rebuild_is_one_transaction_across_threads():
    from hub.plugins.sync.db import SyncDB
    with tempfile.TemporaryDirectory() as tmp:
        hub = make_hub(tmp)
        db = SyncDB(hub.store)
        repo = Path(tmp) / "repo"
        repo.mkdir()
        errors, stop = [], threading.Event()

        def history():
            n = 0
            while not stop.is_set():
                try:
                    hub.store.add_history("x", "temperature", 1.0, time.time() + n)
                except Exception as err:
                    errors.append(err)
                n += 1
        t = threading.Thread(target=history)
        t.start()
        try:
            for _ in range(300):
                db.rebuild(repo)
        finally:
            stop.set()
            t.join()
        assert not errors, errors[0]
        hub.store.close()


def test_unshareable_watchlist_titles_do_not_starve_the_rest():
    async def main(tmp):
        hub = make_hub(tmp)
        from hub.plugins import sync
        p = sync.PLUGIN(hub, {})
        hub.plugins["media"] = object()
        hub.store.execute("CREATE TABLE media_watchlist (id TEXT, type TEXT)")
        for i in range(sync.WATCHLIST_PER_CYCLE):
            hub.store.execute("INSERT INTO media_watchlist VALUES(?, 'movie')", (f"bad:{i:02}",))
        hub.store.execute("INSERT INTO media_watchlist VALUES('tt0000001', 'series')")
        shared = []

        async def add_event(kind, type_, id_, **kw):
            if id_.startswith("bad"):
                raise ValueError("no IMDb id")
            shared.append(id_)
        p.add_event = add_event
        for _ in range(2):
            await p._mirror_watchlist()
        assert shared == ["tt0000001"]
        hub.store.close()
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(main(tmp))


# ---------------------------------------------------------------- web app in headless Chrome

class Page:
    def __init__(self, profile):
        self.profile, self.port, self.ids, self.pend, self.errors = profile, free_port(), itertools.count(1), {}, []

    async def __aenter__(self):
        self.proc = subprocess.Popen([CHROME, "--headless=new", f"--remote-debugging-port={self.port}",
                                      f"--user-data-dir={self.profile}", "--no-first-run", "about:blank"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.http = aiohttp.ClientSession()
        tabs = []
        for _ in range(80):
            await asyncio.sleep(.25)
            try:
                async with self.http.get(f"http://127.0.0.1:{self.port}/json/list") as r:
                    tabs = [x for x in await r.json() if x["type"] == "page"]
                if tabs:
                    break
            except aiohttp.ClientError:
                pass
        self.ws = await self.http.ws_connect(tabs[0]["webSocketDebuggerUrl"], max_msg_size=0)
        self.reader = asyncio.create_task(self._read())
        for m in ("Runtime.enable", "Page.enable", "Network.enable"):
            await self.cmd(m)
        await self.cmd("Emulation.setDeviceMetricsOverride", width=390, height=760, deviceScaleFactor=1, mobile=True)
        return self

    async def __aexit__(self, *a):
        self.reader.cancel()
        await self.ws.close()
        await self.http.close()
        self.proc.terminate()
        self.proc.wait()

    async def _read(self):
        async for msg in self.ws:
            d = json.loads(msg.data)
            if "id" in d:
                self.pend.pop(d["id"]).set_result(d)
            elif d.get("method") == "Runtime.exceptionThrown":
                self.errors.append(d["params"]["exceptionDetails"])

    async def cmd(self, method, **params):
        i = next(self.ids)
        self.pend[i] = f = asyncio.get_running_loop().create_future()
        await self.ws.send_json({"id": i, "method": method, "params": params})
        return (await asyncio.wait_for(f, 30)).get("result", {})

    async def js(self, expr):
        r = await self.cmd("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        assert "exceptionDetails" not in r, r
        return r["result"].get("value")

    async def wait(self, expr, seconds=8):
        end = time.time() + seconds
        while True:
            v = await self.js(expr)
            if v or time.time() > end:
                return v
            await asyncio.sleep(.1)


SLOW = """window._f = window._f || window.fetch;
window.fetch = (u, o) => %s ? new Promise((r) => setTimeout(r, %d)).then(() => %s) : _f(u, o)"""


async def shell(tmp):
    hub = make_hub(tmp)
    await hub.start_plugin("notes")
    hub.store.set("onboarding.done", True)
    port = free_port()
    web = WebServer(hub, {"port": port, "host": "127.0.0.1"}, ROOT / "web")
    await web.start()
    base = f"http://127.0.0.1:{port}"
    try:
        async with Page(str(Path(tmp) / "chrome")) as p:
            async def open_(route):
                await p.cmd("Page.navigate", url=f"{base}/?static#/{route}")
                await p.wait("!!document.querySelector('main .page-root *')")
                await asyncio.sleep(.5)
                await p.js("window.fetch = window._f || window.fetch")

            # two ticks before the first save answers: both stay ticked
            await open_("home")
            await p.js("fetch('/api/p/notes/notes', {method: 'POST', body: JSON.stringify("
                       "{items: [{text: 'milk'}, {text: 'eggs'}]})}).then((r) => r.ok)")
            await open_("notes")
            await p.wait("!!document.querySelector('.n-card input')")
            await p.js(SLOW % ("o && o.method === 'PATCH'", 400, "_f(u, o)"))
            await p.js("document.querySelectorAll('.n-card input').forEach((c) => c.click())")
            await asyncio.sleep(1.5)
            items = await p.js("_f('/api/p/notes/notes').then((r) => r.json()).then((n) => n[0].items)")
            assert [i["done"] for i in items] == [True, True], items

            # a slow 1-year answer arriving after a newer 24 h one must not replace it
            for i in range(5):
                hub.store.add_history("test.t", "temperature", 20 + i, time.time() - 600 + i * 100)
            await open_("history/test.t:temperature")
            await p.wait("!!document.querySelector('.hist-canvas')")
            await p.js(SLOW % ("String(u).includes('hours=8760')", 600,
                               "new Response('[]', {headers: {'content-type': 'application/json'}})"))
            await p.js("(() => { const b = () => document.querySelectorAll('.hist-range button');"
                       " b()[3].click(); b()[0].click(); })()")
            await asyncio.sleep(1.2)
            assert not await p.js("!!document.querySelector('.hist-nodata')")

            # drawing the same page again (reconnect) keeps the place; tapping its tab goes to the top
            await open_("settings")
            await p.wait("document.documentElement.scrollHeight > 1700")
            await p.js("scrollTo(0, 800)")
            await p.js("import('/static/app.js').then((m) => m.reload())")
            assert await p.wait("scrollY === 800", 3), await p.js("scrollY")
            await p.js("document.querySelector('nav a.tab[data-id=settings]').click()")
            assert await p.wait("scrollY === 0", 3)
            assert not p.errors, p.errors

            # the hub doesn't answer at startup: an explanation and a retry, not a blank page
            await p.cmd("Network.setBlockedURLs", urls=["*/api/state*"])
            await p.cmd("Page.navigate", url=f"{base}/?static&again#/home")
            assert await p.wait("!!document.querySelector('main .err-card button')")
    finally:
        await web.stop()
        await hub.stop_plugin("notes")
        hub.store.close()


def test_web_shell():
    if not CHROME:
        print("skip test_web_shell (no Chrome)")
        return
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(shell(tmp))


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
