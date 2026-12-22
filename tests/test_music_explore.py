"""Exploring music: endless feeds, the one search over library and catalogues, byYear/random, MusicBrainz tiers.
No network: Deezer, Apple and MusicBrainz are canned, Navidrome is a local fake, everything lives in temp dirs."""
import asyncio
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from hub.plugins.music import discover as D, explore as E, musicbrainz as MB  # noqa: E402
from tests.test_music import new_plugin  # noqa: E402

ALBUMS = [{"id": f"al{i}", "name": f"Record {i}", "artist": "Radiohead" if i < 3 else f"Band {i % 7}",
           "year": 1960 + i % 60} for i in range(100)]
ARTISTS = ["Radiohead"] + [f"Band {i}" for i in range(7)]


class FakeNav:
    def __init__(self):
        self.calls = []
        app = web.Application()
        app.router.add_get("/rest/{ep}", self.h)
        self.server = TestServer(app)

    async def h(self, request):
        q, ep = request.query, request.match_info["ep"]
        self.calls.append((ep, dict(q)))
        ok = {"status": "ok"}
        if ep == "getAlbumList2":
            got = ALBUMS
            if q["type"] == "byYear":
                got = [a for a in ALBUMS if int(q["fromYear"]) <= a["year"] <= int(q["toYear"])]
            off, size = int(q.get("offset", 0)), int(q["size"])
            ok["albumList2"] = {"album": got[off:off + size]}
        elif ep == "getArtists":
            ok["artists"] = {"index": [{"artist": [{"id": f"ar{i}", "name": n, "albumCount": 1}
                                                   for i, n in enumerate(ARTISTS)]}]}
        elif ep == "search3":
            off = int(q.get("songOffset", 0))
            ok["searchResult3"] = {"song": [{"id": f"s{i}", "title": f"Song {i}", "artist": "Radiohead"}
                                            for i in range(off, min(off + int(q["songCount"]), 45))]}
        return web.json_response({"subsonic-response": ok})


def aid(name):
    return str(100 + ARTISTS.index(name)) if name in ARTISTS else "999"


def album(i, title, artist, **kw):
    return {"id": i, "title": title, "artist": {"id": 1, "name": artist}, "record_type": kw.get("rt", "album"),
            "release_date": kw.get("date", "2001-01-01"), "fans": kw.get("fans", 1)}


class Canned(D.Discover):
    """Deezer and Apple with made-up, pageable answers; URL fragments in ``fail`` raise."""

    def __init__(self, owned=None):
        super().__init__(lambda: None, owned)
        self.calls, self.fail = [], []

    async def _json(self, url, params=None, retry=False):
        p = params or {}
        self.calls.append((url, p))
        if any(f in url for f in self.fail):
            raise D.DiscoverError("down")
        if "rss/topalbums" in url:
            g = re.search(r"genre=(\d+)", url).group(1)
            return {"feed": {"entry": [{"im:name": {"label": f"G{g}"}, "im:artist": {"label": "X"},
                                        "im:releaseDate": {"label": "2001-01-01T00:00:00"},
                                        "im:image": [{"label": "https://is1-ssl.mzstatic.com/a/170x170bb.png"}]}]}}
        if "marketingtools" in url:
            return {"feed": {"results": [{"id": str(i), "name": f"Top {i}", "artistName": "Y",
                                          "releaseDate": "2001-01-01"} for i in range(30)]}}
        if url.endswith("/genre"):
            return {"data": [{"id": 0, "name": "All"}, {"id": 132, "name": "Pop"}, {"id": 152, "name": "Rock"}]}
        m = re.search(r"/chart/(\d+)/(\w+)", url)
        if m:
            g = int(m.group(1))
            if m.group(2) == "artists":
                return {"data": [{"id": 500 + i, "name": f"Star {i}"} for i in range(6)]}
            # the genre charts overlap the general one, as the real ones do
            data = [album(g + i, f"Chart {g + i}", "Z") for i in range(1, 4)] + [album(7, "Record 0", "Radiohead")]
            for i, row in enumerate(data):                                      # every album by its own artist
                row["artist"] = {"id": g * 10 + i, "name": f"Genre{g} artist {i}"}
            data[-1]["artist"] = {"id": 100, "name": "Radiohead"}
            return {"data": data}
        if "/search/artist" in url:
            name = p["q"]
            if name in ARTISTS:
                return {"data": [{"id": int(aid(name)), "name": name}]}
            if name.startswith("Rel "):
                return {"data": [{"id": int(name[4:]) * 10, "name": name}]}
            return {"data": [{"id": 900 + p.get("index", 0) + i, "name": f"{name} {p.get('index', 0) + i}"} for i in range(3)],
                    "next": "more" if not p.get("index") else None}
        if "/search/album" in url or "/search/track" in url:
            i = p.get("index", 0)
            row = album(2000 + i, "Record 1", "Radiohead")
            if "track" in url:
                row = {"id": 3000 + i, "title": f"T{i}", "artist": {"name": "Radiohead"}, "album": {"id": 1, "title": "Record 1"}}
            return {"data": [row], "next": "more" if i < 48 else None}
        m = re.search(r"/artist/(\d+)/related", url)
        if m:
            a = int(m.group(1))
            return {"data": [{"id": a * 10, "name": f"Rel {a}"}, {"id": 1, "name": "Radiohead"}]}
        m = re.search(r"/artist/(\d+)/albums", url)
        if m:
            a, i = int(m.group(1)), p.get("index", 0)
            data = [album(a * 1000 + i + k, f"A{a}-{i + k}", "", date="2999-01-01" if k == 0 else "1990-01-01",
                          fans=k) for k in range(100 if a == 100 else 3)]
            if a == 100 and i == 0:
                data += [album(1, "Record 0", "")]
            return {"data": data, "next": "more" if a == 100 and i < 100 else None}
        return {"data": []}


