"""Files plugin: path confinement, listing, search, sizes, downloads with Range, a dead share.
Run: python tests/test_files.py"""

import asyncio
import contextlib
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402
from yarl import URL  # noqa: E402

from hub.core import Hub  # noqa: E402
from hub.plugins import files as fm  # noqa: E402
from hub.web import WebServer  # noqa: E402

ODD = "Città #1 %41 x? é ü.txt"
QUERY_CHARS = "Law & Order + a;b=c.txt"


def make_tree(base: Path):
    share, outside = base / "share", base / "outside"
    (share / "movies" / "Heat (1995)").mkdir(parents=True)
    (share / "@Recycle").mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("TOPSECRET")
    (share / "movies" / "Heat (1995)" / "Heat (1995).mkv").write_bytes(b"m" * 5000)
    (share / "movies" / "clip.mp4").write_bytes(bytes(range(256)) * 8)
    (share / "movies" / "evil.html").write_text("<script>alert(1)</script>")
    (share / "movies" / "evil.svg").write_text("<svg onload='alert(1)'/>")
    (share / "movies" / "photo.jpg").write_bytes(b"\xff\xd8\xff<html>")
    (share / "movies" / ".hidden").write_text("h")
    (share / "movies" / ODD).write_text("città", encoding="cp1252")
    (share / "movies" / QUERY_CHARS).write_text("ok")
    (share / "@Recycle" / "old.mkv").write_bytes(b"r" * 100_000)
    os.symlink(outside, share / "movies" / "escape_dir")
    os.symlink(outside / "secret.txt", share / "movies" / "escape.txt")
    os.symlink("../../outside/secret.txt", share / "movies" / "escape_rel.txt")
    os.symlink(share / "movies" / "clip.mp4", share / "movies" / "inner_link.mp4")
    for i in range(12):
        f = share / f"n{i}.bin"
        f.write_bytes(b"x" * (i + 1))
        os.utime(f, (1000 + i, 1000 + i))
    return share, outside


@contextlib.asynccontextmanager
async def app(share_paths, password=""):
    with tempfile.TemporaryDirectory() as d:
        cfg = {"language": "en", "homekit": {"enabled": False}, "web": {"password": password},
               "plugins": {"files": {"roots": [str(p) for p in share_paths]}}}
        hub = Hub(cfg, Path(d))
        hub.http = None
        p = await hub.start_plugin("files")
        assert p and not p.error, p and p.error
        ws = WebServer(hub, cfg["web"], Path(__file__).resolve().parent.parent / "web")
        server = TestServer(ws.build())
        await server.start_server()
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
            base = str(server.make_url("/api/p/files/"))

            async def get(what, **params):
                headers = params.pop("headers", None)
                async with s.get(base + what, params=params, headers=headers) as r:
                    body = await (r.json() if r.content_type == "application/json" else r.read())
                    return r.status, body, r.headers

            try:
                yield p, get, s, server
            finally:
                await hub.stop_plugin("files")
                await server.close()


def names(body):
    return [x["name"] for x in body["items"]]


async def test_confinement():
    with tempfile.TemporaryDirectory() as d:
        share, outside = make_tree(Path(d))
        async with app([share]) as (p, get, s, server):
            rid = next(iter(p.roots))
            bad = ["..", "../outside/secret.txt", "movies/../../outside/secret.txt", "/etc/passwd",
                   str(outside / "secret.txt"), "movies/escape.txt", "movies/escape_rel.txt",
                   "movies/escape_dir/secret.txt", "movies/escape_dir", "movies\x00.txt", "a/../..",
                   "movies/..\\..\\outside"]
            for what in ("raw", "list", "text", "thumb", "sizes", "recent", "search"):
                for path in bad:
                    st, body, _h = await get(what, root=rid, p=path, q="sec")
                    assert st in (400, 403, 404), (what, path, st, body)
                    assert "TOPSECRET" not in str(body), (what, path)
            # encoded by hand, once and twice
            for q in ("%2e%2e%2foutside%2fsecret.txt", "..%2F..%2Fetc%2Fpasswd",
                      "%252e%252e%252foutside", "%00"):
                url = URL(str(server.make_url("/api/p/files/raw")) + f"?root={rid}&p={q}", encoded=True)
                async with s.get(url) as r:
                    assert r.status in (400, 403, 404), (q, r.status)
                    assert b"TOPSECRET" not in await r.read()
            st, body, _h = await get("list", root="nope", p="")
            assert st == 404
            # links out of the share are not even listed; links inside work
            st, body, _h = await get("list", root=rid, p="movies")
            assert st == 200 and "inner_link.mp4" in names(body), body
            assert not [n for n in names(body) if n.startswith("escape")], names(body)
            st, body, _h = await get("search", root=rid, q="secret")
            assert body["items"] == []
            st, body, _h = await get("sizes", root=rid, p="movies")
            assert not [n for n in names(body) if n.startswith("escape")]
            # nothing writes
            for method in ("POST", "PUT", "DELETE", "PATCH"):
                async with s.request(method, server.make_url("/api/p/files/raw"),
                                     params={"root": rid, "p": "n1.bin"}) as r:
                    assert r.status == 405, (method, r.status)
            assert (share / "n1.bin").exists()


