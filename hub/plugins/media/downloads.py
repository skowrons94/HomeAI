"""Downloads the hub started: Transmission progress, then import into the library.

post_process:
  move  remove the torrent (keeping data), move files into the library, clean up
        the leftover folder - only ever inside download_dir
  copy  copy into the library, keep seeding until seed_ratio, then let
        Transmission delete its own data
  none  leave files where Transmission put them
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from .files import (NET_ERRNOS, SUB_EXT, VIDEO_EXT, check_deletable, delete_paths, delete_video_with_subs,
                    inside, is_sample, root_problem, tree_size)
from .ranking import absolute_episode, parse
from .transmission import TransmissionError
from ...i18n import _

log = logging.getLogger("hub.media.downloads")

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_downloads (
    hash TEXT PRIMARY KEY, name TEXT, key TEXT, type TEXT, title TEXT, year INTEGER,
    season INTEGER, episode INTEGER, file_idx INTEGER, quality TEXT, size INTEGER,
    added REAL, state TEXT, progress REAL DEFAULT 0, rate INTEGER DEFAULT 0, eta INTEGER,
    target TEXT, error TEXT, data TEXT);
"""
ACTIVE = ("queued", "downloading", "paused", "completed", "seeding")
SEASON_FOLDER = re.compile(r"(?:season|stagione|serie|^s)[ ._]*0*(\d{1,2})$", re.I)


class LibraryUnavailable(RuntimeError):
    """The library folder can't take files now (NAS not mounted): wait, don't fail."""


def safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|]+', " ", s or "").strip(" .")
    return re.sub(r"\s{2,}", " ", s)[:180] or "Untitled"


