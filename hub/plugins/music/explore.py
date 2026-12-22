"""Exploring music: endless lists, one search over library and catalogues, routes under /api/p/music/explore.

Every list is a *feed*: ``GET explore/feed/{feed}?cursor=…`` → ``{kind, items, next, errors}``. ``next`` is an
opaque cursor, ``null`` at the real end. Items carry ``key`` so the page can drop what it already shows. A feed
page asks a handful of things from a source; one that fails is reported in ``errors`` and the rest still comes.

Only artist names, album titles and genre/year choices leave the hub (Deezer, Apple, MusicBrainz).
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import date, timedelta

import aiohttp
from aiohttp import web

from ...i18n import _
from .discover import DiscoverError, map_album, map_artist, map_track
from .musicbrainz import MetaError, norm, norm_title, same_artist
from .subsonic import SubsonicError

log = logging.getLogger("hub.music.explore")

NEW_DAYS = 90            # "New releases" from the charts
MINE_DAYS = 550          # …from your own artists, who do not publish every month
PAGE = 24
SEARCH_PAGE = 24
SEEDS_MAX = 120
LIB_TTL = 300
# Apple genre ids whose Italian charts feed "New releases" after the general one
APPLE_GENRES = (14, 18, 21, 20, 7, 10, 15, 11, 16, 6, 24, 5, 2)
TIERS = ((25, None), (12, 24), (6, 11), (3, 5))      # number of pressings: the famous first
# MusicBrainz tags, grouped; the group names are translated by the page, the genre names are not
GENRES = (
    ("Rock", ("rock", "classic rock", "progressive rock", "hard rock", "psychedelic rock", "punk", "post-punk",
              "new wave", "grunge", "alternative rock", "indie rock", "shoegaze", "post-rock")),
    ("Metal", ("metal", "heavy metal", "thrash metal", "death metal", "black metal", "doom metal", "progressive metal")),
    ("Pop", ("pop", "synth-pop", "indie pop", "dream pop", "britpop", "italian pop", "cantautorato")),
    ("Jazz and blues", ("jazz", "bebop", "cool jazz", "hard bop", "jazz fusion", "free jazz", "blues", "bossa nova")),
    ("Soul and hip hop", ("soul", "funk", "disco", "r&b", "hip hop", "trip hop", "reggae", "dub", "ska")),
    ("Electronic", ("electronic", "ambient", "house", "techno", "trance", "drum and bass", "idm", "downtempo")),
    ("Folk and country", ("folk", "singer-songwriter", "folk rock", "country", "americana", "world")),
    ("Classical and film", ("classical", "opera", "soundtrack")),
)
TAGS = {g for _grp, names in GENRES for g in names}


def _artist_of(x: dict) -> dict:
    """The artist of a chart album or song, as an artist."""
    a = x.get("artist") if isinstance(x.get("artist"), dict) else {}
    return {**map_artist(a), "name": "" if a.get("name") == "Various Artists" else a.get("name") or "",
            "id": "" if a.get("name") == "Various Artists" else str(a.get("id") or "")}


def akey(a: dict) -> str:
    """Identity of an album across sources and editions."""
    return f"{norm(a.get('artist', ''))}|{norm_title(a.get('title') or a.get('name') or '')}"


def spread(items: list[dict]) -> list[dict]:
    """Same order, but the second album of an artist comes after everyone's first, and so on."""
    nth: dict[str, int] = {}
    ranked = []
    for i, a in enumerate(items):
        k = norm(a.get("artist", ""))
        nth[k] = nth.get(k, 0) + 1
        ranked.append((nth[k], i, a))
    return [a for _n, _i, a in sorted(ranked, key=lambda r: r[:2])]


def _page(items: list, page: int, size: int = PAGE):
    part = items[(page) * size:(page + 1) * size]
    return part, page + 1 if (page + 1) * size < len(items) else None