def test_roots_rules():
    home = os.path.realpath(Path.home())
    hub = "/opt/casa"
    for bad in ("/", home, os.path.dirname(home), "/etc", "/etc/ssh", "/proc", "/opt", hub, hub + "/data"):
        assert not fm.allowed_root(bad, [hub]), bad
    for good in ("/mnt/media", "/media/pi/usb", "/Volumes/Multimedia", "/opt/casa-nas", home + "/Videos"):
        assert fm.allowed_root(good, [hub]), good
    mounts = ("//nas/media /mnt/media cifs rw 0 0\nsystemd-1 /mnt/media autofs rw 0 0\n"
              "systemd-1 /mnt/download autofs rw 0 0\nsystemd-1 /proc/sys/fs/binfmt_misc autofs rw 0 0\n"
              "nas:/vol /mnt/with\\040space nfs4 rw 0 0\n/dev/sda1 / ext4 rw 0 0\n")
    fstab = ("# //x /mnt/commented cifs x\n//nas/download /mnt/download cifs x-systemd.automount 0 0\n"
             "//nas/off /mnt/off cifs noauto 0 0\n")
    assert fm.network_mounts(mounts, fstab) == ["/mnt/download", "/mnt/media", "/mnt/with space"]
    assert fm.network_mounts("", "") == []


async def test_forbidden_root():
    async with app([Path.home(), "/"]) as (p, get, _s, _srv):
        for rid in p.roots:
            st, body, _h = await get("list", root=rid)
            assert st == 403, (st, body)
        st, body, _h = await get("roots")
        assert all(not r["ok"] for r in body["roots"])


async def test_listing_and_search():
    with tempfile.TemporaryDirectory() as d:
        share, _o = make_tree(Path(d))
        async with app([share]) as (p, get, _s, _srv):
            rid = next(iter(p.roots))
            st, body, _h = await get("roots")
            assert st == 200 and body["roots"][0]["free"] > 0
            st, body, _h = await get("list", root=rid)
            assert st == 200 and names(body)[:2] == ["movies", "n0.bin"], names(body)
            assert names(body)[-3:] == ["n9.bin", "n10.bin", "n11.bin"]      # natural order
            assert "@Recycle" not in names(body)
            st, body, _h = await get("list", root=rid, all=1)
            assert "@Recycle" in names(body)
            st, body, _h = await get("list", root=rid, sort="date", desc=1, offset=0, limit=4)
            assert names(body) == ["movies", "n11.bin", "n10.bin", "n9.bin"] and body["total"] == 13
            st, body, _h = await get("list", root=rid, sort="size", offset=1, limit=2)
            assert names(body) == ["n0.bin", "n1.bin"]
            st, body, _h = await get("list", root=rid, p="movies")
            assert ".hidden" not in names(body) and ODD in names(body)
            # odd names survive the hub's plugin routing
            for what in ("raw", "text"):
                st, body, _h = await get(what, root=rid, p=f"movies/{ODD}")
                assert st == 200, (what, st, body)
            assert body["text"] == "città" and not body["truncated"]
            st, body, _h = await get("search", root=rid, q="heat 1995")
            assert names(body) == ["Heat (1995)", "Heat (1995).mkv"] and not body["partial"], body
            st, body, _h = await get("search", root=rid, q="città #1")
            assert names(body) == [ODD]
            # &, +, ; and = in a query must reach a plugin unchanged (hub/web.py plugin_route)
            st, body, _h = await get("raw", root=rid, p=f"movies/{QUERY_CHARS}")
            assert st == 200, (st, body)
            st, body, _h = await get("search", root=rid, q="law & order")
            assert names(body) == [QUERY_CHARS]
            st, body, _h = await get("search", root=rid, q="old")
            assert body["items"] == []                      # in the recycle bin
            st, body, _h = await get("search", root=rid, q="x")
            assert st == 400
            st, body, _h = await get("recent", root=rid, kind="video")
            assert set(names(body)) == {"clip.mp4", "Heat (1995).mkv"}, body
            st, body, _h = await get("sizes", root=rid)
            assert names(body)[:2] == ["@Recycle", "movies"] and body["items"][0]["size"] == 100_000
            assert not body["partial"] and body["total"] > 100_000


