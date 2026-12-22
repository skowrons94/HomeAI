"""Media center: discover (TMDB / Cinemeta), Italian-first torrent search,
Transmission downloads into the NAS library, favourites with notifications.

    [plugins.media]
    tmdb_api_key = ""                 # free at themoviedb.org; empty = Cinemeta
    language = "it-IT"
    languages = ["it", "en"]          # audio priority
    quality = "1080p"
    allow_4k = true
    max_movie_gb = 20
    max_episode_gb = 4
    movies_dir = "/mnt/nas/movies"
    series_dir = "/mnt/nas/series"
    download_dir = "/mnt/nas/downloads/incomplete"
    post_process = "move"             # move | copy | none
    seed_ratio = 0                    # with "copy": seed up to this ratio
    auto_download = false             # default for new favourites
    italian_grace_days = 3
    indexers = ["torrentio", "knaben", "apibay", "eztv", "yts", "ilcorsaronero", "1337x"]
    [plugins.media.transmission]
    enabled = true                    # false: never contact Transmission (e.g. a test/dev machine)
    url = "http://127.0.0.1:9091/transmission/rpc"
    [plugins.media.proxy]
    url = ""                          # socks5h://user:pass@host:1080 or http://host:3128
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import date

from aiohttp import web

from ...core import Plugin
from ...folders import folder_ok
from ...i18n import _
from . import explore
from .downloads import Downloads
from .files import file_response, hid
from .indexers import Indexers, Query, magnet
from .library import Library
from .metadata import Metadata
from .ranking import Profile, Want, parse, rank
from .subs_scan import Scanner
from .subtitles import Cand, Subtitles, Video
from .transmission import Transmission
from .watcher import Watcher

log = logging.getLogger("hub.media")


def _json(data, status=200):
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, default=str))


def _f(key, label, type_="text", **kw):
    return {"key": key, "label": label, "type": type_, **kw}


SCHEMA = [
    _f("tmdb_api_key", "TMDB API key", "password",
       help="Optional but recommended: Italian titles and posters. Empty = Cinemeta (English).",
       link={"url": "https://www.themoviedb.org/settings/api", "label": "Get a free TMDB key"}),
    _f("language", "Metadata language", default="it-IT", placeholder="it-IT",
       help="Language of titles and descriptions (TMDB code)."),
    _f("languages", "Audio languages", "list", default=["it", "en"],
       help="In priority order: Italian first, then English."),
    _f("quality", "Preferred quality", "select", default="1080p",
       options=["720p", "1080p", "2160p"]),
    _f("allow_4k", "Accept 4K", "bool", default=True, help="Also take 2160p releases."),
    _f("max_movie_gb", "Max movie size", "number", default=20, min=1, max=200, unit="GB"),
    _f("max_episode_gb", "Max episode size", "number", default=4, min=0.2, max=50, step=0.1,
       unit="GB"),
    _f("download_dir", "Download folder", "path", required=True,
       placeholder="/mnt/nas/downloads/incomplete",
       help="Where Transmission writes. Its user (debian-transmission) must be able to write there."),
    _f("movies_dir", "Movies library", "path", required=True, placeholder="/mnt/nas/movies",
       help="Finished movies are moved here. Use Storage & NAS to find it."),
    _f("series_dir", "Series library", "path", required=True, placeholder="/mnt/nas/series",
       help="Finished episodes go to Show/Season N/."),
    _f("post_process", "When a download finishes", "select", default="move",
       options=["move", "copy", "none"],
       help="move: into the library. copy: keep seeding the original. none: leave it."),
    _f("seed_ratio", "Seed ratio", "number", default=0, min=0, max=20, step=0.1,
       help="With 'copy': seed until this ratio."),
    _f("auto_download", "Auto-download favourites", "bool", default=False,
       help="Default for new favourites: fetch new episodes automatically."),
    _f("italian_grace_days", "Wait for Italian", "number", default=3, min=0, max=30, unit="days",
       help="Wait this long for an Italian release before taking English."),
    _f("indexers", "Indexers", "list", advanced=True,
       help="Empty = all: torrentio, knaben, apibay, eztv, yts, ilcorsaronero, 1337x."),
    _f("transmission.enabled", "Use Transmission", "bool", default=True,
       help="Off: this hub never contacts Transmission (no downloads, folder sync or polling). "
            "Useful on a second machine that shares the same Transmission."),
    _f("transmission.url", "Transmission RPC URL", advanced=True,
       default="http://127.0.0.1:9091/transmission/rpc"),
    _f("transmission.username", "Transmission user", advanced=True),
    _f("transmission.password", "Transmission password", "password", advanced=True),
    _f("subtitles.enabled", "Fetch subtitles", "bool", default=True,
       help="After an import without audio in your first language, find a subtitle online, "
            "check it and fix its timing."),
    _f("subtitles.opensubtitles_api_key", "OpenSubtitles API key", "password",
       help="Needed to fetch subtitles (or a SubDL key). Free: create a consumer on opensubtitles.com.",
       link={"url": "https://www.opensubtitles.com/en/consumers", "label": "Get a free API key"}),
    _f("subtitles.opensubtitles_username", "OpenSubtitles user", advanced=True,
       help="A free account raises the daily download limit."),
    _f("subtitles.opensubtitles_password", "OpenSubtitles password", "password", advanced=True),
    _f("subtitles.subdl_api_key", "SubDL API key", "password",
       link={"url": "https://subdl.com/panel/api", "label": "Get a free API key"}),
    _f("subtitles.scan_enabled", "Scan the library for subtitles", "bool", default=True,
       help="In the background, one video at a time: find Italian subtitles for films and episodes that "
            "have none (and no Italian audio), within the daily limit."),
    _f("subtitles.scan_series", "Scan series too", "bool", default=True),
    _f("subtitles.scan_per_day", "Videos per day", "number", default=12, min=0, max=200,
       help="The library scan stops for the day after this many searches (OpenSubtitles free allows about "
            "20 downloads a day; keep some for manual picks). 0 = no limit."),
    _f("subtitles.translator", "Preferred translator", "select", default="auto",
       options=["auto", "deepl", "claude"],
       help="Used to translate an English subtitle when no Italian one exists. Needs a DeepL or Anthropic key "
            "below; with none, translation is off."),
    _f("subtitles.scan_translate", "Translate during the scan", "bool", default=True,
       help="When the scan finds no Italian subtitle but an English one, translate it (uses your DeepL or "
            "Claude quota; counts toward the daily limit). A real Italian subtitle replaces it later."),
    _f("subtitles.deepl_api_key", "DeepL API key", "password",
       help="Free plan: 500,000 characters a month (about 8 films).",
       link={"url": "https://www.deepl.com/pro-api", "label": "Get a DeepL API key"}),
    _f("subtitles.anthropic_api_key", "Anthropic API key", "password",
       help="Pay as you go; a film costs a few cents with the default model.",
       link={"url": "https://console.anthropic.com/", "label": "Get an Anthropic API key"}),
    _f("subtitles.claude_model", "Claude model", default="claude-haiku-5-5", advanced=True,
       help="Model used to translate subtitles."),
    _f("proxy.url", "Proxy / VPN", advanced=True, placeholder="socks5h://user:pass@host:1080",
       help="For DNS-blocked trackers. socks5h resolves DNS on the proxy; http://host:3128 also works. "
            "Point it at your VPN's proxy."),
]


class MediaPlugin(Plugin):
    name = "media"
    title = "Media"
    description = "Movies and series: discover, search Italian-first, download, keep your library."
    icon = "film"
    schema = SCHEMA

    def __init__(self, hub, config):
        super().__init__(hub, config)
        c = config
        self.profile = Profile(
            languages=list(c.get("languages", ["it", "en"])),
            quality=int(str(c.get("quality", "1080p")).rstrip("pP") or 1080),
            allow_4k=bool(c.get("allow_4k", True)),
            max_movie_gb=float(c.get("max_movie_gb", 20)),
            max_episode_gb=float(c.get("max_episode_gb", 4)),
        )
        self.indexers = Indexers(c)
        self.metadata = Metadata(self, c)
        self.transmission = Transmission(c.get("transmission", {}))
        self.library = Library(self, c)
        self.downloads = Downloads(self, c)
        self.watcher = Watcher(self, c)
        self.subtitles = Subtitles(self, c)
        self.scanner = Scanner(self.subtitles, self, c)
        self._releases: dict[str, tuple[float, dict]] = {}  # hash -> release, for one-click

    async def start(self):
        await self.indexers.open()  # raises with a clear message if the proxy can't work
        await self.transmission.open()
        await self.subtitles.open()
        hub = self.hub
        if self.transmission.enabled:
            if self.config.get("download_dir"):
                hub.spawn(self._sync_download_dir(self.config["download_dir"]), "transmission dir")
            hub.every(10, self.downloads.poll, "transmission poll", initial_delay=3)
        hub.spawn(self.indexers.probe(), "indexer probe")
        hub.every(3600, self.indexers.probe, "indexer probe")
        hub.every(6 * 3600, self._scan, "library scan", initial_delay=5)
        hub.every(60, self._recover, "library recover", initial_delay=60)
        hub.every(15 * 60, self.watcher.tick, "watchlist", initial_delay=90)
        hub.every(300, self.subtitles.retry, "subtitle retry", initial_delay=300)
        hub.every(120, self.scanner.tick, "subtitle scan", initial_delay=240)

    async def _sync_download_dir(self, path: str):
        """Best effort: make Transmission's default download folder match our setting."""
        try:
            if await self.transmission.set_download_dir(path):
                self.log.info("Transmission download folder set to %s", path)
        except Exception as err:
            self.log.warning("could not set Transmission download folder to %s: %s", path, err)

    async def stop(self):
        await self.indexers.close()
        await self.transmission.close()
        await self.subtitles.close()

    async def _recover(self):
        """The NAS was off at the last scan: look again as soon as it answers, not hours later."""
        if self.library.problem and not self.library.scanning and await asyncio.to_thread(self.library.reachable):
            await self._scan()
            self.hub.publish("attention", None)

    async def _scan(self):
        await self.library.scan()
        await self.library.resolve_posters()

    def status(self):
        return {
            "metadata": self.metadata.provider,
            "tmdb": bool(self.metadata.key),
            "transmission": {"enabled": self.transmission.enabled, "ok": self.downloads.ok,
                             "error": self.downloads.error, "url": self.transmission.url},
            "proxy": _mask(self.indexers.proxy),
            "indexers": self.indexers.health,
            "library": self.library.stats(),
            "watchlist": len(self.watcher.keys()),
            "active_downloads": len(self.downloads.rows(True)),
            "subtitles": {**self.subtitles.status(), "scan": self.scanner.status()},
            "profile": {"languages": self.profile.languages, "quality": self.profile.quality,
                        "allow_4k": self.profile.allow_4k},
        }

    def attention(self):
        """Cheap: only cached state, no network."""
        out = []
        if not self.metadata.key:
            out.append({"id": "tmdb", "level": "info", "title": _("Add a free TMDB key"),
                        "detail": _("Italian titles and plots, upcoming releases and genres"),
                        "action": {"type": "settings", "plugin": "media"}})
        if self.downloads.ok is False:
            out.append({"id": "transmission", "level": "warning", "title": _("Downloads aren't working"),
                        "detail": self.downloads.error or _("Transmission is unreachable"),
                        "action": {"type": "settings", "plugin": "media"}})
        lib = self.library
        dirs = [("movies", lib.movies_dir), ("series", lib.series_dir)]
        unset = [n for n, d in dirs if not d]
        missing = [n for n, d in dirs if d and not folder_ok(d)]
        if getattr(lib, "problem", None) and not (unset or missing):  # found by the last scan (e.g. NAS share dropped)
            out.append({"id": "library", "level": "warning", "title": _("Media library not available"),
                        "detail": lib.problem,
                        "action": {"type": "settings",
                                   "plugin": "storage" if "storage" in getattr(self.hub, "plugins", {}) else "media"}})
        elif unset or missing:
            names = {"movies": _("movies"), "series": _("series")}
            detail = (_("{what} folder not found - is the NAS mounted?",
                        what=_(" and ").join(names[n] for n in missing)) if missing
                      else _("{what} folder not set", what=_(" and ").join(names[n] for n in unset)))
            storage = "storage" in getattr(self.hub, "plugins", {})
            out.append({"id": "library", "level": "warning", "title": _("Media library not available"),
                        "detail": detail,
                        "action": {"type": "settings", "plugin": "storage" if missing and storage else "media"}})
        return out

    # -- core operations ---------------------------------------------------------------

    def _flag(self, items: list[dict]) -> list[dict]:
        wl = self.watcher.keys()
        for i in items:
            self.library.flag(i)
            i["favourite"] = f"{i['type']}:{i['id']}" in wl
        return items

    async def find_releases(self, item: dict, season=None, episode=None, show_all=False) -> dict:
        titles = item.get("titles") or [item["title"], item.get("original_title")]
        q = Query(titles=[t for t in titles if t], type=item["type"], year=item.get("year"),
                  imdb_id=item.get("imdb_id"), season=season, episode=episode)
        want = Want(titles=q.titles, year=item.get("year") if item["type"] == "movie" else None,
                    type=item["type"], season=season, episode=episode,
                    original_language=item.get("original_language") or "en")
        (releases, stats), (extra, extra_stats) = await asyncio.gather(self.indexers.search(q),
                                                                       self._tracker_releases(q))
        seen = {r["hash"] for r in releases}
        releases += [r for r in extra if r["hash"] not in seen]
        stats.update(extra_stats)
        profile = self.profile
        if show_all:
            profile = Profile(**{**profile.__dict__, "show_all": True})
        ranked = rank(releases, want, profile)
        now = time.time()
        self._releases = {h: v for h, v in self._releases.items() if v[0] > now - 3600}
        for r in ranked:
            r["magnet"] = magnet(r["hash"], r["name"])
            if season is not None and episode is None:
                r["file_idx"] = None  # whole season: take the full pack
            self._releases[r["hash"]] = (now, r)
        best = next((r for r in ranked if not r["rejected"]), None)
        return {"releases": ranked[:120], "stats": stats, "best": best}

    async def _tracker_releases(self, q: Query) -> tuple[list[dict], dict]:
        """Also ask the user's own trackers (Torznab: Jackett, Prowlarr…) added in Torrents →
        Trackers. The Media sites there are the ones searched above, so they are skipped."""
        t = self.hub.plugins.get("torrents")
        if t is None or not getattr(t, "engine", None):
            return [], {}
        ids = sorted(i for i in t.enabled_ids() if getattr(t.engine.providers.get(i), "kind", None) == "torznab")
        if not ids:
            return [], {}
        try:
            merged, statuses, _more = await t.engine.search(t.session, q.text(q.titles[0]), 1, 50, ids)
        except Exception as err:
            log.warning("tracker search: %s", err)
            return [], {}
        rels = [{"name": r.title, "hash": r.hash.lower(), "size": r.size or 0, "seeders": r.seeders or 0,
                 "leechers": r.leechers or 0, "source": r.source}
                for r in merged if r.hash and len(r.hash) == 40]   # media needs an infohash (magnet)
        stats = {st["name"]: ({"count": st.get("count", 0)} if st.get("ok") else {"error": st.get("error")})
                 for st in statuses}
        return rels, stats

    # -- routes ----------------------------------------------------------------------------

    def routes(self):
        return [
            web.get("/status", lambda r: _json(self.status())),
            web.get("/discover", self.r_discover),
            web.get("/search", self.r_search),
            web.get("/genres", self.r_genres),
            web.get("/genres/images", self.r_genre_images),
            web.get("/discover/genre", self.r_discover_genre),
            web.get("/discover/section", self.r_discover_section),
            web.get("/details/{type}/{id}", self.r_details),
            web.get("/episodes/{type}/{id}/{season}", self.r_episodes),
            web.get("/releases/{type}/{id}", self.r_releases),
            web.post("/download", self.r_download),
            web.get("/watchlist", self.r_watchlist),
            web.post("/watchlist", self.r_watch_add),
            web.patch("/watchlist/{key}", self.r_watch_patch),
            web.delete("/watchlist/{key}", self.r_watch_del),
            web.post("/watchlist/{key}/check", self.r_watch_check),
            web.get("/downloads", lambda r: _json(self.downloads.rows())),
            web.get("/downloads/{hash}/info", self.r_dl_info),
            web.post("/downloads/{hash}/{action}", self.r_dl_action),
            web.get("/library", self.r_library),
            web.get("/library/file/{id}", self.r_lib_file),
            web.get("/library/file/{id}/info", self.r_lib_file_info),
            web.get("/library/file/{id}/subtitle/{n}", self.r_lib_file),
            web.post("/library/file/{id}/delete", self.r_lib_delete),
            web.get("/subtitles", self.r_subs_get),
            web.post("/subtitles", self.r_subs_post),
            web.get("/subtitles/list", self.r_subs_list),
            web.get("/subtitles/progress", self.r_subs_progress),
            web.post("/subtitles/auto", self.r_subs_auto),
            web.post("/subtitles/search", self.r_subs_search),
            web.post("/subtitles/pick", self.r_subs_pick),
            web.post("/subtitles/adapt", self.r_subs_adapt),
            web.post("/subtitles/translate", self.r_subs_translate),
            web.get("/subtitles/scan", self.r_subs_scan),
            web.post("/subtitles/scan", self.r_subs_scan),
            web.post("/library/scan", self.r_scan),
            web.get("/indexers", lambda r: _json(self._indexer_info())),
            web.post("/indexers/test", self.r_indexers_test),
            *explore.routes(self),
        ]

    async def r_discover(self, request):
        sections = await self.metadata.sections()
        for s in sections:
            self._flag(s["items"])
        return _json({"provider": self.metadata.provider, "sections": sections})

    async def r_genres(self, request):
        t = _kind(request)
        return _json({"type": t, "provider": self.metadata.provider,
                      "genres": await self.metadata.genres(t)})

    async def r_genre_images(self, request):
        return _json({"images": await self.metadata.genre_images(_kind(request))})

    async def r_discover_genre(self, request):
        t = _kind(request)
        q = request.query
        genre = q.get("genre", "")
        if not genre:
            return _json({"error": _("genre required")}, 400)
        try:
            page = max(1, min(int(q.get("page", 1)), 500))
        except ValueError:
            page = 1
        res = await self.metadata.discover(t, genre, page, q.get("sort", "popular"), q.get("year", ""))
        self._flag(res["items"])
        return _json({"type": t, "genre": genre, **res})

    async def r_discover_section(self, request):
        q = request.query
        try:
            page = max(1, min(int(q.get("page", 1)), 500))
        except ValueError:
            page = 1
        try:
            res = await self.metadata.section_page(q.get("key", ""), page)
        except KeyError:
            return _json({"error": _("unknown list")}, 404)
        self._flag(res["items"])
        return _json(res)

    async def r_search(self, request):
        q = request.query.get("q", "").strip()
        try:
            page = max(1, min(int(request.query.get("page", 1)), 500))
        except ValueError:
            page = 1
        return _json(self._flag(await self.metadata.search(q, page)) if q else [])

    async def r_details(self, request):
        t, id_ = request.match_info["type"], request.match_info["id"]
        item = await self.metadata.details(t, id_)
        self._flag([item])
        self._flag(item.get("similar") or [])
        key = f"{t}:{item['id']}"
        item["watch"] = self.watcher.get(key)
        item["downloads"] = self.downloads.active_for(key)
        if t == "movie":
            m = self.library.find_movie(item.get("titles") or [item["title"]], item.get("year"))
            item["library_path"] = m["path"] if m else None
            item["library_file"] = (await asyncio.to_thread(self.library.file_info, "m", m["path"])
                                    if m else None)
        if t == "series":
            show = self.library.find_show(item.get("titles") or [item["title"]], item.get("year"))
            item["library_path"] = show["path"] if show else None
            have = self.library.episodes(show)
            for s in item.get("seasons", []):
                s["in_library"] = sum(1 for (sn, _) in have if sn == s["season"])
        return _json(item)

    async def r_episodes(self, request):
        t, id_ = request.match_info["type"], request.match_info["id"]
        season = int(request.match_info["season"])
        item = await self.metadata.details(t, id_)
        eps = await self.metadata.episodes(t, item["id"], season)
        show = self.library.find_show(item.get("titles") or [item["title"]], item.get("year"))
        have = self.library.episodes(show)
        paths = self.library.episode_paths(show, season)
        busy = {(d["season"], d["episode"]): d for d in self.downloads.active_for(f"{t}:{item['id']}")}
        today = date.today().isoformat()
        for e in eps:
            e["aired"] = bool(e.get("air_date") and e["air_date"] <= today)
            e["in_library"] = (season, e["episode"]) in have
            e["file_id"] = f"e-{hid(paths[e['episode']])}" if e["episode"] in paths else None
            d = busy.get((season, e["episode"])) or busy.get((season, None))
            e["downloading"] = {"progress": d["progress"], "state": d["state"]} if d else None
        return _json(eps)

    async def r_releases(self, request):
        t, id_ = request.match_info["type"], request.match_info["id"]
        q = request.query
        item = await self.metadata.details(t, id_)
        season = int(q["season"]) if q.get("season") else None
        episode = int(q["episode"]) if q.get("episode") else None
        res = await self.find_releases(item, season, episode, show_all=q.get("all") == "1")
        return _json(res)

    async def r_download(self, request):
        body = await request.json()
        item = await self.metadata.details(body["type"], body["id"])
        season, episode = body.get("season"), body.get("episode")
        rel = self._releases.get((body.get("hash") or "").lower(), (0, None))[1]
        if rel is None:
            if body.get("hash"):
                raise ValueError(_("release expired - search again"))
            res = await self.find_releases(item, season, episode)
            rel = res["best"]
            if rel is None:
                return _json({"error": _("no acceptable release found")}, 404)
        result = await self.downloads.add(item, rel, season, episode)
        return _json({"ok": True, **result, "release": rel})

    async def accept_download(self, result: dict, guess: dict) -> dict:
        """A release picked in the general Torrents search: ``guess`` names the TMDB/IMDb item
        ({type, id, season?, episode?}); the usual import files it under movies/ or series/."""
        if guess.get("type") not in ("movie", "series") or not guess.get("id"):
            raise ValueError(_("Pick the film or series first"))
        item = await self.metadata.details(guess["type"], str(guess["id"]))
        p = parse(result.get("title") or "")
        season = guess.get("season", p.season) if item["type"] == "series" else None
        episode = guess.get("episode", p.episode) if item["type"] == "series" else None
        quality = " ".join(x for x in [f"{p.resolution}p" if p.resolution else "", p.source or ""] if x)
        release = {"name": result.get("title") or item["title"], "magnet": result.get("magnet") or result.get("url"),
                   "hash": (result.get("hash") or "").lower(), "size": result.get("size"), "quality": quality,
                   "pack": item["type"] == "series" and episode is None, "file_idx": None,
                   "language": None, "audio": sorted(p.audio)}
        if not release["magnet"] and not release["hash"]:
            raise ValueError(_("Give a magnet link or a torrent URL"))
        return await self.downloads.add(item, release, season, episode)

    async def r_watchlist(self, request):
        return _json(self.watcher.items())

    async def r_watch_add(self, request):
        b = await request.json()
        return _json(await self.watcher.add(b["type"], b["id"], b.get("auto_download")))

    async def r_watch_patch(self, request):
        b = await request.json()
        return _json(self.watcher.update(request.match_info["key"], **b))

    async def r_watch_del(self, request):
        self.watcher.remove(request.match_info["key"])
        return _json({"ok": True})

    async def r_watch_check(self, request):
        await self.watcher.check(request.match_info["key"])
        return _json(self.watcher.get(request.match_info["key"]))

    async def r_dl_action(self, request):
        await self.downloads.action(request.match_info["hash"], request.match_info["action"])
        return _json({"ok": True})

    async def r_library(self, request):
        kind = "series" if request.query.get("kind") == "series" else "movies"
        genre = request.query.get("genre", "")
        everything = self.library.browse(kind)
        items = [i for i in everything if not genre or genre in i["genres"]]
        needle = request.query.get("q", "").strip().lower()
        if needle:
            items = [i for i in items if needle in (i["title"] or "").lower()]
        sort = request.query.get("sort", "recent")
        if sort == "title":
            items.sort(key=lambda i: (i["title"] or "").lower())
        elif sort == "year":
            items.sort(key=lambda i: i.get("year") or 0, reverse=True)
        elif sort == "size":
            items.sort(key=lambda i: i.get("size") or 0, reverse=True)
        return _json({"stats": self.library.stats(), "items": items,
                      "genres": await self._library_genres(kind, everything)})

    async def _library_genres(self, kind: str, items: list[dict]) -> list[dict]:
        """Genres present in the library (with counts) for the 'In libreria' filter."""
        count: dict[str, int] = {}
        for i in items:
            for g in i["genres"]:
                count[g] = count.get(g, 0) + 1
        if not count:
            return []
        try:
            names = {g["id"]: g["name"] for g in await self.metadata.genres(
                "movie" if kind == "movies" else "series")}
        except Exception:
            return []
        return sorted(({"id": g, "name": names[g], "count": n} for g, n in count.items() if g in names),
                      key=lambda g: g["name"])

    async def r_lib_file(self, request):
        """Download a library video (or one of its subtitles): Range + sendfile, nothing read into memory.
        The id comes from the library index; the path is re-checked against the library roots."""
        sub = request.match_info.get("n")
        try:
            path, name = await asyncio.to_thread(
                self.library.resolve, request.match_info["id"], int(sub) if sub is not None else None)
        except PermissionError as err:
            raise web.HTTPForbidden(text=str(err))
        except FileNotFoundError as err:
            raise web.HTTPNotFound(text=str(err))
        except KeyError as err:
            raise web.HTTPNotFound(text=str(err).strip("'\""))
        return file_response(path, name)

    async def r_lib_file_info(self, request):
        kind, entry = self.library.entry(request.match_info["id"])
        info = await asyncio.to_thread(self.library.file_info, kind, entry)
        if not info:
            return _json({"error": _("The file is no longer there")}, 404)
        return _json(info)

    async def r_lib_delete(self, request):
        body = await request.json() if request.can_read_body else {}
        if not body.get("confirm"):
            return _json({"error": _("Confirmation required")}, 400)
        try:
            res = await asyncio.to_thread(self.library.delete_entry, request.match_info["id"])
        except PermissionError as err:
            return _json({"error": str(err)}, 403)
        except FileNotFoundError as err:
            return _json({"error": str(err)}, 404)
        await self.library.scan()
        return _json({"ok": True, **res})

    async def r_dl_info(self, request):
        return _json(await self.downloads.info(request.match_info["hash"]))

    async def r_scan(self, request):
        stats = await self.library.scan()
        self.hub.spawn(self.library.resolve_posters(), "posters")
        return _json(stats)

    async def r_subs_get(self, request):
        path = request.query.get("path", "")
        subs = self.subtitles
        if not await asyncio.to_thread(subs.allowed, path):
            return _json({"error": _("path is outside the library")}, 400)
        states = [subs.view(p) or {"path": p, "status": "none"} for p in await asyncio.to_thread(subs.videos_in, path)]
        return _json({"language": subs.lang, "states": states})

    async def r_subs_post(self, request):
        b = await request.json()
        path, subs = b.get("path", ""), self.subtitles
        if not await asyncio.to_thread(subs.allowed, path):
            return _json({"error": _("path is outside the library")}, 400)
        if not subs.enabled:
            return _json({"error": _("subtitles are disabled in settings")}, 400)
        videos = await asyncio.to_thread(subs.videos_in, path)
        if len(videos) > 3:  # a whole show would burn the daily download quota at once
            return _json({"error": _("pick a single movie or episode")}, 400)
        for p in videos:
            pr = parse(os.path.basename(p))
            subs.spawn(Video(p, title=b.get("title") or pr.head or "", year=b.get("year") or pr.year,
                             imdb_id=b.get("imdb_id") or "", season=pr.season, episode=pr.episode,
                             release=os.path.splitext(os.path.basename(p))[0]), manual=True)
        return _json({"started": len(videos)})

    # -- manual subtitle tools (movie page / episode sheet) ----------------------------------

    async def _sub_video(self, fid: str, meta: dict | None = None) -> Video:
        """A Video for a library file id (movie ``m-…`` or episode ``e-…``)."""
        meta = meta or {}
        try:
            kind, entry = await asyncio.to_thread(self.library.entry, fid)
            path = await asyncio.to_thread(self.library._video, kind, entry)
        except KeyError as err:
            raise web.HTTPNotFound(text=str(err).strip("'\""))
        except (OSError, FileNotFoundError) as err:
            raise web.HTTPNotFound(text=str(err))
        if not await asyncio.to_thread(self.subtitles.allowed, path):
            raise web.HTTPForbidden(text=_("path is outside the library"))
        pr = parse(os.path.basename(path))
        return Video(path, title=meta.get("title") or pr.head or "", year=meta.get("year") or pr.year,
                     imdb_id=meta.get("imdb_id") or "", season=pr.season, episode=pr.episode,
                     release=os.path.splitext(os.path.basename(path))[0])

    async def _sub_call(self, request, fn, post=True):
        """Common shell: body -> Video -> fn(video, body); errors become {"error"} with a 4xx."""
        try:
            b = (await request.json()) if post else dict(request.query)
            if not self.subtitles.enabled:
                return _json({"error": _("subtitles are disabled in settings")}, 400)
            v = await self._sub_video(b.get("file", ""), b)
            return _json(await fn(v, b))
        except web.HTTPException as err:
            return _json({"error": err.text or err.reason}, err.status)
        except (ValueError, RuntimeError, FileNotFoundError) as err:
            return _json({"error": str(err)}, 400)
        except Exception as err:
            log.warning("subtitle request failed: %s", err)
            return _json({"error": str(err) or type(err).__name__}, 500)

    async def r_subs_list(self, request):
        return await self._sub_call(request, lambda v, b: self.subtitles.listing(v), post=False)

    async def r_subs_progress(self, request):
        """Light enough to ask every second: {busy, state} of one video, nothing read from disk."""
        async def go(v, _b):
            return {"busy": v.path in self.subtitles._running, "state": self.subtitles.view(v.path) or {}}
        return await self._sub_call(request, go, post=False)

    async def r_subs_auto(self, request):
        """The one button: find, check and save a subtitle in the first language."""
        async def go(v, _b):
            self.subtitles.spawn(v, manual=True)
            return {"started": True}
        return await self._sub_call(request, go)

    async def r_subs_search(self, request):
        return await self._sub_call(request, lambda v, b: self.subtitles.search_online(v, b.get("langs")))

    async def r_subs_pick(self, request):
        async def go(v, b):
            if b.get("provider") not in self.subtitles.providers.configured() or not b.get("id"):
                raise ValueError(_("unknown subtitle"))
            c = Cand(b["provider"], str(b["id"]), release=b.get("release") or "", lang=b.get("lang") or "",
                     hash_match=bool(b.get("hash_match")))
            self.subtitles.start_job(v, "pick", lambda _p: self.subtitles.do_pick(
                v, c, b.get("lang") or None, bool(b.get("force"))))
            return {"started": True}
        return await self._sub_call(request, go)

    async def r_subs_adapt(self, request):
        async def go(v, b):
            subs, mode = self.subtitles, b.get("mode") or "auto"
            if mode == "auto":
                subs.start_job(v, "adapt", lambda _p: subs.do_adapt_auto(v, b.get("name", "")))
                return {"started": True}
            if mode == "restore":
                return await subs.restore(v, b.get("name", ""))
            return await subs.adjust(v, b.get("name", ""), float(b.get("offset") or 0),
                                     float(b.get("scale") or 1), bool(b.get("save")))
        return await self._sub_call(request, go)

    async def r_subs_translate(self, request):
        async def go(v, b):
            subs = self.subtitles
            if not subs.translator_names():
                raise ValueError(_("no translation service is set up (DeepL or Claude key in Settings → Media)"))
            src = b.get("source") if isinstance(b.get("source"), dict) else None
            if b.get("dry"):
                return await subs.estimate(v, src)
            subs.start_job(v, "translate", lambda p: subs.do_translate(
                v, b.get("provider") or None, src, p, replace_real=False))
            return {"started": True}
        return await self._sub_call(request, go)

    async def r_subs_scan(self, request):
        sc = self.scanner
        if request.method == "POST":
            b = await request.json()
            if "paused" in b:
                sc.set_paused(bool(b["paused"]))
            if b.get("run"):
                self.hub.spawn(sc.tick(), "subtitle scan")
        await sc.refresh()
        return _json(sc.status())

    def _indexer_info(self):
        return {"proxy": _mask(self.indexers.proxy), "enabled": self.indexers.enabled,
                "health": self.indexers.health, "error": self.indexers.error}

    async def r_indexers_test(self, request):
        await self.indexers.probe()
        return _json(self._indexer_info())


def _kind(request) -> str:
    t = request.query.get("type", "movie")
    return "series" if t in ("series", "tv") else "movie"


def _mask(url: str) -> str:
    """socks5h://user:secret@host:1080 -> socks5h://user:•••@host:1080"""
    if "@" in url and ":" in url.split("@")[0].split("//")[-1]:
        scheme, rest = url.split("//", 1)
        cred, host = rest.split("@", 1)
        return f"{scheme}//{cred.split(':')[0]}:•••@{host}"
    return url


PLUGIN = MediaPlugin