class Explorer:
    def __init__(self, plugin):
        self.p = plugin
        self._artists: tuple[float, list] = (0.0, [])

    @property
    def disc(self):
        return self.p.disc

    # -- library helpers ----------------------------------------------------------------------------
    async def lib_artists(self) -> list[dict]:
        ts, got = self._artists
        if time.time() - ts < LIB_TTL:
            return got
        try:
            got = await self.p.nav.artists()
        except (SubsonicError, ValueError):
            got = []
        self._artists = (time.time(), got)
        return got

    async def owned_names(self) -> set[str]:
        return {norm(a["name"]) for a in await self.lib_artists()}

    async def seeds(self) -> list[dict]:
        """Artists to start from: the ones listened to most, then the rest of the library (rotating daily)."""
        out, seen = [], set()
        for row in self.p.listens.top("artist", 0, 40):
            out.append({"name": row.get("name") or "", "why": "listen"})
        rest = [a["name"] for a in await self.lib_artists()]
        random.Random(date.today().toordinal()).shuffle(rest)
        out += [{"name": n, "why": "own"} for n in rest]
        res = []
        for s in out:
            k = norm(s["name"])
            if k and k not in seen and k not in ("various artists", "unknown artist", "unknown", "artisti vari"):
                seen.add(k)
                res.append(s)
        return res[:SEEDS_MAX]

    async def mark_artists(self, items: list[dict]) -> list[dict]:
        names = await self.owned_names()
        for a in items:
            a["owned"] = norm(a.get("name", "")) in names
            a["key"] = norm(a.get("name", "")) or a.get("id", "")
        return items

    async def albums_out(self, items: list[dict]) -> list[dict]:
        await self.disc.mark(items)
        for a in items:
            a["key"] = akey(a)
        return items

    async def tracks_out(self, items: list[dict]) -> list[dict]:
        idx = await self.disc.index()
        for t in items:
            t["owned"] = idx.match(t.get("artist", ""), t["album"]) if idx and t.get("album") else None
            t["key"] = f"{norm(t.get('artist', ''))}|{norm(t.get('title', ''))}"
        return items

    # -- Deezer helpers -----------------------------------------------------------------------------
    async def dz_list(self, path: str, mapper, ttl: float = 6 * 3600, **params) -> list[dict]:
        async def fetch():
            d = await self.disc._dz(path, **params)
            return [mapper(x) for x in d.get("data") or [] if isinstance(x, dict) and x.get("id")]
        return [dict(x) for x in await self.disc.cached(f"x:{path}:{sorted(params.items())}", ttl, fetch)]

    async def dz_artist(self, name: str) -> dict | None:
        """The Deezer artist that carries this library name."""
        found = await self.dz_list("/search/artist", map_artist, 24 * 3600, q=name, limit=5)
        return next((a for a in found if norm(a["name"]) == norm(name)),
                    next((a for a in found if same_artist(a["name"], name)), None))

    async def related(self, name: str) -> list[dict]:
        a = await self.dz_artist(name)
        return await self.dz_list(f"/artist/{a['id']}/related", map_artist, 24 * 3600, limit=20) if a else []

    async def releases(self, aid: str, name: str) -> list[dict]:
        out = await self.disc.artist_albums(aid)
        for a in out:
            a["artist"] = a.get("artist") or name
        return out

    @staticmethod
    async def gather(coros: list, errors: dict) -> list:
        """Results of the ones that worked. All failing is an error, one failing is a note."""
        res = await asyncio.gather(*coros, return_exceptions=True)
        good = []
        for r in res:
            if isinstance(r, (DiscoverError, MetaError)):
                errors["source"] = str(r)
            elif isinstance(r, (aiohttp.ClientError, asyncio.TimeoutError, ValueError, SubsonicError)):
                errors["source"] = _("The music service is not reachable")
            elif isinstance(r, BaseException):
                raise r
            else:
                good.append(r)
        if res and not good:
            raise DiscoverError(errors["source"])
        return good

    async def chart_genres(self, first: int) -> list[int]:
        """The genre charts to walk through: the one asked for, then (for the general chart) all the others."""
        if first:
            return [first]
        try:
            return [0] + [int(g["id"]) for g in await self.disc.genres()]
        except DiscoverError:
            return [0]

    # -- feeds --------------------------------------------------------------------------------------
    async def f_chart(self, kind: str, genre: int, cursor: str) -> dict:
        """Deezer charts; they are short, so they continue with the genre charts (general chart) or with the
        albums / related artists of the genre's artists."""
        n = int(cursor or 0)
        errors: dict = {}
        genres = await self.chart_genres(genre)
        items: list = []
        nxt = None
        if not genre or n == 0:
            if n < len(genres):
                items = await (self.genre_artists(genres[n]) if kind == "artists" and genres[n]
                               else self.disc.chart(kind, genres[n], 100))
                nxt = n + 1 if (n + 1 < len(genres) or genre) else None
        if genre and (n > 0 or not items):
            artists = await self.genre_artists(genre)
            step = 4
            page = max(n - 1, 0)
            part = artists[page * step:(page + 1) * step]
            nxt = page + 2 if (page + 1) * step < len(artists) else None
            if kind == "albums":
                for rel in await self.gather([self.releases(a["id"], a["name"]) for a in part], errors):
                    items += [x for x in rel if x.get("type") in ("album", "ep")][:8]
            elif kind == "artists":
                if n == 0:
                    items, nxt = artists, 1
                else:
                    for rel in await self.gather([self.dz_list(f"/artist/{a['id']}/related", map_artist, 24 * 3600,
                                                               limit=20) for a in part], errors):
                        items += rel
            else:
                for top in await self.gather([self.dz_list(f"/artist/{a['id']}/top", map_track, 600, limit=8)
                                              for a in part], errors):
                    items += top
        out = {"albums": self.albums_out, "artists": self.mark_artists, "tracks": self.tracks_out}[kind]
        return {"kind": {"albums": "album", "artists": "artist", "tracks": "track"}[kind],
                "items": await out(items), "next": nxt, "errors": errors}

    async def genre_artists(self, genre: int) -> list[dict]:
        """Who is in one genre. Deezer's artist chart ignores the genre (it answers with the country's overall
        chart), so take the artists of the genre's album and song charts, which do follow it."""
        errors: dict = {}
        seen, out = set(), []
        lists = await self.gather([self.dz_list(f"/chart/{genre}/albums", _artist_of, limit=100),
                                   self.dz_list(f"/chart/{genre}/tracks", _artist_of, 600, limit=50)], errors)
        for lst in lists:
            for a in lst:
                if a["id"] and a["id"] not in seen:
                    seen.add(a["id"])
                    out.append(a)
        return out

    async def f_top_it(self, cursor: str) -> dict:
        items = [dict(a) for a in await self.disc._apple("albums", 100)]
        part, nxt = _page(items, int(cursor or 0))
        return {"kind": "album", "items": await self.albums_out(part), "next": nxt, "errors": {}}

    async def f_new(self, cursor: str) -> dict:
        """Recent releases: Apple's Italian chart first, then the chart of each genre."""
        n = int(cursor or 0)
        cut = (date.today() - timedelta(days=NEW_DAYS)).isoformat()
        errors: dict = {}
        items: list = []
        nxt = n + 1 if n < len(APPLE_GENRES) else None
        try:
            got = [dict(a) for a in await self.disc._apple("albums", 100)] if n == 0 else \
                await self.disc.apple_genre(APPLE_GENRES[n - 1]) if n <= len(APPLE_GENRES) else []
            items = sorted((a for a in got if a.get("released", "") >= cut and a["released"] <= date.today().isoformat()),
                           key=lambda a: a["released"], reverse=True)
        except DiscoverError as err:
            if nxt is None:
                raise
            errors["source"] = str(err)
        return {"kind": "album", "items": await self.albums_out(items), "next": nxt, "errors": errors}

    async def f_mine(self, cursor: str) -> dict:
        """Recent releases of the artists you listen to or own."""
        n, step = int(cursor or 0), 4
        seeds = await self.seeds()
        cut = (date.today() - timedelta(days=MINE_DAYS)).isoformat()
        errors: dict = {}

        async def one(name):
            a = await self.dz_artist(name)
            return [x for x in await self.releases(a["id"], a["name"]) if x.get("released", "") >= cut] if a else []
        items = [x for lst in await self.gather([one(s["name"]) for s in seeds[n * step:(n + 1) * step]], errors)
                 for x in lst]
        items.sort(key=lambda a: a.get("released", ""), reverse=True)
        return {"kind": "album", "items": await self.albums_out(items),
                "next": n + 1 if (n + 1) * step < len(seeds) else None, "errors": errors}

    async def f_similar(self, cursor: str) -> dict:
        """Artists related to yours that you do not have; after your own, the related of those."""
        n, step = int(cursor or 0), 4
        names = [s["name"] for s in await self.seeds()]
        errors: dict = {}

        async def one(name):
            return name, await self.related(name)
        first_round = (len(names) + step - 1) // step
        if n < first_round:
            part = names[n * step:(n + 1) * step]
            nxt = n + 1 if names else None
        else:                                                 # second round: the neighbours of the neighbours
            found = await self.gather([one(x) for x in names[:6]], errors) if names else []
            have = {norm(x) for x in names}
            hop = [x for x in dict.fromkeys(a["name"] for _n, lst in found for a in lst[:8]) if norm(x) not in have]
            page = n - first_round
            part = hop[page * step:(page + 1) * step]
            nxt = n + 1 if (page + 1) * step < len(hop) else None
        items = []
        for name, lst in (await self.gather([one(x) for x in part], errors) if part else []):
            items += [{**a, "because": name} for a in lst]
        items = [a for a in await self.mark_artists(items) if not a["owned"]]
        return {"kind": "artist", "items": items, "next": nxt, "errors": errors}

    async def filled(self, one_page, cursor: str, tries: int = 3) -> dict:
        """Skip over seeds that give nothing, so that one scroll brings something."""
        page = await one_page(cursor)
        while not page["items"] and page["next"] is not None and tries > 1:
            tries -= 1
            page = await one_page(str(page["next"]))
        return page

    async def f_foryou(self, cursor: str) -> dict:
        """"Because you listen to X": one section per seed, albums of related artists you do not have."""
        n = int(cursor or 0)
        seeds = await self.seeds()
        errors: dict = {}
        sections = []
        if n < len(seeds):
            seed = seeds[n]
            names = await self.owned_names()
            found = []
            for lst in await self.gather([self.related(seed["name"])], errors):
                found = [a for a in lst if norm(a["name"]) not in names][:8]

            async def best(a):
                rel = await self.dz_list(f"/artist/{a['id']}/albums", map_album, 24 * 3600, limit=25)
                rel = [x for x in rel if x.get("type") == "album"] or rel
                if not rel:
                    return None
                return {**max(rel, key=lambda x: x.get("fans") or 0), "artist": a["name"]}
            albums = [x for x in await self.gather([best(a) for a in found], errors) if x] if found else []
            albums = [a for a in await self.albums_out(albums) if not a["owned"]]
            if albums:
                sections.append({"key": norm(seed["name"]), "seed": seed["name"], "why": seed["why"], "albums": albums})
        return {"kind": "section", "items": sections, "next": n + 1 if n + 1 < len(seeds) else None, "errors": errors}

    async def f_missing(self, cursor: str) -> dict:
        """Studio albums you do not have, artist by artist."""
        n, step = int(cursor or 0), 2
        artists = [s for s in await self.seeds() if norm(s["name"]) in await self.owned_names()]
        errors: dict = {}

        async def one(name):
            a = await self.dz_artist(name)
            if not a:
                return None
            rel = [x for x in await self.releases(a["id"], a["name"]) if x.get("type") == "album"]
            rel = self.disc._dedupe(rel, a["name"])
            albums = [x for x in await self.albums_out(rel) if not x["owned"]]
            return {"key": norm(name), "seed": name, "why": "missing", "albums": albums} if albums else None
        got = await self.gather([one(s["name"]) for s in artists[n * step:(n + 1) * step]], errors)
        return {"kind": "section", "items": [x for x in got if x],
                "next": n + 1 if (n + 1) * step < len(artists) else None, "errors": errors}

    async def f_years(self, tag: str, first: int, last: int, cursor: str) -> dict:
        """Albums by genre and/or years from MusicBrainz, most re-pressed first."""
        if tag and tag not in TAGS:
            raise ValueError(_("Invalid request"))
        if first and not (1900 <= first <= last <= date.today().year + 1):
            raise ValueError(_("Invalid request"))
        try:
            tier, offset = (int(x) for x in (cursor or "0:0").split(":"))
            lo_hi = TIERS[tier]
        except (ValueError, IndexError):
            raise ValueError(_("Invalid request"))
        d = await self.p.mb.browse_albums(tag, first, last, lo_hi, offset)
        items = spread([dict(g) for g in d["items"] if g.get("artist") != "Various Artists"])
        if offset + 100 < d["count"] and offset < 900:
            nxt = f"{tier}:{offset + 100}"
        else:
            nxt = f"{tier + 1}:0" if tier + 1 < len(TIERS) else None
        return {"kind": "mbalbum", "items": await self.albums_out(items), "next": nxt, "errors": {}}

    async def feed(self, name: str, q) -> dict:
        cursor = q.get("cursor", "")
        if name != "years" and cursor and not cursor.isdigit():
            raise ValueError(_("Invalid request"))

        def num(key):
            v = q.get(key, "") or "0"
            if not v.isdigit() or len(v) > 6:
                raise ValueError(_("Invalid request"))
            return int(v)
        if name in ("albums", "artists", "tracks"):
            return await self.f_chart(name, num("genre"), cursor)
        if name == "years":
            return await self.f_years(q.get("tag", ""), num("from"), num("to"), cursor)
        fn = {"top_it": self.f_top_it, "new": self.f_new, "mine": self.f_mine, "similar": self.f_similar,
              "foryou": self.f_foryou, "missing": self.f_missing}.get(name)
        if not fn:
            raise KeyError(_("Not found"))
        if name in ("foryou", "missing", "mine"):
            return await self.filled(fn, cursor)
        return await fn(cursor)

    # -- one search over the library and the catalogue ----------------------------------------------
    async def search(self, q: str, kind: str, page: int) -> dict:
        q = " ".join(str(q or "").split())[:100]
        if len(q) < 2:
            raise ValueError(_("Type at least 2 characters"))
        if kind not in ("all", "artists", "albums", "songs"):
            raise ValueError(_("Invalid request"))
        out: dict = {"errors": {}}

        async def library():
            if not self.p.nav.configured:
                return
            try:
                lib = await self.p.nav.search(q, page)
            except SubsonicError as err:
                out["errors"]["library"] = str(err)
                return
            more = any(len(lib[k]) >= n for k, n in (("artists", 12), ("albums", 24), ("songs", 30))
                       if kind in ("all", k))
            out["library"] = {**lib, "next": page + 1 if more else None}

        async def part(k, path, mapper, decorate, ttl):
            async def fetch():
                d = await self.disc._dz(path, q=q, limit=SEARCH_PAGE, index=page * SEARCH_PAGE)
                return {"items": [mapper(x) for x in d.get("data") or [] if isinstance(x, dict) and x.get("id")],
                        "more": bool(d.get("next"))}
            try:
                got = await self.disc.cached(f"q:{path}:{q.lower()}:{page}", ttl, fetch)
            except (DiscoverError, aiohttp.ClientError, asyncio.TimeoutError) as err:
                out["errors"][k] = str(err)
                return
            out[k] = {"items": await decorate([dict(x) for x in got["items"]]),
                      "next": page + 1 if got["more"] and page < 40 else None}

        jobs = [library()]
        for k, path, mapper, decorate, ttl in (
                ("artists", "/search/artist", map_artist, self.mark_artists, 3 * 3600),
                ("albums", "/search/album", map_album, self.albums_out, 3 * 3600),
                ("songs", "/search/track", map_track, self.tracks_out, 600)):
            if kind in ("all", k):
                jobs.append(part(k, path, mapper, decorate, ttl))
        await asyncio.gather(*jobs)
        await self._fallback(q, kind, page, out)
        return out

    async def _fallback(self, q: str, kind: str, page: int, out: dict) -> None:
        """Deezer unreachable: MusicBrainz still knows artists and albums."""
        for k, call, decorate in (("artists", self.p.mb.search_artists, self.mark_artists),
                                  ("albums", self.p.mb.search_albums, self.albums_out)):
            if k in out["errors"] and kind in ("all", k) and page == 0:
                try:
                    out[k] = {"items": await decorate(await call(q)), "next": None, "musicbrainz": True}
                    del out["errors"][k]
                except MetaError as err:
                    out["errors"][k] = str(err)

    async def library_albums(self, q) -> dict:
        """Albums by decade or year from the library (getAlbumList2 byYear)."""
        try:
            first, last = int(q.get("from", "")), int(q.get("to", ""))
            offset = max(int(q.get("offset") or 0), 0)
        except ValueError:
            raise ValueError(_("Invalid request"))
        albums = await self.p._call(self.p.nav.album_list("byYear", 36, offset, years=(first, last)))
        return {"albums": albums}

    async def random_album(self) -> dict:
        got = await self.p._call(self.p.nav.album_list("random", 1))
        if not got:
            raise KeyError(_("No music yet"))
        return got[0]


def routes(plugin) -> list:
    def ex() -> Explorer:
        if getattr(plugin, "_explorer", None) is None:
            plugin._explorer = Explorer(plugin)
        return plugin._explorer

    def out(data):
        return web.json_response(data)

    async def feed(request):
        return out(await plugin._call(ex().feed(request.match_info["feed"], request.query)))

    async def search(request):
        q = request.query
        page = q.get("page", "0")
        if not page.isdigit() or len(page) > 3:
            raise ValueError(_("Invalid request"))
        return out(await ex().search(q.get("q", ""), q.get("kind", "all"), int(page)))

    async def facets(request):
        return out({"genres": [{"group": g, "tags": list(t)} for g, t in GENRES], "year": date.today().year})

    async def library(request):
        return out(await ex().library_albums(request.query))

    async def rnd(request):
        return out(await ex().random_album())

    return [web.get("/explore/feed/{feed}", feed), web.get("/explore/search", search),
            web.get("/explore/facets", facets), web.get("/explore/library", library), web.get("/explore/random", rnd)]