def test_recent_per_folder_and_budgets():
    with tempfile.TemporaryDirectory() as d:
        r = Path(d).resolve()
        (r / "album").mkdir()
        for i in range(20):
            (r / "album" / f"{i}.mp3").write_bytes(b"a")
        (r / "other.mp4").write_bytes(b"v")
        res = fm.do_recent(str(r), "", {"audio", "video"}, fm.Budget(5))
        assert len(res["items"]) == fm.RECENT_PER_FOLDER + 1
        assert max(x.get("more", 0) for x in res["items"]) == 20 - fm.RECENT_PER_FOLDER
        res = fm.do_search(str(r), "", "mp3", False, fm.Budget(5, entries=5))
        assert res["partial"] and len(res["items"]) <= 5
        cancel = threading.Event()
        cancel.set()
        assert fm.do_search(str(r), "", "mp3", False, fm.Budget(5, cancel))["items"] == []
        # sizes: out of time -> partial, then finished by asking again
        known = {}
        res = fm.do_sizes(str(r), "", known, fm.Budget(5, entries=3))
        assert res["partial"] and not known
        res = fm.do_sizes(str(r), "", known, fm.Budget(5))
        assert not res["partial"] and res["total"] == 21 and len(known) == 1


async def test_downloads():
    with tempfile.TemporaryDirectory() as d:
        share, _o = make_tree(Path(d))
        big = os.urandom(fm.CHUNK * 2 + 777)
        (share / "big.mp4").write_bytes(big)
        (share / "empty.txt").write_bytes(b"")
        async with app([share]) as (p, get, s, server):
            rid = next(iter(p.roots))
            st, body, h = await get("raw", root=rid, p="big.mp4")
            assert st == 200 and body == big and h["Content-Type"] == "video/mp4"
            assert h["Accept-Ranges"] == "bytes" and "Content-Disposition" not in h
            for rng, want in (("bytes=0-1", big[:2]), ("bytes=5-", big[5:]), ("bytes=-7", big[-7:]),
                              (f"bytes=100-{10**12}", big[100:])):
                st, body, h = await get("raw", root=rid, p="big.mp4", headers={"Range": rng})
                assert st == 206 and body == want, (rng, st, len(body))
                assert h["Content-Range"].endswith(f"/{len(big)}")
            st, body, h = await get("raw", root=rid, p="big.mp4", headers={"Range": f"bytes={len(big)}-"})
            assert st == 416 and h["Content-Range"] == f"bytes */{len(big)}"
            st, body, _h = await get("raw", root=rid, p="empty.txt")
            assert st == 200 and body == b""
            async with s.head(server.make_url("/api/p/files/raw"), params={"root": rid, "p": "big.mp4"}) as r:
                assert r.status == 200 and r.content_length == len(big)
            # active content is never served inline
            for name in ("evil.html", "evil.svg"):
                st, _b, h = await get("raw", root=rid, p=f"movies/{name}")
                assert h["Content-Type"] == "application/octet-stream", h["Content-Type"]
                assert h["Content-Disposition"].startswith("attachment")
                assert h["X-Content-Type-Options"] == "nosniff" and "sandbox" in h["Content-Security-Policy"]
            st, _b, h = await get("raw", root=rid, p="movies/photo.jpg")
            assert h["Content-Type"] == "image/jpeg" and h["X-Content-Type-Options"] == "nosniff"
            st, _b, h = await get("raw", root=rid, p="movies/photo.jpg", dl=1)
            assert h["Content-Disposition"].startswith("attachment")
            st, body, _h = await get("raw", root=rid, p="movies")
            assert st == 404
            os.mkfifo(share / "pipe.mp4")
            st, body, _h = await get("raw", root=rid, p="pipe.mp4")
            assert st == 404, (st, body)
            st, body, _h = await get("thumb", root=rid, p="movies/evil.svg")
            assert st == 404


async def test_thumbnails():
    with tempfile.TemporaryDirectory() as d:
        share = Path(d) / "share"
        share.mkdir()
        def chunk(tag, data):
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 640, 480, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + b"\x40\x80\xc0" * 640 for _y in range(480))))
               + chunk(b"IEND", b""))
        (share / "a.png").write_bytes(png)
        (share / "list.jpg").write_text("#EXTM3U\nfile:///etc/passwd\n" * 8)
        async with app([share]) as (p, get, _s, _srv):
            rid = next(iter(p.roots))
            p._ffmpeg = None
            st, body, h = await get("thumb", root=rid, p="a.png")
            assert st == 200 and body == png and h["Content-Type"] == "image/png"
            if shutil.which("ffmpeg"):
                p._ffmpeg = shutil.which("ffmpeg")
                fm.THUMB_AS_IS, as_is = 100, fm.THUMB_AS_IS
                st, body, h = await get("thumb", root=rid, p="a.png")
                assert st == 200 and body[:2] == b"\xff\xd8", (st, body[:20])
                st, again, _h = await get("thumb", root=rid, p="a.png")
                assert again == body                                   # from the cache
                st, body, _h = await get("thumb", root=rid, p="list.jpg")
                assert st == 404, st                                    # not read as a playlist
                fm.THUMB_AS_IS = as_is


