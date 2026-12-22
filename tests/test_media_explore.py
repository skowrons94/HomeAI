"""Explore: filter validation, TMDB query parameters, search with people, filmographies, the routes and
the keyless (Cinemeta) fallback. Fake data, no network. Run: python tests/test_media_explore.py"""

import asyncio
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from hub.plugins.media import explore  # noqa: E402
from hub.plugins.media.metadata import MEM_MAX, Metadata  # noqa: E402

FILM = {"id": 1, "title": "Film", "release_date": "1960-02-03", "vote_average": 8, "vote_count": 900,
        "poster_path": "/p.jpg"}


def meta(key="k", reply=None):
    md = Metadata.__new__(Metadata)
    md.key, md.language, md.region, md.mem = key, "it-IT", "IT", {}
    md.calls = []

    async def tmdb(path, ttl=0, persist=False, **params):
        md.calls.append((path, params))
        return reply(path) if reply else {"results": [dict(FILM)], "total_pages": 3, "total_results": 50}
    md._tmdb = tmdb
    return md


def bad(q):
    try:
        explore.parse_filters(q)
    except ValueError:
        return True
    return False


def test_filters():
    f = explore.parse_filters({"genres": "35,18,35", "year_from": "1999", "year_to": "1950", "rating_min": "7.5",
                               "lang": "it", "country": "IT", "providers": "8,337", "sort": "oldest"})
    assert f["genres"] == ["35", "18"] and (f["year_from"], f["year_to"]) == (1950, 1999)
    assert f["rating_min"] == 7.5 and f["providers"] == [8, 337] and f["role"] == "any"
    for q in ({"year_from": "1800"}, {"rating_min": "nan"}, {"rating_min": "11"}, {"sort": "x"}, {"lang": "ita"},
              {"country": "it"}, {"genres": "1;drop"}, {"genres": ",".join("1" * 1 for _ in range(9))},
              {"person": "x"}, {"role": "boss"}, {"runtime_max": "-1"}, {"providers": "a"}):
        assert bad(q), q


def test_query_params():
    md = meta()
    f = explore.parse_filters({"genres": "35,18", "year_from": "1920", "year_to": "1929", "sort": "rated",
                               "person": "7", "role": "cast", "runtime_max": "99", "country": "IT"})
    r = asyncio.run(md.explore("movie", f, 2))
    path, p = md.calls[-1]
    assert path == "/discover/movie" and r["has_more"] and r["total"] == 50 and r["page"] == 2
    assert p["with_genres"] == "35,18" and p["with_cast"] == 7 and p["with_runtime.lte"] == 99
    assert p["primary_release_date.gte"] == "1920-01-01" and p["primary_release_date.lte"] == "1929-12-31"
    assert p["sort_by"] == "vote_average.desc" and p["with_origin_country"] == "IT"
    assert "vote_count.gte" not in p  # a person's films: no floor
    asyncio.run(md.explore("series", explore.parse_filters({"sort": "newest"})))
    path, p = md.calls[-1]
    assert path == "/discover/tv" and p["sort_by"] == "first_air_date.desc"
    assert p["first_air_date.lte"] == date.today().isoformat() and p["vote_count.gte"] == 10
    try:
        asyncio.run(md.explore("series", explore.parse_filters({"person": "7"})))
        raise AssertionError("series can't be filtered by person")
    except ValueError:
        pass