class FakeMB:
    def __init__(self):
        self.calls = []

    async def browse_albums(self, tag, first, last, releases, offset=0):
        self.calls.append((tag, first, last, releases, offset))
        n = 150 if releases[0] == 25 else 2
        return {"count": n, "items": [{"mbid": f"{releases[0]}-{i}", "title": f"M{releases[0]}-{i}", "artist": "Q",
                                       "year": 1975} for i in range(offset, min(offset + 100, n))]}

    async def search_artists(self, q):
        return [{"mbid": "m1", "name": "From MB"}]

    async def search_albums(self, q):
        return []


def run(test):
    with tempfile.TemporaryDirectory() as d:
        async def go():
            nav = FakeNav()
            await nav.server.start_server()
            hub, p = new_plugin(d, str(nav.server.make_url("")).rstrip("/"))
            await p.start()
            p.disc = Canned(p.owned)
            p.mb = FakeMB()
            @web.middleware
            async def errors(request, handler):                  # as hub/web.py answers them
                try:
                    return await handler(request)
                except KeyError as err:
                    return web.json_response({"error": str(err)}, status=404)
                except ValueError as err:
                    return web.json_response({"error": str(err)}, status=400)
            app = web.Application(middlewares=[errors])
            app.add_routes(E.routes(p))
            client = TestClient(TestServer(app))
            await client.start_server()

            async def get(path, status=200):
                r = await client.get(path)
                assert r.status == status, (path, r.status, await r.text())
                return await r.json() if status == 200 else None
            try:
                await test(p, nav, get)
            finally:
                await client.close()
                await p.stop()
                await nav.server.close()
        asyncio.run(go())


async def walk(get, path, limit=60):
    """All pages of a feed, like the page does: follow the cursor, keep new keys."""
    seen, pages, cursor = {}, 0, None
    while pages < limit:
        sep = "&" if "?" in path else "?"
        d = await get(path + (f"{sep}cursor={cursor}" if cursor is not None else ""))
        pages += 1
        for x in d["items"]:
            seen.setdefault(x["key"], x)
        cursor = d["next"]
        if cursor is None:
            return seen, pages
    raise AssertionError(f"{path} never ends")


def test_chart_continues_through_genres_and_artists():
    async def t(p, nav, get):
        seen, pages = await walk(get, "/explore/feed/albums")
        assert pages == 3 and len(seen) == 10, (pages, sorted(seen))           # chart 0, 132, 152; repeats dropped
        assert seen["radiohead|record 0"]["owned"] == "al0"
        seen, pages = await walk(get, "/explore/feed/albums?genre=132")
        assert pages >= 2 and len(seen) > 15, (pages, len(seen))                # the chart, then its artists' albums
        seen, _n = await walk(get, "/explore/feed/artists?genre=132")
        assert "genre132 artist 0" in seen and "star 0" not in seen               # not the overall artist chart
        assert E.spread([{"artist": "A", "n": 1}, {"artist": "A", "n": 2}, {"artist": "B", "n": 3}])[1]["n"] == 3
        p.disc.fail = ["/chart/132"]
        p.disc._cache.clear()
        d = await get("/explore/feed/albums?cursor=1", 400)                    # the only source of that page
        assert d is None
        await get("/explore/feed/albums?cursor=../x", 400)
    run(t)


def test_new_releases_and_top_it():
    async def t(p, nav, get):
        seen, pages = await walk(get, "/explore/feed/top_it")
        assert len(seen) == 30 and pages == 2
        p.disc.fail = ["genre=18/"]                                            # one genre chart down
        d = await get("/explore/feed/new?cursor=2")
        assert d["errors"] and d["items"] == [] and d["next"] == 3
        await walk(get, "/explore/feed/new")
    run(t)