async def test_auth():
    with tempfile.TemporaryDirectory() as d:
        share, _o = make_tree(Path(d))
        async with app([share], password="pw") as (p, get, s, server):
            rid = next(iter(p.roots))
            for what in ("roots", "list", "raw", "thumb", "text", "search", "recent", "sizes"):
                st, _b, _h = await get(what, root=rid, p="n1.bin", q="n1")
                assert st == 401, (what, st)
            # the public prefixes of other plugins cannot be used to reach these routes
            for path in ("/api/p/games/dl/../../files/roots", "/api/p/games/dl/%2e%2e/%2e%2e/files/roots",
                         "/api/p/games/dl/..%2F..%2Ffiles%2Froots", "/api/p/music/speaker/%2E%2E/%2E%2E/files/roots"):
                url = URL(str(server.make_url("/")).rstrip("/") + path, encoded=True)
                async with s.get(url) as r:
                    assert r.status in (401, 404) and b'"roots"' not in await r.read(), (path, r.status)
            async with s.post(server.make_url("/api/login"), json={"password": "pw"}) as r:
                assert r.status == 200
            st, _b, _h = await get("roots")
            assert st == 200


async def test_dead_share():
    """A stat that hangs: an answer in time, no pile-up, the loop and the default executor free."""
    with tempfile.TemporaryDirectory() as d:
        share, _o = make_tree(Path(d))
        other = Path(d) / "other"
        other.mkdir()
        release = threading.Event()
        calls = []
        real_scan = fm.scan

        def hang(root_real, rel, hidden_):
            if root_real.endswith("share"):
                calls.append(1)
                release.wait(20)
            return real_scan(root_real, rel, hidden_)

        fm.scan = hang
        try:
            async with app([share, other]) as (p, get, _s, _srv):
                a, b = list(p.roots)
                p.io_timeout = p.big_timeout = 0.3
                ticks = []

                async def tick():
                    while True:
                        ticks.append(1)
                        await asyncio.sleep(0.02)

                ticker = asyncio.ensure_future(tick())
                t0 = time.monotonic()
                st, body, _h = await get("list", root=a)
                assert st == 503 and body["offline"], (st, body)
                assert time.monotonic() - t0 < 2 and len(ticks) > 5
                for _i in range(20):
                    st, body, _h = await get("list", root=a, refresh=1)
                    assert st == 503
                assert len(calls) == 1                      # failed fast, no more threads taken
                st, _b, _h = await get("raw", root=a, p="n1.bin")
                assert st == 503
                st, _b, _h = await get("list", root=b)      # another share still works
                assert st == 200
                await asyncio.wait_for(asyncio.to_thread(lambda: 1), 1)
                st, body, _h = await get("roots")
                assert [r["ok"] for r in body["roots"]] == [False, True]
                assert p.attention()[0]["id"] == "files-offline"
                release.set()
                await asyncio.sleep(0.2)
                st, _b, _h = await get("list", root=a)      # back
                assert st == 200 and p.attention() == []
                ticker.cancel()
        finally:
            fm.scan = real_scan
            release.set()


async def test_client_gives_up():
    with tempfile.TemporaryDirectory() as d:
        share, _o = make_tree(Path(d))
        stopped = threading.Event()
        real = fm.do_search

        def slow(root_real, rel, q, hidden_, budget):
            budget.start()
            while not budget.stop():
                time.sleep(0.01)
            stopped.set()
            return {"items": [], "partial": True}

        fm.do_search = slow
        try:
            async with app([share]) as (p, _get, s, server):
                rid = next(iter(p.roots))
                url = server.make_url("/api/p/files/search")
                # the same phone typing again cancels its previous search
                first = asyncio.ensure_future(s.get(url, params={"root": rid, "q": "ab", "sid": "me"}))
                await asyncio.sleep(0.3)
                second = asyncio.ensure_future(s.get(url, params={"root": rid, "q": "abc", "sid": "me"}))
                (await asyncio.wait_for(first, 3)).release()
                assert stopped.is_set()
                await asyncio.sleep(0.3)
                stopped.clear()
                second.cancel()                             # the phone closes the connection
                assert await asyncio.to_thread(stopped.wait, 3)
        finally:
            fm.do_search = real


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            asyncio.run(fn()) if asyncio.iscoroutinefunction(fn) else fn()
            print("ok", name)