def test_search_and_person():
    person = {"name": "Regista", "biography": "", "known_for_department": "Directing",
              "translations": {"translations": [{"iso_639_1": "en", "data": {"biography": "Bio"}}]},
              "combined_credits": {
                  "cast": [{**FILM, "media_type": "movie", "character": "Se stesso"},
                           {"id": 2, "media_type": "tv", "name": "Talk", "genre_ids": [10767], "character": "Ospite"},
                           {**FILM, "id": 3, "media_type": "movie", "character": "Marco"}],
                  "crew": [{**FILM, "media_type": "movie", "job": "Director", "department": "Directing"},
                           {**FILM, "media_type": "movie", "job": "Screenplay", "department": "Writing"},
                           {**FILM, "media_type": "movie", "job": "Story", "department": "Writing"},
                           {**FILM, "id": 4, "media_type": "movie", "job": "Producer", "department": "Production"}]}}

    def reply(path):
        if path.startswith("/person/"):
            return person
        return {"results": [{**FILM, "media_type": "movie"},
                            {"media_type": "person", "id": 9, "name": "Regista", "known_for_department": "Directing",
                             "known_for": [{"title": "Film"}]}], "total_pages": 1}
    md = meta(reply=reply)
    r = asyncio.run(md.search_all("reg"))
    assert [p["id"] for p in r["people"]] == [9] and r["items"][0]["id"] == "tmdb:1" and not r["has_more"]
    assert r["people"][0]["known_for"] == ["Film"]
    p = asyncio.run(md.person(9))
    g = p["groups"]
    assert p["bio"] == "Bio"
    assert [x["id"] for x in g["directed"]] == ["tmdb:1"]
    assert [x["id"] for x in g["acted"]] == ["tmdb:3"] and g["acted"][0]["note"] == "Marco"
    assert {x["id"] for x in g["self"]} == {"tmdb:1", "tmdb:2"}
    assert len(g["written"]) == 1


def test_cinemeta():
    md = meta("")
    urls = []

    async def get(url, params=None, ttl=0, persist=False):
        urls.append(url)
        return {"metas": [{"imdb_id": "tt1", "name": "A"}] * 50}
    md._get = get
    r = asyncio.run(md.explore("movie", explore.parse_filters({"genres": "Comedy", "sort": "rated"}), 2))
    assert urls[-1].endswith("/catalog/movie/imdbRating/genre=Comedy&skip=50.json") and r["has_more"]
    asyncio.run(md.explore("series", explore.parse_filters({})))
    assert urls[-1].endswith("/catalog/series/top/skip=0.json"), urls
    assert asyncio.run(md.similar("movie", "tt1"))["items"] == []
    assert asyncio.run(md.search_people("x")) == []
    try:
        asyncio.run(md.person(1))
        raise AssertionError("no people without TMDB")
    except KeyError:
        pass


def test_cache_is_bounded():
    md = Metadata.__new__(Metadata)
    md.key, md.mem = "", {}

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        async def json(self, content_type=None):
            return {}
    md.plugin = SimpleNamespace(indexers=SimpleNamespace(_get=lambda *a, **k: Response()))

    async def run():
        for i in range(MEM_MAX * 2):
            await md._get(f"http://x/{i}")
    asyncio.run(run())
    assert len(md.mem) <= MEM_MAX


def test_routes():
    """Validation errors are 400s, results are flagged and can hide what the library has."""
    md = meta(reply=lambda path: {"results": [dict(FILM), {**FILM, "id": 2, "title": "Mine"}], "total_pages": 1})

    def flag(items):
        for i in items:
            i["in_library"] = i["title"] == "Mine"
        return items
    plugin = SimpleNamespace(metadata=md, _flag=flag)

    @web.middleware
    async def errors(request, handler):  # as the hub does
        try:
            return await handler(request)
        except KeyError:
            return web.json_response({}, status=404)
        except ValueError:
            return web.json_response({}, status=400)

    async def run():
        app = web.Application(middlewares=[errors])
        app.add_routes(explore.routes(plugin))
        async with TestClient(TestServer(app)) as c:
            async def get(url):
                r = await c.get(url)
                return r.status, await r.json()
            s, d = await get("/explore/discover?type=movie")
            assert s == 200 and [i["in_library"] for i in d["items"]] == [False, True]
            s, d = await get("/explore/discover?type=movie&hide_library=1")
            assert [i["id"] for i in d["items"]] == ["tmdb:1"]
            s, d = await get("/explore/surprise?type=movie")
            assert s == 200 and d["id"] == "tmdb:1"
            for url in ("/explore/discover?type=game", "/explore/discover?page=0", "/explore/person/abc",
                        "/explore/similar/movie/tmdb:x", "/explore/search?q=" + "a" * 101):
                assert (await get(url))[0] == 400, url
            assert (await get("/explore/search?q="))[1]["items"] == []
    asyncio.run(run())


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("media explore OK")