def test_from_your_library():
    async def t(p, nav, get):
        ex = E.Explorer(p)
        assert [s["name"] for s in await ex.seeds()][:1] != []
        p.listens.add({"id": "s1", "title": "t", "artist": "Band 3", "duration": 100}, 90, "phone")
        assert (await ex.seeds())[0] == {"name": "Band 3", "why": "listen"}
        sim, _n = await walk(get, "/explore/feed/similar")
        assert "radiohead" not in sim and "rel 100" in sim and sim["rel 100"]["because"] == "Radiohead"
        assert "rel 1000" in sim, sorted(sim)                                    # the second round
        you = await get("/explore/feed/foryou")
        assert you["items"][0]["seed"] == "Band 3" and you["items"][0]["why"] == "listen" and you["items"][0]["albums"]
        mine = await get("/explore/feed/mine")
        assert mine["items"] and all(a["released"] == "2999-01-01" for a in mine["items"])
        missing, _n = await walk(get, "/explore/feed/missing")
        rh = missing["radiohead"]["albums"]
        assert len(rh) == 200 and all(a["title"] != "Record 0" for a in rh)     # both Deezer pages, owned left out
    run(t)


def test_years_goes_tier_by_tier():
    async def t(p, nav, get):
        seen, pages = await walk(get, "/explore/feed/years?tag=rock&from=1970&to=1979")
        assert pages == 5 and len(seen) == 156, (pages, len(seen))
        assert [c[3][0] for c in p.mb.calls] == [25, 25, 12, 6, 3] and p.mb.calls[1][4] == 100
        await get("/explore/feed/years?tag=nonsense", 400)
        await get("/explore/feed/years?from=1980&to=1970", 400)
        await get("/explore/feed/years?cursor=9:0", 400)
        f = await get("/explore/facets")
        assert any("shoegaze" in g["tags"] for g in f["genres"])
    run(t)


def test_one_search_and_library_paging():
    async def t(p, nav, get):
        d = await get("/explore/search?q=record")
        assert d["library"]["songs"] and d["library"]["next"] == 1
        assert d["albums"]["items"][0]["owned"] == "al1" and d["albums"]["next"] == 1
        assert d["songs"]["items"][0]["owned"] == "al1"
        d = await get("/explore/search?q=record&kind=songs&page=1")
        assert "albums" not in d and len(d["library"]["songs"]) == 15 and d["library"]["next"] is None
        assert d["songs"]["items"][0]["title"] == "T24"
        assert (await get("/explore/search?q=Radiohead&kind=artists"))["artists"]["items"][0]["owned"] is True
        p.disc.fail = ["/search/"]
        p.disc._cache.clear()
        d = await get("/explore/search?q=zzz")
        assert d["artists"]["musicbrainz"] and d["artists"]["items"][0]["name"] == "From MB"
        assert "songs" in d["errors"] and d["library"]["songs"]                 # the library still answers
    run(t)


def test_library_years_and_random():
    async def t(p, nav, get):
        d = await get("/explore/library?from=1960&to=1969&offset=0")
        assert d["albums"] and all(1960 <= a["year"] <= 1969 for a in d["albums"])
        assert (await get("/explore/random"))["id"] == "al0"
    run(t)


def test_musicbrainz_browse_retries_and_caches():
    class Resp:
        def __init__(self, status, data):
            self.status, self.data = status, data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            return self.data

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, params=None, headers=None, timeout=None):
            self.calls.append((params["query"], headers["User-Agent"]))
            if len(self.calls) == 1:
                return Resp(503, None)
            return Resp(200, {"count": 2, "release-groups": [
                {"id": "a", "title": "few", "count": 3}, {"id": "b", "title": "many", "count": 30}]})

    async def go():
        store = {}

        class Store:
            get = staticmethod(store.get)
            set = staticmethod(store.__setitem__)
        slept = []

        async def sleep(d):
            slept.append(d)
        s = Session()
        m = MB.MusicBrainz(Store(), s, Path("/nonexistent"), MB.Limiter(0, sleep=sleep))
        got = await m.browse_albums('pro"g rock', 1970, 1979, (25, None))
        assert [x["title"] for x in got["items"]] == ["many", "few"] and slept == [2]
        q, ua = s.calls[-1]
        assert 'tag:"prog rock"' in q and "releases:[25 TO *]" in q and "[1970-01-01 TO 1979-12-31]" in q
        assert ua.startswith("Casa/1.0")
        await m.browse_albums('pro"g rock', 1970, 1979, (25, None))
        assert len(s.calls) == 2                                                 # cached
    asyncio.run(go())


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
