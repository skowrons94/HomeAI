"""Exploring films and series: filters, people, similar titles, sagas.

Routes, all GET, under /api/p/media/explore:
  /options?type=                     what can be filtered (less without a TMDB key)
  /discover?type=&genres=28,12&year_from=&year_to=&rating_min=&runtime_min=&runtime_max=&votes_min=
            &votes_max=&lang=it&country=IT&person=ID&role=any|cast|crew&providers=8,337
            &sort=popular|rated|newest|oldest|voted&hide_library=1&page=
  /surprise?...                      one random title matching the same filters, not in the library
  /search?q=&page=                   titles and people
  /people?q=                         people only
  /person/{id}                       biography and filmography
  /similar/{type}/{id}?page=
  /collection/{id}
"""

from __future__ import annotations

import json
import re
from datetime import date

import aiohttp
from aiohttp import web

from ...i18n import _
from .metadata import CINEMA_YEARS, EXPLORE_SORTS

# name -> (type, lowest, highest)
NUMBERS = {"year_from": (int, *CINEMA_YEARS), "year_to": (int, *CINEMA_YEARS),
           "rating_min": (float, 0, 10), "runtime_min": (int, 1, 1000), "runtime_max": (int, 1, 1000),
           "votes_min": (int, 0, 100000), "votes_max": (int, 1, 1000000), "person": (int, 1, 10**9)}
GENRE_RE = re.compile(r"(\d{1,6}|v:[a-z]{1,20}|[A-Z][A-Za-z -]{1,30})")  # TMDB id, virtual, Cinemeta name


def _json(data, status=200):
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, default=str))


def _number(q, name, kind, lo, hi):
    raw = str(q.get(name, "")).strip()
    if not raw:
        return None
    try:
        v = kind(raw)
    except ValueError:
        v = None
    if v is None or not lo <= v <= hi:
        raise ValueError(f"bad {name}")
    return v


def _list(q, name, pattern, limit=8) -> list[str]:
    out = [x for x in str(q.get(name, "")).split(",") if x]
    if len(out) > limit or any(not re.fullmatch(pattern, x) for x in out):
        raise ValueError(f"bad {name}")
    return list(dict.fromkeys(out))


def parse_type(q) -> str:
    t = q.get("type", "movie")
    if t not in ("movie", "series"):
        raise ValueError("bad type")
    return t


def parse_page(q) -> int:
    return _number(q, "page", int, 1, 500) or 1


def parse_filters(q) -> dict:
    """Validated filters from a query string; anything out of range is an error (400)."""
    f = {name: v for name, spec in NUMBERS.items() if (v := _number(q, name, *spec)) is not None}
    if f.get("year_from") and f.get("year_to") and f["year_from"] > f["year_to"]:
        f["year_from"], f["year_to"] = f["year_to"], f["year_from"]
    f["genres"] = _list(q, "genres", GENRE_RE)
    f["providers"] = [int(x) for x in _list(q, "providers", r"\d{1,6}", 20)]
    for name, pattern in (("lang", r"[a-z]{2}"), ("country", r"[A-Z]{2}")):
        v = q.get(name, "")
        if v:
            if not re.fullmatch(pattern, v):
                raise ValueError(f"bad {name}")
            f[name] = v
    f["sort"] = q.get("sort") or "popular"
    if f["sort"] not in EXPLORE_SORTS:
        raise ValueError("bad sort")
    f["role"] = q.get("role") or "any"
    if f["role"] not in ("any", "cast", "crew"):
        raise ValueError("bad role")
    return f


def _query(q) -> str:
    s = " ".join(str(q.get("q", "")).split())
    if len(s) > 100:
        raise ValueError("query too long")
    return s


def routes(plugin) -> list:
    md = plugin.metadata

    def shown(items, q):
        """Flag what is in the library / on the list; optionally leave out what you already have."""
        plugin._flag(items)
        return [i for i in items if not i["in_library"]] if q.get("hide_library") == "1" else items

    def guard(handler):
        async def run(request):
            try:
                return await handler(request)
            except aiohttp.ClientResponseError as err:
                if err.status == 404:
                    return _json({"error": _("Not found")}, 404)
                raise
            except PermissionError as err:
                return _json({"error": str(err)}, 502)
        return run

    async def r_options(request):
        t = parse_type(request.query)
        full = md.provider == "tmdb"
        out = {"type": t, "provider": md.provider, "full": full, "year": date.today().year,
               "genres": [], "providers": [],
               "sorts": list(EXPLORE_SORTS) if full else ["popular", "rated"]}
        out["genres"] = await md.genres(t)
        if full:
            try:
                out["providers"] = await md.providers_it(t)
            except aiohttp.ClientError:
                pass  # the other filters still work
        return _json(out)

    async def r_discover(request):
        q = request.query
        t, f, page = parse_type(q), parse_filters(q), parse_page(q)
        res = await md.explore(t, f, page)
        res["items"] = shown(res["items"], q)
        return _json({"type": t, **res})

    async def r_surprise(request):
        q = request.query
        t, f = parse_type(q), parse_filters(q)
        items = plugin._flag(await md.surprise(t, f))
        pick = next((i for i in items if i.get("poster") and not i["in_library"]), None)
        if not pick:
            return _json({"error": _("Nothing found.")}, 404)
        return _json(pick)

    async def r_search(request):
        q = _query(request.query)
        page = parse_page(request.query)
        if not q:
            return _json({"items": [], "people": [], "page": 1, "has_more": False})
        res = await md.search_all(q, page)
        res["items"] = shown(res["items"], request.query)
        return _json(res)

    async def r_people(request):
        q = _query(request.query)
        return _json({"people": await md.search_people(q) if q else []})

    def _id(request) -> int:
        raw = request.match_info["id"]
        if not re.fullmatch(r"\d{1,10}", raw):
            raise ValueError("bad id")
        return int(raw)

    async def r_person(request):
        p = await md.person(_id(request))
        for items in p["groups"].values():
            plugin._flag(items)
        return _json(p)

    async def r_similar(request):
        t = parse_type({"type": request.match_info["type"]})
        id_ = request.match_info["id"]
        if not re.fullmatch(r"tmdb:\d{1,10}|tt\d{5,10}", id_):
            raise ValueError("bad id")
        res = await md.similar(t, id_, parse_page(request.query))
        res["items"] = shown(res["items"], request.query)
        return _json(res)

    async def r_collection(request):
        res = await md.collection(_id(request))
        plugin._flag(res["items"])
        return _json(res)

    return [web.get(f"/explore{path}", guard(fn)) for path, fn in (
        ("/options", r_options), ("/discover", r_discover), ("/surprise", r_surprise),
        ("/search", r_search), ("/people", r_people), ("/person/{id}", r_person),
        ("/similar/{type}/{id}", r_similar), ("/collection/{id}", r_collection))]
