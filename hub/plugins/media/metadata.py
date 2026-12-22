"""Movie / series metadata: TMDB (Italian, needs a free key) or Cinemeta (no key).

Both are normalized to one shape:
    {id, type: movie|series, title, original_title, year, overview, poster,
     backdrop, rating, genres, imdb_id, release_date, original_language}
Details add titles (all names to search trackers with), trailer, runtime,
seasons [{season, name, episodes, air_date, poster}], cast, status.
Episodes: [{season, episode, title, overview, air_date, still}].

Ids: "tmdb:<n>" for TMDB, "tt<n>" (IMDb) for Cinemeta.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from datetime import date
from urllib.parse import quote
from ...i18n import _

log = logging.getLogger("hub.media.metadata")

TMDB = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p/"
CINEMETA = "https://v3-cinemeta.strem.io"
CINEMETA_PAGE = 50  # items per genre catalog page (skip= steps)


# TMDB's TV genre list has no Horror or Thriller (and no Anime for either kind): browse them through
# keywords / language. Keyword ids are looked up by exact name at run time, never hard-coded.
VIRTUAL = {
    "v:horror": {"name": "Horror", "types": ("series",),
                 "keywords": ["horror", "slasher", "supernatural horror", "zombie"]},
    "v:thriller": {"name": "Thriller", "types": ("series",),
                   "keywords": ["thriller", "psychological thriller", "suspense"]},
    "v:anime": {"name": "Anime", "types": ("movie", "series"), "genres": ["16"], "language": "ja"},
}
# sort -> (TMDB sort_by, minimum votes per kind: stops one-vote wonders topping the lists)
SORTS = {"popular": ("popularity.desc", {"movie": 20, "tv": 10}),
         "rated": ("vote_average.desc", {"movie": 500, "tv": 200}),
         "recent": ("{date}.desc", {"movie": 10, "tv": 5})}


# Explore: sort -> TMDB sort_by
EXPLORE_SORTS = {"popular": "popularity.desc", "rated": "vote_average.desc", "newest": "{date}.desc",
                 "oldest": "{date}.asc", "voted": "vote_count.desc"}
MEM_MAX = 300          # in-memory API answers kept
CINEMA_YEARS = (1874, 2100)
# TV genres that are appearances rather than roles: news, reality, talk
APPEARANCE_GENRES = {10763, 10764, 10767}
SELF_RE = re.compile(r"^(self|himself|herself|se stess[oa]|s[eé] stess[oa])\b", re.I)


def year_range(year: str) -> tuple[str, str]:
    """'2019' -> ('2019-01-01', '2019-12-31'); '2010s' -> ('2010-01-01', '2019-12-31'); '' -> ('', '')."""
    y = str(year or "").strip().lower()
    if len(y) == 4 and y.isdigit():
        return f"{y}-01-01", f"{y}-12-31"
    if len(y) == 5 and y[:4].isdigit() and y.endswith("s") and y[3] == "0":
        return f"{y[:4]}-01-01", f"{int(y[:4]) + 9}-12-31"
    return "", ""


def parse_tmdb_genres(data: dict) -> list[dict]:
    return sorted(({"id": str(g["id"]), "name": g["name"]} for g in data.get("genres", [])
                   if g.get("id") is not None and g.get("name")), key=lambda g: g["name"])


def parse_cinemeta_genres(manifest: dict, type_: str) -> list[dict]:
    """Genre options of the 'top' catalog for a type in the Cinemeta manifest."""
    for c in manifest.get("catalogs", []):
        if c.get("type") != type_ or c.get("id") != "top":
            continue
        for e in c.get("extra", []):
            if e.get("name") == "genre":
                return [{"id": o, "name": o} for o in e.get("options", []) if o]
    return []


class Metadata:
    def __init__(self, plugin, cfg: dict):
        self.plugin = plugin
        self.key = (cfg.get("tmdb_api_key") or "").strip()
        self.language = cfg.get("language", "it-IT")
        self.region = self.language.split("-")[-1] if "-" in self.language else "IT"
        self.mem: dict[str, tuple[float, object]] = {}
        plugin.hub.store.execute(
            "CREATE TABLE IF NOT EXISTS media_cache (key TEXT PRIMARY KEY, ts REAL, data TEXT)")

    @property
    def provider(self) -> str:
        return "tmdb" if self.key else "cinemeta"

    # -- http + cache -------------------------------------------------------------

    async def _get(self, url: str, params: dict | None = None, ttl: float = 6 * 3600,
                   persist: bool = False):
        params = dict(params or {})
        headers = {}
        if url.startswith(TMDB):
            if self.key.startswith("eyJ"):  # v4 read access token
                headers["Authorization"] = f"Bearer {self.key}"
            else:
                params["api_key"] = self.key
        ck = url + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()) if k != "api_key")
        now = time.time()
        hit = self.mem.get(ck)
        if hit and hit[0] > now:
            return hit[1]
        if persist:
            row = self.plugin.hub.store.query("SELECT ts, data FROM media_cache WHERE key=?", (ck,))
            if row and row[0]["ts"] + ttl > now:
                data = json.loads(row[0]["data"])
                self.mem[ck] = (now + ttl, data)
                return data
        ix = self.plugin.indexers
        async with ix._get(url, params=params, headers=headers) as r:
            if r.status == 401:
                raise PermissionError(_("TMDB rejected the API key"))
            r.raise_for_status()
            data = await r.json(content_type=None)
        if len(self.mem) >= MEM_MAX:  # drop the expired ones, then the oldest
            self.mem = {k: v for k, v in self.mem.items() if v[0] > now}
            for k in list(self.mem)[:max(0, len(self.mem) - MEM_MAX * 3 // 4)]:
                del self.mem[k]
        self.mem[ck] = (now + ttl, data)
        if persist:
            self.plugin.hub.store.execute(
                "INSERT OR REPLACE INTO media_cache(key, ts, data) VALUES(?,?,?)",
                (ck, now, json.dumps(data)))
        return data

    async def _tmdb(self, path: str, ttl: float = 6 * 3600, persist=False, **params):
        params.setdefault("language", self.language)
        return await self._get(TMDB + path, params, ttl, persist)

    # -- normalizers ----------------------------------------------------------------

    def _norm_tmdb(self, it: dict, type_: str | None = None) -> dict | None:
        t = type_ or {"movie": "movie", "tv": "series"}.get(it.get("media_type"))
        if t not in ("movie", "series"):
            return None
        d = it.get("release_date") if t == "movie" else it.get("first_air_date")
        return {
            "id": f"tmdb:{it['id']}", "type": t,
            "title": it.get("title") or it.get("name") or "",
            "original_title": it.get("original_title") or it.get("original_name") or "",
            "year": int(d[:4]) if d else None, "release_date": d or None,
            "overview": it.get("overview") or "",
            "poster": IMG + "w342" + it["poster_path"] if it.get("poster_path") else None,
            "backdrop": IMG + "w1280" + it["backdrop_path"] if it.get("backdrop_path") else None,
            "rating": round(it.get("vote_average") or 0, 1) or None,
            "votes": it.get("vote_count"),
            "genres": it.get("genre_ids") or [g["name"] for g in it.get("genres", [])],
            "original_language": it.get("original_language") or "en",
            "imdb_id": (it.get("external_ids") or {}).get("imdb_id") or it.get("imdb_id"),
        }

    @staticmethod
    def _norm_cinemeta(m: dict, type_: str) -> dict:
        rel = m.get("releaseInfo") or m.get("year") or ""
        y = str(rel)[:4]
        return {
            "id": m.get("imdb_id") or m.get("id"), "type": type_,
            "title": m.get("name") or "", "original_title": m.get("name") or "",
            "year": int(y) if y.isdigit() else None,
            "release_date": (m.get("released") or "")[:10] or None,
            "overview": m.get("description") or "",
            "poster": m.get("poster"), "backdrop": m.get("background"),
            "rating": float(m["imdbRating"]) if m.get("imdbRating") else None,
            "genres": m.get("genres") or m.get("genre") or [],
            "original_language": "en" if (m.get("country") or "").startswith(("USA", "UK", "United")) else
                                 ("it" if (m.get("country") or "").startswith("Italy") else "en"),
            "imdb_id": m.get("imdb_id") or (m.get("id") if str(m.get("id", "")).startswith("tt") else None),
        }

    # -- discovery ------------------------------------------------------------------

    def _tmdb_specs(self) -> list[tuple]:
        return [
            ("trending", _("Trending this week"), "/trending/all/week", None, {}),
            ("now_playing", _("In cinemas"), "/movie/now_playing", "movie", {"region": self.region}),
            ("upcoming", _("Coming soon"), "/movie/upcoming", "movie", {"region": self.region}),
            ("tv_popular", _("Popular series"), "/tv/popular", "series", {}),
            ("on_the_air", _("New episodes"), "/tv/on_the_air", "series", {}),
            ("movie_popular", _("Popular movies"), "/movie/popular", "movie", {}),
            ("top_movies", _("Top rated movies"), "/movie/top_rated", "movie", {}),
            ("top_tv", _("Top rated series"), "/tv/top_rated", "series", {}),
        ]

    def _cinemeta_specs(self) -> list[tuple]:
        y = date.today().year
        return [
            ("movie_popular", _("Popular movies"), "movie", "/catalog/movie/top"),
            ("tv_popular", _("Popular series"), "series", "/catalog/series/top"),
            ("new_movies", _("Movies of {year}", year=y), "movie", f"/catalog/movie/year/genre={y}"),
            ("new_series", _("Series of {year}", year=y), "series", f"/catalog/series/year/genre={y}"),
            ("top_movies", _("Top rated movies"), "movie", "/catalog/movie/imdbRating"),
            ("top_tv", _("Top rated series"), "series", "/catalog/series/imdbRating"),
        ]

    async def sections(self) -> list[dict]:
        """Rows for the Discover page, fetched side by side (a failing row is left out)."""
        sem = asyncio.Semaphore(4)  # a Pi and a free API: a few at a time

        async def one(label, fetch):
            async with sem:
                try:
                    return await fetch()
                except Exception as err:
                    log.warning("%s: %s", label, err)
                    return None

        if self.provider == "tmdb":
            async def row(key, title, path, t, params):
                data = await self._tmdb(path, ttl=3 * 3600, **params)
                items = [x for x in (self._norm_tmdb(i, t) for i in data.get("results", [])) if x]
                if key == "upcoming":
                    today = date.today().isoformat()
                    items = [i for i in items if (i["release_date"] or "") >= today] or items
                return {"key": key, "title": title, "items": items}

            jobs = [one(f"TMDB {spec[2]}", lambda spec=spec: row(*spec)) for spec in self._tmdb_specs()]
        else:
            async def row(key, title, t, path):
                data = await self._get(CINEMETA + path + ".json", ttl=6 * 3600)
                return {"key": key, "title": title,
                        "items": [self._norm_cinemeta(m, t) for m in data.get("metas", [])]}

            jobs = [one(f"Cinemeta {spec[3]}", lambda spec=spec: row(*spec)) for spec in self._cinemeta_specs()]
        return [r for r in await asyncio.gather(*jobs) if r]

    async def section_page(self, key: str, page: int = 1) -> dict:
        """One Discover row as a paged list ("See all"): {key, title, items, page, has_more}."""
        page = max(1, page)
        if self.provider == "tmdb":
            for k, title, path, t, params in self._tmdb_specs():
                if k != key:
                    continue
                data = await self._tmdb(path, ttl=3 * 3600, page=page, **params)
                items = [x for x in (self._norm_tmdb(i, t) for i in data.get("results", [])) if x]
                if key == "upcoming":
                    today = date.today().isoformat()
                    items = [i for i in items if (i["release_date"] or "") >= today]
                return {"key": key, "title": title, "items": items, "page": page,
                        "has_more": page < min(data.get("total_pages", 1), 500)}
        else:
            for k, title, t, path in self._cinemeta_specs():
                if k != key:
                    continue
                skip = (page - 1) * CINEMETA_PAGE
                sep = "&" if "=" in path else "/"
                data = await self._get(f"{CINEMETA}{path}{sep}skip={skip}.json", ttl=6 * 3600)
                metas = data.get("metas", [])
                return {"key": key, "title": title, "items": [self._norm_cinemeta(m, t) for m in metas],
                        "page": page, "has_more": len(metas) >= CINEMETA_PAGE * 0.9}
        raise KeyError(key)

    # -- genres ---------------------------------------------------------------------

    async def genres(self, type_: str) -> list[dict]:
        """[{id, name}] for 'movie' or 'series'. TMDB: localized names (plus the virtual genres TMDB
        lacks, see VIRTUAL); Cinemeta: English names."""
        if self.provider == "tmdb":
            data = await self._tmdb(f"/genre/{'movie' if type_ == 'movie' else 'tv'}/list",
                                    ttl=86400, persist=True)
            out = parse_tmdb_genres(data)
            names = {g["name"].lower() for g in out}
            for vid, v in VIRTUAL.items():
                if type_ in v["types"] and v["name"].lower() not in names:
                    out.append({"id": vid, "name": _(v["name"])})
            return sorted(out, key=lambda g: g["name"])
        manifest = await self._get(CINEMETA + "/manifest.json", ttl=86400, persist=True)
        return parse_cinemeta_genres(manifest, type_)

    async def _keyword_ids(self, names: list[str]) -> list[str]:
        """TMDB keyword ids for exact keyword names (looked up once, cached for a month)."""
        ids = []
        for n in names:
            try:
                res = (await self._tmdb("/search/keyword", ttl=30 * 86400, persist=True,
                                        query=n)).get("results", [])
            except Exception as err:
                log.warning("TMDB keyword %r: %s", n, err)
                continue
            hit = next((k for k in res if (k.get("name") or "").lower() == n.lower()), None)
            if hit:
                ids.append(str(hit["id"]))
        return ids

    async def _genre_params(self, genre: str) -> dict:
        """TMDB discover filters for a genre id: a real genre, or one of the virtual ones."""
        if genre.isdigit():
            return {"with_genres": genre}
        v = VIRTUAL.get(genre)
        if not v:
            raise ValueError(_("unknown genre"))
        p = {}
        if v.get("genres"):
            p["with_genres"] = ",".join(v["genres"])
        if v.get("language"):
            p["with_original_language"] = v["language"]
        if v.get("keywords"):
            ids = await self._keyword_ids(v["keywords"])
            p["with_keywords"] = "|".join(ids) if ids else "0"  # none found: match nothing
        return p

    async def discover(self, type_: str, genre: str, page: int = 1, sort: str = "popular",
                       year: str = "", ttl: float = 3 * 3600, persist: bool = False) -> dict:
        """Titles of one genre: {items, page, has_more}. sort: popular | rated | recent;
        year: '2019' or a decade like '2010s'."""
        page = max(1, page)
        sort = sort if sort in SORTS else "popular"
        gte, lte = year_range(year)
        if self.provider == "tmdb":
            kind = "movie" if type_ == "movie" else "tv"
            params = await self._genre_params(str(genre))
            datef = "primary_release_date" if kind == "movie" else "first_air_date"
            if sort == "recent":
                lte = min(lte or "9999", date.today().isoformat())
            params.update({"sort_by": SORTS[sort][0].format(date=datef), "page": page,
                           "include_adult": "false", "vote_count.gte": SORTS[sort][1][kind]})
            if gte:
                params[f"{datef}.gte"] = gte
            if lte and (sort == "recent" or year):
                params[f"{datef}.lte"] = lte
            data = await self._tmdb(f"/discover/{kind}", ttl=ttl, persist=persist, **params)
            items = [x for x in (self._norm_tmdb(i, type_) for i in data.get("results", [])) if x]
            return {"items": items, "page": page, "has_more": page < min(data.get("total_pages", 1), 500)}
        skip = (page - 1) * CINEMETA_PAGE
        cat = "imdbRating" if sort == "rated" else "top"
        data = await self._get(f"{CINEMETA}/catalog/{type_}/{cat}/genre={quote(str(genre))}&skip={skip}.json",
                               ttl=ttl, persist=persist)
        metas = data.get("metas", [])
        items = [self._norm_cinemeta(m, type_) for m in metas]
        if gte or lte:  # Cinemeta can't filter by date: trim the page (the list may come out short)
            items = [i for i in items if i["year"] and gte[:4] <= str(i["year"]) <= (lte or "9999")[:4]]
        if sort == "recent":
            items.sort(key=lambda i: i["release_date"] or str(i["year"] or ""), reverse=True)
        return {"items": items, "page": page, "has_more": len(metas) >= CINEMETA_PAGE * 0.9}

    async def genre_images(self, type_: str) -> dict:
        """{genre id: backdrop url} - the most popular title of each genre, distinct across genres.
        Cached for a week (one TMDB call per genre the first time)."""
        genres = await self.genres(type_)
        sem = asyncio.Semaphore(4)

        async def one(g):
            async with sem:
                try:
                    r = await self.discover(type_, g["id"], 1, ttl=7 * 86400, persist=True)
                except Exception as err:
                    log.debug("genre image %s: %s", g["id"], err)
                    return []
                return [i["backdrop"].replace("/w1280/", "/w780/") for i in r["items"] if i.get("backdrop")]

        pools = await asyncio.gather(*(one(g) for g in genres))
        used, out = set(), {}
        for g, pool in zip(genres, pools):
            pick = next((u for u in pool if u not in used), pool[0] if pool else None)
            if pick:
                used.add(pick)
                out[g["id"]] = pick
        return out

    async def search(self, query: str, page: int = 1) -> list[dict]:
        page = max(1, page)
        if self.provider == "tmdb":
            data = await self._tmdb("/search/multi", ttl=3600, query=query, include_adult="false", page=page)
            items = [x for x in (self._norm_tmdb(i) for i in data.get("results", [])) if x]
            return sorted(items, key=lambda i: -(i.get("votes") or 0) * (2 if i["poster"] else 1))
        lists = []
        for t in ("movie", "series"):
            skip = f"&skip={(page - 1) * CINEMETA_PAGE}" if page > 1 else ""
            data = await self._get(f"{CINEMETA}/catalog/{t}/top/search={query}{skip}.json", ttl=3600)
            lists.append([self._norm_cinemeta(m, t) for m in data.get("metas", [])[:20]])
        # interleave so a series isn't buried under 20 movies (and vice versa)
        return [i for pair in zip(*lists) for i in pair] + lists[0][len(lists[1]):] + lists[1][len(lists[0]):]

    # -- explore ----------------------------------------------------------------------

    async def providers_it(self, type_: str) -> list[dict]:
        """Streaming services in the hub's region, best known first: [{id, name, logo}]."""
        kind = "movie" if type_ == "movie" else "tv"
        data = await self._tmdb(f"/watch/providers/{kind}", ttl=7 * 86400, persist=True,
                                watch_region=self.region)
        rows = sorted(data.get("results", []), key=lambda p: (
            (p.get("display_priorities") or {}).get(self.region, p.get("display_priority", 999))))
        # JustWatch's own entries are not services one subscribes to
        rows = [p for p in rows if not p["provider_name"].startswith("JustWatch")]
        return [{"id": p["provider_id"], "name": p["provider_name"],
                 "logo": IMG + "w92" + p["logo_path"] if p.get("logo_path") else None} for p in rows[:14]]

    async def explore(self, type_: str, f: dict, page: int = 1) -> dict:
        """Filtered browsing: {items, page, has_more, total}. `f` holds validated filters
        (see explore.parse_filters). Cinemeta knows only one genre and popular / rated."""
        page = max(1, min(page, 500))
        sort = f.get("sort") or "popular"
        if self.provider != "tmdb":
            cat = "imdbRating" if sort == "rated" else "top"
            genre = (f.get("genres") or [""])[0]
            skip = (page - 1) * CINEMETA_PAGE
            extra = (f"genre={quote(genre)}&" if genre else "") + f"skip={skip}"
            data = await self._get(f"{CINEMETA}/catalog/{type_}/{cat}/{extra}.json", ttl=3 * 3600)
            metas = data.get("metas", [])
            return {"items": [self._norm_cinemeta(m, type_) for m in metas], "page": page,
                    "has_more": len(metas) >= CINEMETA_PAGE * 0.9, "total": None}
        kind = "movie" if type_ == "movie" else "tv"
        datef = "primary_release_date" if kind == "movie" else "first_air_date"
        params = await self._explore_params(type_, f)
        params.update({"sort_by": EXPLORE_SORTS[sort].format(date=datef), "page": page,
                       "include_adult": "false"})
        data = await self._tmdb(f"/discover/{kind}", ttl=3 * 3600, **params)
        items = [x for x in (self._norm_tmdb(i, type_) for i in data.get("results", [])) if x]
        return {"items": items, "page": page, "has_more": page < min(data.get("total_pages", 1), 500),
                "total": data.get("total_results")}

    async def _explore_params(self, type_: str, f: dict) -> dict:
        kind = "movie" if type_ == "movie" else "tv"
        datef = "primary_release_date" if kind == "movie" else "first_air_date"
        sort = f.get("sort") or "popular"
        p: dict = {}
        # several genres must all match; virtual genres bring keywords / language along
        ids, keywords = [], []
        for g in f.get("genres") or []:
            gp = await self._genre_params(g)
            ids += [x for x in str(gp.get("with_genres", "")).split(",") if x]
            if "with_keywords" in gp:
                keywords.append(gp["with_keywords"])
            if "with_original_language" in gp:
                p["with_original_language"] = gp["with_original_language"]
        if ids:
            p["with_genres"] = ",".join(dict.fromkeys(ids))
        if keywords:
            p["with_keywords"] = "|".join(keywords)
        lo, hi = f.get("year_from"), f.get("year_to")
        today = date.today().isoformat()
        if lo:
            p[f"{datef}.gte"] = f"{lo}-01-01"
        if hi:
            p[f"{datef}.lte"] = f"{hi}-12-31"
        if sort == "newest":  # not the announced-but-unreleased
            p[f"{datef}.lte"] = min(p.get(f"{datef}.lte", "9999"), today)
        for key, name in (("rating_min", "vote_average.gte"), ("runtime_min", "with_runtime.gte"),
                          ("runtime_max", "with_runtime.lte"), ("lang", "with_original_language"),
                          ("country", "with_origin_country"), ("votes_max", "vote_count.lte")):
            if f.get(key):
                p[name] = f[key]
        if f.get("person"):
            if kind != "movie":  # TMDB cannot filter series by person
                raise ValueError(_("Actors and directors can filter films only"))
            p[{"cast": "with_cast", "crew": "with_crew"}.get(f.get("role"), "with_people")] = f["person"]
        if f.get("providers"):
            p.update({"with_watch_providers": "|".join(str(x) for x in f["providers"]),
                      "watch_region": self.region, "with_watch_monetization_types": "flatrate|free|ads"})
        # a floor on votes keeps one-vote wonders off the top; narrow searches need a lower one
        narrow = bool(f.get("lang") or f.get("country") or f.get("providers") or f.get("genres")
                      or (hi and hi < 1980))
        floor = {"popular": 10, "rated": 300 if kind == "movie" else 150, "newest": 10, "oldest": 30,
                 "voted": 10}[sort]
        if sort == "rated" and narrow:
            floor = 60
        if f.get("rating_min"):
            floor = max(floor, 30 if narrow else 100)
        if f.get("person"):
            floor = 0
        if f.get("votes_min") is not None:
            floor = f["votes_min"]
        if floor:
            p["vote_count.gte"] = floor
        return p

    async def surprise(self, type_: str, f: dict) -> list[dict]:
        """A random page of well liked titles matching the filters (the caller picks one)."""
        f = {**f, "sort": "popular"}
        if self.provider == "tmdb":
            f.setdefault("rating_min", 6.5)
            f.setdefault("votes_min", 200)
        first = await self.explore(type_, f, 1)
        pages = 1
        if self.provider == "tmdb":
            pages = max(1, min(((first.get("total") or 0) + 19) // 20, 60))
        elif first["has_more"]:
            pages = 8
        page = random.randint(1, pages)
        items = (await self.explore(type_, f, page))["items"] if page > 1 else first["items"]
        items = list(items or first["items"])
        random.shuffle(items)
        return items

    async def search_all(self, query: str, page: int = 1) -> dict:
        """Titles and people: {items, people, page, has_more}."""
        page = max(1, min(page, 500))
        if self.provider != "tmdb":
            # its search answers everything at once: asking for more pages only repeats it
            return {"items": await self.search(query), "people": [], "page": 1, "has_more": False}
        data = await self._tmdb("/search/multi", ttl=3600, query=query, include_adult="false", page=page)
        results = data.get("results", [])
        items = [x for x in (self._norm_tmdb(i) for i in results) if x]
        items.sort(key=lambda i: -(i.get("votes") or 0) * (2 if i["poster"] else 1))
        people = [_norm_person(i) for i in results if i.get("media_type") == "person"]
        return {"items": items, "people": people, "page": page,
                "has_more": page < min(data.get("total_pages", 1), 500)}

    async def search_people(self, query: str) -> list[dict]:
        if self.provider != "tmdb":
            return []
        data = await self._tmdb("/search/person", ttl=3600, query=query, include_adult="false")
        return [_norm_person(i) for i in data.get("results", [])[:20]]

    async def person(self, pid: int) -> dict:
        """Photo, biography and filmography, split into directed / acted / written / as themselves."""
        if self.provider != "tmdb":
            raise KeyError(_("People need a TMDB key"))
        d = await self._tmdb(f"/person/{pid}", ttl=24 * 3600, append_to_response="combined_credits,translations")
        bio = d.get("biography") or next(
            (t["data"].get("biography") for t in (d.get("translations") or {}).get("translations", [])
             if t.get("iso_639_1") == "en" and t.get("data", {}).get("biography")), "")
        groups: dict[str, dict] = {"directed": {}, "acted": {}, "written": {}, "self": {}}

        def add(group, credit, note):
            item = self._norm_tmdb(credit)
            if not item or credit.get("adult"):
                return
            key = (item["type"], item["id"])
            have = groups[group].get(key)
            if have:  # one title, several jobs or characters
                if note and note not in have["note"].split(", "):
                    have["note"] = ", ".join(x for x in (have["note"], note) if x)
                return
            item["note"] = note
            for big in ("overview", "backdrop"):
                item.pop(big, None)
            groups[group][key] = item

        credits = d.get("combined_credits") or {}
        for c in credits.get("cast", []):
            role = (c.get("character") or "").strip()
            own = SELF_RE.match(role) or APPEARANCE_GENRES & set(c.get("genre_ids") or [])
            add("self" if own else "acted", c, role)
        for c in credits.get("crew", []):
            job = c.get("job") or ""
            if job in ("Director", "Series Director", "Creator"):
                add("directed", c, "")
            elif c.get("department") == "Writing":
                add("written", c, "")
        return {"id": pid, "name": d.get("name") or "", "bio": bio or "",
                "photo": IMG + "h632" + d["profile_path"] if d.get("profile_path") else None,
                "department": d.get("known_for_department"), "birthday": d.get("birthday"),
                "deathday": d.get("deathday"), "place": d.get("place_of_birth"),
                "groups": {k: list(v.values()) for k, v in groups.items()}}

    async def similar(self, type_: str, id_: str, page: int = 1) -> dict:
        page = max(1, min(page, 500))
        if self.provider != "tmdb" or not id_.startswith("tmdb:"):
            return {"items": [], "page": page, "has_more": False}
        kind = "movie" if type_ == "movie" else "tv"
        base = f"/{kind}/{int(id_.split(':', 1)[1])}"
        data = await self._tmdb(base + "/recommendations", ttl=12 * 3600, page=page)
        if not data.get("total_results"):
            data = await self._tmdb(base + "/similar", ttl=12 * 3600, page=page)
        items = [x for x in (self._norm_tmdb(i, type_) for i in data.get("results", [])) if x]
        return {"items": items, "page": page, "has_more": page < min(data.get("total_pages", 1), 500)}

    async def collection(self, cid: int) -> dict:
        """A saga: {id, name, overview, items} in release order."""
        if self.provider != "tmdb":
            raise KeyError(_("unknown list"))
        d = await self._tmdb(f"/collection/{cid}", ttl=24 * 3600, persist=True)
        items = [x for x in (self._norm_tmdb(i, "movie") for i in d.get("parts", [])) if x]
        items.sort(key=lambda i: i["release_date"] or "9999")
        return {"id": cid, "name": d.get("name") or "", "overview": d.get("overview") or "", "items": items}

    # -- details ----------------------------------------------------------------------

    async def details(self, type_: str, id_: str) -> dict:
        if id_.startswith("tmdb:"):
            return await self._tmdb_details(type_, id_.split(":", 1)[1])
        if self.provider == "tmdb":
            # IMDb id while TMDB is configured (e.g. old watchlist entry): look it up
            found = await self._tmdb(f"/find/{id_}", external_source="imdb_id", persist=True,
                                     ttl=30 * 86400)
            res = found.get("movie_results" if type_ == "movie" else "tv_results") or []
            if res:
                return await self._tmdb_details(type_, str(res[0]["id"]))
        return await self._cinemeta_details(type_, id_)

    async def _tmdb_details(self, type_: str, tid: str) -> dict:
        kind = "movie" if type_ == "movie" else "tv"
        d = await self._tmdb(f"/{kind}/{tid}", ttl=12 * 3600, persist=True,
                             append_to_response="external_ids,videos,credits,translations,release_dates,recommendations",
                             include_video_language="it,en,null")
        item = self._norm_tmdb(d, type_)
        item["imdb_id"] = (d.get("external_ids") or {}).get("imdb_id") or d.get("imdb_id")
        en = next((t["data"] for t in (d.get("translations") or {}).get("translations", [])
                   if t.get("iso_639_1") == "en"), {})
        if not item["overview"]:
            item["overview"] = en.get("overview") or ""
        en_title = en.get("title") or en.get("name") or ""
        item["titles"] = _uniq([item["title"], en_title, item["original_title"]])
        vids = sorted((d.get("videos") or {}).get("results", []),
                      key=lambda v: (v.get("type") != "Trailer", v.get("iso_639_1") != "it"))
        yt = next((v for v in vids if v.get("site") == "YouTube"), None)
        item["trailer"] = f"https://www.youtube.com/watch?v={yt['key']}" if yt else None
        item["cast"] = [c["name"] for c in (d.get("credits") or {}).get("cast", [])[:8]]
        item["status"] = d.get("status")
        item["genres"] = [g["name"] for g in d.get("genres", [])]
        item["genre_ids"] = [str(g["id"]) for g in d.get("genres", []) if g.get("id") is not None]
        credits = d.get("credits") or {}
        bosses = (d.get("created_by") or []) if type_ == "series" else [
            c for c in credits.get("crew", []) if c.get("job") == "Director"]
        item["directors"] = [_credit(c) for c in bosses[:4]]
        item["people"] = [_credit(c) for c in credits.get("cast", [])[:20]]
        col = d.get("belongs_to_collection")
        item["collection"] = {"id": col["id"], "name": col.get("name") or ""} if col else None
        item["similar"] = [x for x in (self._norm_tmdb(i, type_)
                                       for i in (d.get("recommendations") or {}).get("results", [])[:12]) if x]
        if type_ == "movie":
            item["runtime"] = d.get("runtime")
            item["digital_release"] = _digital_release(d, self.region)
        else:
            item["runtime"] = (d.get("episode_run_time") or [None])[0]
            item["seasons"] = [
                {"season": s["season_number"], "name": s.get("name"),
                 "episodes": s.get("episode_count"), "air_date": s.get("air_date"),
                 "poster": IMG + "w185" + s["poster_path"] if s.get("poster_path") else None}
                for s in d.get("seasons", []) if s.get("season_number", 0) > 0]
            nxt = d.get("next_episode_to_air")
            item["next_episode"] = ({"season": nxt["season_number"], "episode": nxt["episode_number"],
                                     "air_date": nxt.get("air_date"), "title": nxt.get("name")}
                                    if nxt else None)
            item["in_production"] = d.get("in_production")
        return item

    async def _cinemeta_details(self, type_: str, imdb: str) -> dict:
        d = (await self._get(f"{CINEMETA}/meta/{type_}/{imdb}.json", ttl=12 * 3600,
                             persist=True)).get("meta") or {}
        item = self._norm_cinemeta(d, type_)
        item["titles"] = _uniq([item["title"]])
        tr = (d.get("trailers") or [{}])[0].get("source")
        item["trailer"] = f"https://www.youtube.com/watch?v={tr}" if tr else None
        item["cast"] = (d.get("cast") or [])[:8]
        item["directors"] = [{"id": None, "name": n} for n in (d.get("director") or [])[:4]]
        item["people"] = [{"id": None, "name": n} for n in item["cast"]]
        item["collection"], item["similar"] = None, []
        item["runtime"] = d.get("runtime")
        item["status"] = d.get("status")
        if type_ == "series":
            seasons: dict[int, list] = {}
            for v in d.get("videos") or []:
                if v.get("season"):
                    seasons.setdefault(v["season"], []).append(v)
            item["seasons"] = [{"season": n, "name": f"Season {n}", "episodes": len(eps),
                                "air_date": min((e.get("released") or "")[:10] for e in eps) or None,
                                "poster": None} for n, eps in sorted(seasons.items())]
            today = date.today().isoformat()
            upcoming = sorted((v for v in d.get("videos") or []
                               if v.get("season") and (v.get("released") or "")[:10] > today),
                              key=lambda v: v["released"])
            item["next_episode"] = ({"season": upcoming[0]["season"],
                                     "episode": upcoming[0].get("episode") or upcoming[0].get("number"),
                                     "air_date": upcoming[0]["released"][:10],
                                     "title": upcoming[0].get("name")} if upcoming else None)
        return item

    async def episodes(self, type_: str, id_: str, season: int) -> list[dict]:
        if id_.startswith("tmdb:"):
            d = await self._tmdb(f"/tv/{id_.split(':', 1)[1]}/season/{season}", ttl=6 * 3600,
                                 persist=True)
            return [{"season": season, "episode": e["episode_number"], "title": e.get("name") or "",
                     "overview": e.get("overview") or "", "air_date": e.get("air_date"),
                     "still": IMG + "w300" + e["still_path"] if e.get("still_path") else None}
                    for e in d.get("episodes", [])]
        d = (await self._get(f"{CINEMETA}/meta/series/{id_}.json", ttl=6 * 3600,
                             persist=True)).get("meta") or {}
        eps = [v for v in d.get("videos") or [] if v.get("season") == season]
        return sorted(({"season": season, "episode": v.get("episode") or v.get("number"),
                        "title": v.get("name") or v.get("title") or "",
                        "overview": v.get("overview") or v.get("description") or "",
                        "air_date": (v.get("released") or v.get("firstAired") or "")[:10] or None,
                        "still": v.get("thumbnail")} for v in eps), key=lambda e: e["episode"])


def _credit(c: dict) -> dict:
    return {"id": c.get("id"), "name": c.get("name") or "", "character": c.get("character") or "",
            "photo": IMG + "w185" + c["profile_path"] if c.get("profile_path") else None}


def _norm_person(p: dict) -> dict:
    return {"id": p["id"], "name": p.get("name") or "",
            "photo": IMG + "w185" + p["profile_path"] if p.get("profile_path") else None,
            "department": p.get("known_for_department"),
            "known_for": [x for x in ((k.get("title") or k.get("name")) for k in p.get("known_for") or []) if x][:3]}


def _uniq(xs):
    seen, out = set(), []
    for x in xs:
        if x and x.lower() not in seen:
            seen.add(x.lower())
            out.append(x)
    return out


def _digital_release(d: dict, region: str) -> str | None:
    """Earliest digital (4) or physical (5) release date, local region first."""
    best = None
    for c in (d.get("release_dates") or {}).get("results", []):
        for rd in c.get("release_dates", []):
            if rd.get("type") in (4, 5) and rd.get("release_date"):
                day = rd["release_date"][:10]
                if c.get("iso_3166_1") == region:
                    return day
                best = min(best or day, day)
    return best