def copy_file(src: str, dst: str) -> None:
    """Copy safely onto network shares: write ``dst.part`` and rename it, so a
    half-copied file never looks complete. Timestamps/permissions are copied
    when allowed - SMB/NFS mounts often refuse them (EPERM), which is fine."""
    tmp = dst + ".part"
    try:
        shutil.copyfile(src, tmp)
        if os.path.getsize(tmp) != os.path.getsize(src):
            raise OSError(f"incomplete copy of {src}")
        try:
            shutil.copystat(src, tmp)
        except OSError:
            pass
        os.replace(tmp, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def _is_within(path: str, root: str) -> bool:
    try:
        return bool(root) and Path(path).resolve().is_relative_to(Path(root).resolve())
    except OSError:
        return False


LANG3 = {"ita": "it", "eng": "en", "spa": "es", "fre": "fr", "fra": "fr", "ger": "de", "deu": "de",
         "por": "pt", "rus": "ru", "pol": "pl", "dut": "nl", "nld": "nl", "jpn": "ja", "kor": "ko",
         "italian": "it", "italiano": "it", "english": "en"}
SUB_TAGS = {"forced", "hi", "sdh", "cc"}


def _sub_suffix(name: str) -> str:
    """Keep language tags of subtitles: Movie.it.forced.srt -> '.it.forced'"""
    keep = []
    for part in Path(name).stem.lower().replace("_", ".").split(".")[-3:]:
        part = LANG3.get(part, part)
        if part in SUB_TAGS or (len(part) == 2 and part.isalpha()):
            keep.append(part)
    return "".join("." + p for p in keep)


def _complete(t: dict, i: int, f: dict) -> bool:
    """False for a file Transmission was told not to download and therefore doesn't have whole."""
    wanted = t.get("wanted")
    if not wanted or i >= len(wanted) or wanted[i]:
        return True
    return f.get("bytesCompleted", 0) >= f["length"]


def _belongs(sub_path: str, video_stem: str) -> bool:
    """"Ep.srt", "Ep.it.srt", "Ep_eng.srt" or "Subs/Ep/2_Italian.srt" - not a longer episode number."""
    p = Path(sub_path)
    if p.parent.name == video_stem:
        return True
    rest = p.name[len(video_stem):]
    return p.name.startswith(video_stem) and bool(rest) and rest[0] in "._- [("


def _unique_dests(plan: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Two subtitles mapping to the same name get .2, .3 ..."""
    seen, out = set(), []
    for src, dst in plan:
        stem, ext, n = dst[: -len(Path(dst).suffix)], Path(dst).suffix, 1
        while dst in seen:
            n += 1
            dst = f"{stem}.{n}{ext}"
        seen.add(dst)
        out.append((src, dst))
    return out


class Downloads:
    def __init__(self, plugin, cfg: dict):
        self.plugin = plugin
        self.hub = plugin.hub
        self.store = plugin.hub.store
        self.tr = plugin.transmission
        self.download_dir = cfg.get("download_dir", "")
        self.movies_dir = cfg.get("movies_dir", "")
        self.series_dir = cfg.get("series_dir", "")
        self.post_process = cfg.get("post_process", "move")
        self.seed_ratio = float(cfg.get("seed_ratio", 0))
        self.store.db.executescript(SCHEMA)
        self.ok: bool | None = None
        self.error: str | None = None
        self._importing: set[str] = set()
        self._transfer_lock = asyncio.Lock()  # one copy at a time: two would share a .part name
        self._failures = 0  # consecutive polls without an answer from Transmission
        self._lib_warned = False
        self._lib_retry_at = 0.0  # no import attempts before this while the library is unreachable

    # -- queries ---------------------------------------------------------------------

    def rows(self, active_only=False) -> list[dict]:
        sql = "SELECT * FROM media_downloads"
        if active_only:
            sql += f" WHERE state IN ({','.join('?' * len(ACTIVE))})"
        rows = self.store.query(sql + " ORDER BY added DESC LIMIT 200",
                                ACTIVE if active_only else ())
        for r in rows:
            r["data"] = json.loads(r["data"] or "{}")
        return rows

    def row(self, hash_: str) -> dict | None:
        rows = self.store.query("SELECT * FROM media_downloads WHERE hash=?", (hash_,))
        for r in rows:
            r["data"] = json.loads(r["data"] or "{}")
        return rows[0] if rows else None

    def imported_for(self, key: str) -> list[dict]:
        """Finished downloads of an item whose files are still where the import left them."""
        return [r for r in self.rows() if r["key"] == key and r["state"] in ("imported", "seeding")
                and self._library_targets(r)]

    def active_for(self, key: str) -> list[dict]:
        return [r for r in self.rows(True) if r["key"] == key]

    def _update(self, hash_: str, **fields):
        sets = ", ".join(f"{k}=?" for k in fields)
        self.store.execute(f"UPDATE media_downloads SET {sets} WHERE hash=?",
                           (*fields.values(), hash_))

    def _publish(self):
        self.hub.publish("media", {"kind": "downloads", "items": self.rows()[:50]})

    # -- add ---------------------------------------------------------------------------

    async def add(self, item: dict, release: dict, season=None, episode=None) -> dict:
        from .indexers import magnet

        if release.get("pack") and episode is not None and release.get("file_idx") is None:
            episode = None  # it's a pack: we'll import every episode in it
        link = release.get("magnet") or magnet(release["hash"], release["name"])
        if link.startswith(("http://", "https://")):
            # fetch .torrent files ourselves (through the indexer proxy if any)
            async with self.plugin.indexers._get(link) as r:
                r.raise_for_status()
                res = await self.tr.add(download_dir=self.download_dir or None,
                                        torrent=await r.read())
        else:
            try:
                res = await self.tr.add(link, self.download_dir or None)
            except TransmissionError:
                # a slow Transmission may have taken it anyway: without a row it would never be imported
                h = (release.get("hash") or "").lower()
                if not h or not await self.tr.torrents([h]):
                    raise
                res = {"hash": h}
        h = res["hash"] or release["hash"]
        key = f"{item['type']}:{item['id']}"
        data = {"poster": item.get("poster"), "id": item["id"],
                "titles": item.get("titles"), "language": release.get("language"),
                "audio": release.get("audio"), "imdb_id": item.get("imdb_id")}
        file_idx = release.get("file_idx")
        old = self.row(h)
        if old and old["state"] in ("queued", "downloading", "paused", "completed"):
            # a second episode of the same pack: add it to the first, don't replace it
            if h in self._importing:
                raise ValueError(_("already importing"))
            had = old["data"].get("idxs") or ([old["file_idx"]] if old["file_idx"] is not None else None)
            if had is None or file_idx is None:  # one of the two is the whole pack
                if had is not None or file_idx is not None:
                    data["all_files"] = True
                file_idx = episode = None
            elif set(had) != {file_idx}:
                data["idxs"] = sorted({*had, file_idx})
                file_idx, episode = data["idxs"][0], None
                season = season if season == old["season"] else None
        self.store.delete(f"media.import.{h}")
        self.store.execute(
            "INSERT OR REPLACE INTO media_downloads (hash, name, key, type, title, year, season, "
            "episode, file_idx, quality, size, added, state, data) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (h, release["name"], key, item["type"], item["title"], item.get("year"),
             season, episode, file_idx, release.get("quality"),
             release.get("size"), time.time(), "queued", json.dumps(data)))
        log.info("download added: %s (%s)", release["name"], h)
        self._publish()
        return {"hash": h, "name": release["name"]}

    def failed_hashes(self) -> set[str]:
        return {r["hash"].lower() for r in self.store.query(
            "SELECT hash FROM media_downloads WHERE state='failed'") if r["hash"]}

    # -- polling -------------------------------------------------------------------------

    async def poll(self) -> None:
        rows = {r["hash"]: r for r in self.rows(True)}
        try:
            ts = {t["hash"]: t for t in await self.tr.torrents(list(rows), files=True)} if rows else {}
            if not rows:
                await self.tr.session()
        except TransmissionError as err:
            self._failures += 1
            if self._failures == 1:
                log.warning("transmission poll: %s", err)
            # one slow answer (a Pi busy copying) is not "downloads aren't working"
            if self.ok is None or self._failures >= 3:
                self.ok, self.error = False, str(err)
            return
        if self._failures:
            log.info("transmission answers again after %d failed poll(s)", self._failures)
        self._failures = 0
        self.ok, self.error = True, None
        changed = False
        for h, row in rows.items():
            try:
                changed = await self._poll_one(h, row, ts.get(h)) or changed
            except TransmissionError as err:  # tried again at the next poll
                log.warning("transmission: %s: %s", row["name"], err)
        if changed:
            self._publish()

    async def _poll_one(self, h: str, row: dict, t: dict | None) -> bool:
        changed = False
        if t is None:
            saved = self.store.get(f"media.import.{h}") if row["state"] == "completed" else None
            if h in self._importing:
                pass
            elif saved:  # moved out of Transmission, import pending
                if time.time() >= self._lib_retry_at:
                    self._importing.add(h)
                    self.hub.spawn(self._import(h, saved), f"import {row['name']}")
            elif row["state"] == "seeding":  # removed from Transmission by hand: the copy is in the library
                self._update(h, state="imported")
                changed = True
            elif row["state"] in ("queued", "downloading", "paused", "completed"):
                self._update(h, state="removed", error="removed from Transmission")
                changed = True
            return changed
        # episodes out of a season pack: fetch only those files
        wanted = row["data"].get("idxs") or row["file_idx"]
        if (wanted is not None or row["data"].get("all_files")) and t.get("files") \
                and not row["data"].get("files_set"):
            await self.tr.only_file(h, wanted, len(t["files"]))
            row["data"]["files_set"] = True
            self._update(h, data=json.dumps(row["data"]))
            return True  # this answer predates the selection: judge "done" next time
        done = t["percentDone"] >= 1 and t["leftUntilDone"] == 0 and t["metadataPercentComplete"] >= 1
        fields = {"progress": round(t["percentDone"], 4), "rate": t["rateDownload"],
                  "eta": t["eta"], "size": t["sizeWhenDone"] or row["size"],
                  }
        if row["state"] in ("queued", "downloading", "paused"):  # keep an import's own error
            fields["error"] = t["errorString"] or None
            fields["state"] = "completed" if done else (
                "downloading" if t["status"] != 0 else "paused")
        if any(row.get(k) != v for k, v in fields.items()):
            self._update(h, **fields)
            changed = True
        # "completed" too: an import that waited for the library, or one a restart interrupted
        if done and row["state"] in ("queued", "downloading", "paused", "completed") \
                and h not in self._importing and time.time() >= self._lib_retry_at:
            self._importing.add(h)
            self.hub.spawn(self._import(h, t), f"import {row['name']}")
        if row["state"] == "seeding" and (t["uploadRatio"] >= self.seed_ratio or t["isFinished"]):
            if await self._remove_torrent(h, delete_data=not row["data"].get("left")) is not False:
                self._update(h, state="imported")
                changed = True
        return changed

    # -- import -------------------------------------------------------------------------

    async def _import(self, h: str, t: dict) -> None:
        row = self.row(h)
        try:
            if row is None:
                return
            try:
                targets = await self._do_import(row, t)
            except LibraryUnavailable as err:
                # nothing is lost; poll() tries again while the row stays "completed"
                log.warning("import of %s waits: %s", row["name"], err)
                self._lib_retry_at = time.time() + 120
                self._update(h, state="completed", error=_("waiting for the library: {err}", err=err))
                if not self._lib_warned:
                    self._lib_warned = True
                    await self.hub.notify.send(_("Library not reachable"),
                                               _("{err}. The download will be imported when it's back.", err=err),
                                               tag="warning")
                return
            except TransmissionError as err:  # it wouldn't let go of the files: don't move them yet
                log.warning("import of %s waits: %s", row["name"], err)
                self._lib_retry_at = time.time() + 60
                self._update(h, state="completed", error=str(err))
                return
            except Exception as err:
                log.exception("import of %s failed", row["name"])
                self._update(h, state="failed", error=_("import: {err}", err=err))
                await self.hub.notify.send(_("Import failed: {what}", what=row["title"]), str(err), tag="warning")
                return
            state = "seeding" if self.post_process == "copy" and self.seed_ratio > 0 else "imported"
            if self.post_process == "copy" and state == "imported":
                if await self._remove_torrent(h, delete_data=not row["data"].get("left")) is False:
                    state = "seeding"  # poll() removes it later
            row["data"]["targets"] = targets
            left = row["data"].get("left")
            self._update(h, state=state, target=targets[0] if targets else None,
                         error=_("{n} video file(s) not imported: still in the download folder", n=left)
                         if left else None, progress=1, data=json.dumps(row["data"]))
            self.store.delete(f"media.import.{h}")
            self._lib_warned = False
            try:  # the files are in the library: nothing from here on makes the import "failed"
                await self._after_import(row, targets)
            except Exception:
                log.exception("after importing %s", row["name"])
        finally:
            self._importing.discard(h)
            self._publish()

    async def _after_import(self, row: dict, targets: list[str]) -> None:
        await self.plugin.library.scan()
        what = row["title"] + (f" S{row['season']:02d}" + (f"E{row['episode']:02d}"
                                                            if row["episode"] else "")
                               if row["season"] is not None else "")
        await self.hub.notify.send(
            _("Ready to watch: {what}", what=what),
            _("It's in your library: open Infuse to watch it."),
            url=f"#/media/{row['type']}/{row['data'].get('id')}",
            image=row["data"].get("poster") or "", tag="tv")
        self.plugin.watcher.on_imported(row)
        subs = getattr(self.plugin, "subtitles", None)
        if subs:
            subs.on_imported(row, targets)

    async def _do_import(self, row: dict, t: dict) -> list[str]:
        base = t["downloadDir"]
        files = t.get("files") or []
        idxs = row["data"].get("idxs") or (None if row["file_idx"] is None else [row["file_idx"]])
        videos = [(i, f) for i, f in enumerate(files)
                  if (idxs is None or i in idxs) and _complete(t, i, f)
                  and Path(f["name"]).suffix.lower() in VIDEO_EXT
                  and not is_sample(f["name"], f["length"]) and f["length"] > 20_000_000]
        if not videos:
            raise RuntimeError(_("no video file in the torrent"))
        if self.post_process == "none":
            return [os.path.join(base, f["name"]) for _i, f in videos]
        root = self.movies_dir if row["type"] == "movie" else self.series_dir
        problem = await asyncio.to_thread(root_problem, root, self.store)
        if problem:
            raise LibraryUnavailable(problem)

        # an interrupted move keeps its plan: the retry must aim at the same names, or the files
        # already moved would look lost
        plan = [tuple(p) for p in t.get("plan") or []]
        if not plan or not all(inside(d, [root]) for _s, d in plan):
            plan = await self._plan(row, t, videos)

        move = self.post_process == "move"
        if move:
            # keep what we need for "retry import": the torrent is gone after this
            self.store.set(f"media.import.{row['hash']}",
                           {"downloadDir": base, "files": files, "wanted": t.get("wanted"), "plan": plan})
            # Transmission must let go of the files before we move them
            if await self._remove_torrent(row["hash"], delete_data=False) is False:
                raise TransmissionError(_("Transmission is unreachable"))
        try:
            async with self._transfer_lock:
                await asyncio.to_thread(self._transfer, plan, move)
        except OSError as err:  # the share dropping mid-copy is a wait, not a failure
            problem = await asyncio.to_thread(
                lambda: root_problem(root, self.store) or root_problem(base, None, write=False))
            if problem or err.errno in NET_ERRNOS:
                raise LibraryUnavailable(problem or str(err)) from err
            raise
        # videos of the torrent that found no place in the library (the second film of a
        # collection, CD2, an episode whose number can't be told) must survive the cleanup
        planned = {s for s, _d in plan}
        left = await asyncio.to_thread(lambda: [
                f for i, f in enumerate(files)
                if Path(f["name"]).suffix.lower() in VIDEO_EXT and f["length"] > 20_000_000
                and not is_sample(f["name"], f["length"]) and _complete(t, i, f)
                and os.path.join(base, f["name"]) not in planned
                and os.path.exists(os.path.join(base, f["name"]))])
        row["data"]["left"] = len(left)
        if move:
            top = os.path.join(base, files[0].get("name", "").split("/")[0])
            if left:
                log.warning("kept %s: %d video file(s) were not imported", top, len(left))
            elif "/" in files[0]["name"] and _is_within(top, self.download_dir) \
                    and os.path.realpath(top) != os.path.realpath(self.download_dir):
                await asyncio.to_thread(shutil.rmtree, top, True)
        return [d for _i, d in plan if Path(d).suffix.lower() in VIDEO_EXT]

    async def _plan(self, row: dict, t: dict, videos: list) -> list[tuple[str, str]]:
        """[(source, destination)] for the videos and their subtitles."""
        base = t["downloadDir"]
        subs = await asyncio.to_thread(lambda: [
                f for i, f in enumerate(t.get("files") or [])
                if Path(f["name"]).suffix.lower() in SUB_EXT and _complete(t, i, f)
                and os.path.exists(os.path.join(base, f["name"]))])
        plan: list[tuple[str, str]] = []
        if row["type"] == "movie":
            _i, f = max(videos, key=lambda v: v[1]["length"])
            folder = safe_name(f"{row['title']} ({row['year']})" if row["year"] else row["title"])
            stem = f"{folder} {row['quality'] or ''}".strip()
            dest_dir = os.path.join(self.movies_dir, folder)
            plan.append((os.path.join(base, f["name"]),
                         os.path.join(dest_dir, safe_name(stem) + Path(f["name"]).suffix.lower())))
            for s in subs:
                plan.append((os.path.join(base, s["name"]),
                             os.path.join(dest_dir, safe_name(stem) + _sub_suffix(s["name"])
                                          + Path(s["name"]).suffix.lower())))
        else:
            show_dir = self._show_dir(row)
            ep_titles = await self._episode_titles(row)
            absolute = None  # {absolute number: (season, episode, title)}, fetched when needed
            seasons: dict[int, set] = {}  # season -> its episode numbers
            for _i, f in videos:
                p = parse(Path(f["name"]).name)
                season = p.season if p.season is not None else row["season"]
                ep = p.episode if p.episode is not None else row["episode"]
                n = absolute_episode(Path(f["name"]).name) if p.episode is None else None
                if n and not (len(videos) == 1 and row["episode"] is not None):
                    # "Show - 033 - Title.mkv": numbered through the whole show, or inside a season
                    if absolute is None:
                        absolute = await self._absolute_episodes(row)
                    folder = SEASON_FOLDER.search(Path(f["name"]).parent.name)
                    hint = row["season"] if row["season"] is not None else (
                        int(folder.group(1)) if folder else None)
                    hit = absolute.get(n)
                    if hint is not None and not (hit and hit[0] == hint):
                        if hint not in seasons:
                            seasons[hint] = {num for s, num, _t in absolute.values() if s == hint}
                        if n in seasons[hint] or (not absolute and row["season"] is not None):
                            season, ep, hit = hint, n, None
                            ep_titles.setdefault((hint, n), next(
                                (tt for s, num, tt in absolute.values() if (s, num) == (hint, n)), ""))
                    if hit:
                        season, ep, title = hit
                        ep_titles[(season, ep)] = title
                if season is None or ep is None:
                    log.warning("can't tell the episode of %s, skipped", f["name"])
                    continue
                epname = f" - S{season:02d}E{ep:02d}" + (f"-E{p.episode_end:02d}" if p.episode_end else "")
                title = ep_titles.get((season, ep), "")
                quality = " ".join(x for x in [p.source.upper() if p.source else "",
                                               f"{p.resolution}p" if p.resolution else ""] if x)
                stem = safe_name(f"{Path(show_dir).name}{epname}"
                                 + (f" - {title}" if title else "") + (f" {quality}" if quality else ""))
                dest_dir = os.path.join(show_dir, f"Season {season}")
                plan.append((os.path.join(base, f["name"]),
                             os.path.join(dest_dir, stem + Path(f["name"]).suffix.lower())))
                src_stem = Path(f["name"]).stem
                for s in subs:  # subtitles named after this episode
                    if _belongs(s["name"], src_stem):
                        plan.append((os.path.join(base, s["name"]),
                                     os.path.join(dest_dir, stem + _sub_suffix(s["name"])
                                                  + Path(s["name"]).suffix.lower())))
        if not plan:
            raise RuntimeError(_("nothing to import"))
        return _unique_dests(plan)

    def _show_dir(self, row: dict) -> str:
        titles = row["data"].get("titles") or [row["title"]]
        show = self.plugin.library.find_show(titles, row["year"])
        if show:
            return show["path"]
        name = safe_name(row["title"])
        # "Shogun" (2024) must not land in the folder of the 1980 one
        if row["year"] and self.plugin.library.find_show(titles):
            name = safe_name(f"{row['title']} ({row['year']})")
        return os.path.join(self.series_dir, name)

    @staticmethod
    def _transfer(plan, move: bool):
        for src, dst in plan:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if not os.path.exists(src) and os.path.exists(dst):
                log.info("already in place: %s", dst)  # a retried import
                continue
            if os.path.exists(dst):
                log.info("replacing %s", dst)
            if move:
                try:
                    os.replace(src, dst)  # same filesystem: instant
                    log.info("moved %s -> %s", src, dst)
                    continue
                except OSError as err:
                    if err.errno != errno.EXDEV:
                        raise
            copy_file(src, dst)
            if move:
                os.remove(src)
            log.info("%s %s -> %s", "moved" if move else "copied", src, dst)

    async def _episode_titles(self, row) -> dict:
        out = {}
        try:
            seasons = {row["season"]} if row["season"] is not None else set()
            for s in seasons:
                for e in await self.plugin.metadata.episodes("series", row["data"]["id"], s):
                    out[(s, e["episode"])] = e["title"]
        except Exception as err:
            log.debug("episode titles: %s", err)
        return out

    async def _absolute_episodes(self, row) -> dict:
        """Absolute episode number -> (season, episode, title), counting through the seasons.
        Works whether the metadata restarts numbering each season or keeps it absolute
        (TMDB's Naruto Shippuden: season 2 = episodes 33-53)."""
        out, n = {}, 0
        try:
            sid = row["data"]["id"]
            for s in (await self.plugin.metadata.details("series", sid)).get("seasons") or []:
                for e in await self.plugin.metadata.episodes("series", sid, s["season"]):
                    n += 1
                    out[n] = (s["season"], e["episode"], e.get("title") or "")
        except Exception as err:
            log.warning("absolute episode numbers: %s", err)
        return out

    # -- actions --------------------------------------------------------------------------

    async def _remove_torrent(self, h: str, delete_data: bool) -> bool:
        try:
            await self.tr.remove(h, delete_data=delete_data)
            return True
        except TransmissionError as err:
            log.warning("remove %s: %s", h, err)
            return False

    # -- what removing would delete ---------------------------------------------------------

    def _library_targets(self, row: dict) -> list[str]:
        """Imported video files of a download that still exist (all episodes of a pack)."""
        paths = row["data"].get("targets") or ([row["target"]] if row.get("target") else [])
        return [p for p in dict.fromkeys(paths) if os.path.isfile(p)]

    async def _data_path(self, row: dict) -> tuple[str | None, bool]:
        """(path of the downloaded data, still known to Transmission) - inside download_dir only."""
        h = row["hash"]
        top = None
        in_tr = False
        try:
            ts = await self.tr.torrents([h]) if self.tr.enabled else []
        except TransmissionError:
            ts = []
        if ts:
            in_tr = True
            top = os.path.join(ts[0]["downloadDir"], ts[0]["name"])
        else:
            saved = self.store.get(f"media.import.{h}")
            if saved and saved.get("files"):
                top = os.path.join(saved["downloadDir"], saved["files"][0]["name"].split("/")[0])
            elif self.download_dir and row.get("name"):
                top = os.path.join(self.download_dir, row["name"])
        if top and (not self.download_dir or inside(top, [self.download_dir]) is None):
            top = None
        return top, in_tr

    async def info(self, h: str) -> dict:
        """What 'remove and delete the files' / 'delete from library' would delete, for the confirm sheet."""
        row = self.row(h)
        if row is None:
            raise KeyError(_("download not found"))
        out = {"hash": h, "title": row["title"], "state": row["state"], "files": None, "library": None}
        top, in_tr = await self._data_path(row)
        there = bool(top) and await asyncio.to_thread(os.path.exists, top)
        if top and (there or in_tr):
            out["files"] = {"path": top, "size": await asyncio.to_thread(tree_size, top), "exists": there}
        lib = await asyncio.to_thread(self._library_targets, row)
        if lib:
            roots = [self.movies_dir, self.series_dir]
            out["library"] = {"paths": lib, "count": len(lib), "allowed": all(inside(p, roots) for p in lib),
                              "size": sum(os.path.getsize(p) for p in lib)}
        return out

    async def _remove_with_files(self, h: str) -> None:
        """Forget the download and delete what it left in the download folder."""
        row = self.row(h)
        if row is None:
            raise KeyError(_("download not found"))
        top, in_tr = await self._data_path(row)
        if top and os.path.lexists(top):  # validate before touching anything
            check_deletable([top], [self.download_dir], allow_dirs=True)
        await self._remove_torrent(h, delete_data=True)  # Transmission deletes its own data
        if top and os.path.lexists(top):
            await asyncio.to_thread(delete_paths, check_deletable([top], [self.download_dir], True),
                                    [self.download_dir], False)
        self.store.execute("DELETE FROM media_downloads WHERE hash=?", (h,))
        self.store.delete(f"media.import.{h}")

    async def _delete_library(self, h: str) -> None:
        """Delete the imported film / episodes (and their subtitles) from the library."""
        row = self.row(h)
        if row is None:
            raise KeyError(_("download not found"))
        roots = [self.movies_dir, self.series_dir]
        targets = self._library_targets(row)
        if not targets:
            raise ValueError(_("nothing in the library to delete"))
        for p in targets:  # validate everything before deleting anything
            check_deletable([p], roots)
        for p in targets:
            await asyncio.to_thread(delete_video_with_subs, p, roots)
        self._update(h, state="removed", target=None, error=None,
                     data=json.dumps({**row["data"], "targets": []}))
        await self.plugin.library.scan()

    async def action(self, h: str, action: str) -> None:
        if action.startswith(("remove", "delete")) and h in self._importing:
            raise ValueError(_("already importing"))  # deleting under a running copy loses the files
        if action == "pause":
            await self.tr.stop(h)
            self._update(h, state="paused")
        elif action == "resume":
            await self.tr.start(h)
            self._update(h, state="downloading")
        elif action == "remove":
            row = self.row(h)
            # unfinished downloads: Transmission deletes only its own partial data
            unfinished = row and row["state"] in ("queued", "downloading", "paused")
            await self._remove_torrent(h, delete_data=bool(unfinished))
            self.store.execute("DELETE FROM media_downloads WHERE hash=?", (h,))
            self.store.delete(f"media.import.{h}")
        elif action == "remove_files":
            await self._remove_with_files(h)
        elif action == "delete_library":
            await self._delete_library(h)
        elif action == "retry_import":
            ts = await self.tr.torrents([h], files=True)
            t = ts[0] if ts else self.store.get(f"media.import.{h}")
            if not t:
                raise ValueError(_("torrent no longer in Transmission"))
            if h in self._importing:
                raise ValueError(_("already importing"))
            self._importing.add(h)
            self._update(h, state="completed", error=None)
            await self._import(h, t)
        else:
            raise ValueError(f"unknown action {action}")
        self._publish()
