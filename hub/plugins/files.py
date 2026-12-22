"""Files: browse the NAS (or any configured folder) from the phone. Read only.

    [plugins.files]
    roots = ["/mnt/media", "/mnt/download"]   # empty: every network share mounted on this machine
    thumbnails = true                         # picture previews (uses ffmpeg when installed)

Nothing here writes to a shared folder: there is no delete, rename or upload.

Two things shape the code:

* A client path is never trusted. It is relative to a root, ``..`` and NUL are refused, and the
  result of ``realpath`` must still be inside the root (so a symlink cannot lead out).
* A NAS that drops off the network makes ``stat`` hang inside the kernel, sometimes for minutes.
  Every access to a shared folder therefore runs on a few private daemon threads with a timeout
  (never on the event loop or the default executor), and while a call is stuck the folder is
  reported as not reachable instead of piling more calls on top of it.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import heapq
import json
import mimetypes
import os
import queue
import re
import shutil
import stat
import sys
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from pathlib import Path

from aiohttp import web

from ..core import Plugin
from ..i18n import _
from .media.files import content_disposition

NET_FS = {"cifs", "smb3", "smbfs", "nfs", "nfs4"}
SYSTEM_DIRS = ("/etc", "/private/etc", "/proc", "/sys", "/dev", "/boot", "/root", "/var/lib")
# errors that mean "the server is gone", not "this file is wrong"
OFFLINE_ERRNOS = {getattr(errno, n) for n in ("EHOSTDOWN", "EHOSTUNREACH", "ENOTCONN", "ESTALE", "EIO",
                                              "ENODEV", "ETIMEDOUT", "ENETDOWN", "ENETUNREACH",
                                              "ECONNABORTED", "ECONNRESET") if hasattr(errno, n)}
IO_TIMEOUT = 8.0          # one folder, one file operation
BIG_TIMEOUT = 25.0        # a folder with thousands of files on a slow share
SEARCH_SECONDS = 10.0
SEARCH_RESULTS = 200
RECENT_SECONDS = 10.0
RECENT_KEEP = 80
RECENT_PER_FOLDER = 4     # an album or a game's assets must not fill the whole list
SIZES_SECONDS = 20.0
WALK_ENTRIES = 200_000
PAGE = 100
CACHE_TTL = 30.0
CHUNK = 512 * 1024
TEXT_BYTES = 100_000
THUMB_SOURCE = 20_000_000     # largest picture read to make a thumbnail
THUMB_AS_IS = 800_000         # pictures up to this size are their own thumbnail
THUMB_QUEUE = 4               # thumbnails waiting for ffmpeg before new ones are refused
THUMB_KEEP = 600

KINDS = {
    "video": "mkv mp4 m4v mov avi ts wmv mpg mpeg webm iso m2ts",
    "audio": "mp3 m4a aac flac wav aif aiff ogg opus wma m4b alac",
    "image": "jpg jpeg png gif webp bmp heic heif tif tiff svg",
    "pdf": "pdf",
    "text": "txt log md nfo srt ass ssa vtt sub csv json xml ini cfg conf yml yaml toml sfv m3u m3u8 cue "
            "html htm js css py sh bat",
    "archive": "zip rar 7z tar gz bz2 xz",
}
KIND_OF = {"." + e: k for k, es in KINDS.items() for e in es.split()}
# the only types sent inline; everything else is an attachment. Never html / svg / js / xml.
INLINE = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp", ".heic": "image/heic", ".heif": "image/heif",
    ".pdf": "application/pdf",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".m4b": "audio/mp4", ".aac": "audio/aac",
    ".flac": "audio/flac", ".wav": "audio/wav", ".aif": "audio/aiff", ".aiff": "audio/aiff",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
}
# forced ffmpeg demuxers: it must never guess the format of an untrusted file
DEMUXER = {".jpg": "jpeg_pipe", ".jpeg": "jpeg_pipe", ".png": "png_pipe", ".webp": "webp_pipe",
           ".bmp": "bmp_pipe", ".gif": "gif", ".tif": "tiff_pipe", ".tiff": "tiff_pipe"}

SCHEMA = [
    {"key": "roots", "label": "Folders to show", "type": "list", "default": [],
     "placeholder": "/mnt/media",
     "help": "Empty: every network share (NAS) mounted on this computer. Shown read only."},
    {"key": "thumbnails", "label": "Picture thumbnails", "type": "bool", "default": True,
     "advanced": True},
]


class Offline(Exception):
    """The shared folder did not answer."""


class Pool:
    """A few daemon threads for calls that may hang in the kernel.

    (concurrent.futures would join a hung thread at exit and block the hub's shutdown.)
    A call that timed out while running is counted in ``stuck`` until it finally returns."""

    def __init__(self, threads: int, name: str):
        self.q: queue.SimpleQueue = queue.SimpleQueue()
        self.stuck = 0
        self._lock = threading.Lock()
        self.n = threads
        for i in range(threads):
            threading.Thread(target=self._work, name=f"files-{name}-{i}", daemon=True).start()

    def _work(self):
        while True:
            job = self.q.get()
            if job is None:
                return
            with self._lock:
                if job["state"] != "queued":
                    continue
                job["state"] = "running"
            res = err = None
            try:
                res = job["fn"]()
            except BaseException as e:  # noqa: BLE001 - handed to the caller
                err = e
            with self._lock:
                if job["state"] == "abandoned":
                    self.stuck -= 1
                job["state"] = "done"
            try:
                job["loop"].call_soon_threadsafe(_settle, job["fut"], res, err)
            except RuntimeError:  # loop closed
                pass

    async def run(self, fn, timeout: float = IO_TIMEOUT):
        loop = asyncio.get_running_loop()
        job = {"fn": fn, "fut": loop.create_future(), "loop": loop, "state": "queued"}
        self.q.put(job)
        try:
            done, _pending = await asyncio.wait({job["fut"]}, timeout=timeout)
            if not done:
                job["fut"].add_done_callback(lambda f: f.cancelled() or f.exception())   # answered too late: nobody asks
                raise Offline()
            return job["fut"].result()
        finally:
            with self._lock:
                if job["state"] == "queued":
                    job["state"] = "abandoned-unstarted"
                elif job["state"] == "running":  # timed out or the request was cancelled
                    job["state"] = "abandoned"
                    self.stuck += 1

    def close(self):
        for _i in range(self.n):
            self.q.put(None)


def _settle(fut, res, err):
    if not fut.done():
        fut.set_exception(err) if err else fut.set_result(res)


def unescape_mount(s: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def network_mounts(mounts: str, fstab: str = "") -> list[str]:
    """Mount points of network shares: from /proc/mounts, plus systemd automounts (only
    "autofs" is listed while the share is unmounted) that /etc/fstab says are network ones."""
    def rows(text):
        for line in text.splitlines():
            f = line.split()
            if len(f) >= 3 and not f[0].startswith("#"):
                yield unescape_mount(f[1]), f[2]

    declared = {mp for mp, fs in rows(fstab) if fs in NET_FS}
    out = {mp for mp, fs in rows(mounts) if fs in NET_FS or (fs == "autofs" and mp in declared)}
    return sorted(out)


def detect_roots() -> list[str]:
    def read(p):
        try:
            return Path(p).read_text(errors="replace")
        except OSError:
            return ""
    return network_mounts(read("/proc/mounts"), read("/etc/fstab"))


def allowed_root(real: str, protected: list[str]) -> bool:
    """False for "/", the home folder or anything containing it, system folders, and anything
    that would show the hub's own files (configuration, keys)."""
    def within(a, b):
        return a == b or a.startswith(b.rstrip(os.sep) + os.sep)

    if real == os.path.abspath(os.sep) or within(os.path.realpath(Path.home()), real):
        return False
    if any(within(real, s) for s in SYSTEM_DIRS):
        return False
    return not any(within(real, p) or within(p, real) for p in protected)


def clean_rel(rel: str) -> str:
    """A client's path relative to a root, normalised; ValueError if it tries anything."""
    if "\x00" in rel or len(rel) > 4096 or rel.startswith("/"):
        raise ValueError(_("Invalid path"))
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ValueError(_("Invalid path"))
    return "/".join(parts)


def confine(root_real: str, rel: str) -> str:
    """The real path of ``rel`` under the (already resolved) root, or PermissionError."""
    real = os.path.realpath(os.path.join(root_real, clean_rel(rel)))
    if real != root_real and not real.startswith(root_real.rstrip(os.sep) + os.sep):
        raise PermissionError(_("That is outside the shared folders"))
    return real


def hidden(name: str) -> bool:
    return name.startswith((".", "@")) or name.lower() in ("lost+found", "$recycle.bin",
                                                          "system volume information", "thumbs.db")


def printable(name: str) -> bool:
    try:
        name.encode("utf-8")
        return True
    except UnicodeEncodeError:  # bytes that are not UTF-8: cannot travel in JSON and back
        return False


def natural(name: str) -> list:
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", name.casefold())]


def fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s.casefold()) if not unicodedata.combining(c))


def entry(name: str, rel: str, is_dir: bool, st=None) -> dict:
    out = {"name": name, "path": rel, "dir": is_dir,
           "kind": "folder" if is_dir else KIND_OF.get(os.path.splitext(name)[1].lower(), "file")}
    if st is not None:
        out["mtime"] = int(st.st_mtime)
        if not is_dir:
            out["size"] = st.st_size
    return out


# -- blocking work (only ever called on a Pool thread) --------------------------------------------

def scan(root_real: str, rel: str, show_hidden: bool) -> list[tuple]:
    """(name, is_dir, is_link) for one folder. Links leading out of the root are left out."""
    path = confine(root_real, rel)
    out = []
    with os.scandir(path) as it:
        for e in it:
            if (not show_hidden and hidden(e.name)) or not printable(e.name):
                continue
            link = e.is_symlink()
            try:
                if link:
                    confine(root_real, f"{rel}/{e.name}" if rel else e.name)
                is_dir = e.is_dir()
                if not is_dir and not e.is_file():
                    continue  # sockets, pipes, broken links
            except (PermissionError, ValueError):
                continue
            out.append((e.name, is_dir, link))
    return out


def stat_many(root_real: str, rel: str, names: list[str]) -> dict:
    path = confine(root_real, rel)
    out = {}
    for n in names:
        try:
            out[n] = os.stat(os.path.join(path, n))
        except OSError as err:
            if err.errno in OFFLINE_ERRNOS:
                raise
    return out


def walk(root_real: str, rel: str, stop, show_hidden: bool):
    """Breadth first below ``rel``: yields (rel, DirEntry, is_dir). Never follows links.
    ``stop()`` is asked between entries; unreadable folders are skipped."""
    todo = deque([(confine(root_real, rel), rel)])
    first = True
    while todo:
        path, base = todo.popleft()
        try:
            with os.scandir(path) as it:
                for e in it:
                    if stop():
                        return
                    if (not show_hidden and hidden(e.name)) or e.is_symlink() or not printable(e.name):
                        continue
                    sub = f"{base}/{e.name}" if base else e.name
                    is_dir = e.is_dir(follow_symlinks=False)
                    if is_dir:
                        todo.append((e.path, sub))
                    yield sub, e, is_dir
        except OSError as err:
            if first or err.errno in OFFLINE_ERRNOS:
                raise
        first = False


class Budget:
    """When a walk must end: time, number of entries, or the user gave up."""

    def __init__(self, seconds: float, cancel: threading.Event | None = None, entries=WALK_ENTRIES):
        self.seconds, self.deadline = seconds, time.monotonic() + seconds
        self.cancel = cancel or threading.Event()
        self.left = entries
        self.cut = False  # True: the walk did not see everything

    def start(self):
        self.deadline = time.monotonic() + self.seconds  # not counting the wait for a thread

    def stop(self) -> bool:
        self.left -= 1
        if self.cancel.is_set() or self.left < 0 or time.monotonic() > self.deadline:
            self.cut = True
        return self.cut


def do_search(root_real: str, rel: str, q: str, show_hidden: bool, budget: Budget) -> dict:
    budget.start()
    words = fold(q).split()
    found = []
    for sub, e, is_dir in walk(root_real, rel, budget.stop, show_hidden):
        name = fold(e.name)
        if all(w in name for w in words):
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                st = None
            found.append(entry(e.name, sub, is_dir, st))
            if len(found) >= SEARCH_RESULTS:
                budget.cut = True
                break
    found.sort(key=lambda x: (not x["dir"], natural(x["name"])))
    return {"items": found, "partial": budget.cut}


def do_recent(root_real: str, rel: str, kinds: set, budget: Budget) -> dict:
    """Newest files below ``rel`` (by modification time), at most a few per folder."""
    budget.start()
    folders: dict[str, list] = {}  # folder -> heap of its newest (mtime, name, rel, size)
    counts: dict[str, int] = {}
    for sub, e, is_dir in walk(root_real, rel, budget.stop, False):
        if is_dir or KIND_OF.get(os.path.splitext(e.name)[1].lower(), "file") not in kinds:
            continue
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        folder = sub.rpartition("/")[0]
        counts[folder] = counts.get(folder, 0) + 1
        heap = folders.setdefault(folder, [])
        heapq.heappush(heap, (st.st_mtime, e.name, sub, st.st_size))
        if len(heap) > RECENT_PER_FOLDER:
            heapq.heappop(heap)
    newest = heapq.nlargest(RECENT_KEEP, (x for h in folders.values() for x in h))
    items = []
    for mtime, name, sub, size in newest:
        folder = sub.rpartition("/")[0]
        items.append({"name": name, "path": sub, "dir": False, "mtime": int(mtime), "size": size,
                      "kind": KIND_OF.get(os.path.splitext(name)[1].lower(), "file"),
                      "folder": folder, "more": max(0, counts[folder] - RECENT_PER_FOLDER)})
    return {"items": items, "partial": budget.cut}


def do_sizes(root_real: str, rel: str, known: dict, budget: Budget) -> dict:
    """Size of everything directly in ``rel``. ``known`` holds folders already measured (and
    receives the new ones), so asking again continues where the time ran out. Hidden folders
    count: the recycle bin takes space too."""
    budget.start()
    items, todo = [], []
    with os.scandir(confine(root_real, rel)) as it:
        for e in it:
            if e.is_symlink() or not printable(e.name):
                continue
            sub = f"{rel}/{e.name}" if rel else e.name
            if e.is_dir(follow_symlinks=False):
                todo.append((e.name, sub))
            else:
                try:
                    items.append(entry(e.name, sub, False, e.stat(follow_symlinks=False)))
                except OSError:
                    pass
    for name, sub in sorted(todo):
        item = entry(name, sub, True)
        hit = known.get((root_real, sub))
        if hit:
            item["size"], item["complete"] = hit[1], True
        else:
            total, was_cut = 0, budget.cut
            if not was_cut:
                try:
                    for _sub, e, is_dir in walk(root_real, sub, budget.stop, True):
                        if not is_dir:
                            try:
                                total += e.stat(follow_symlinks=False).st_size
                            except OSError:
                                pass
                except PermissionError:
                    pass
                except OSError as err:
                    if err.errno in OFFLINE_ERRNOS:
                        raise
            item["size"], item["complete"] = total, not budget.cut
            if item["complete"]:
                known[(root_real, sub)] = (time.monotonic(), total)
        items.append(item)
    items.sort(key=lambda x: -x["size"])
    return {"items": items, "partial": any(not x.get("complete", True) for x in items),
            "total": sum(x["size"] for x in items)}


def open_file(root_real: str, rel: str):
    """(file object, stat) of a regular file inside the root."""
    real = confine(root_real, rel)
    fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FileNotFoundError(_("The file is no longer there"))
        return os.fdopen(fd, "rb"), st
    except BaseException:
        os.close(fd)
        raise


def read_head(root_real: str, rel: str, limit: int) -> tuple[bytes, os.stat_result]:
    f, st = open_file(root_real, rel)
    with f:
        return f.read(limit), st


def decode_text(data: bytes, cut: bool = False) -> str | None:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    if b"\x00" in data[:4096]:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as err:
        if cut and err.start >= len(data) - 3:  # cut in the middle of a character
            return data[:err.start].decode("utf-8-sig", "replace")
        return data.decode("cp1252", "replace")  # old Italian subtitles


def parse_range(header: str, size: int) -> tuple[int, int] | None:
    """(start, end inclusive) for one "bytes=" range; None: send everything; ValueError: 416."""
    m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header or "")
    if not m or not (m[1] or m[2]):
        return None
    if m[1]:
        start = int(m[1])
        end = min(int(m[2]), size - 1) if m[2] else size - 1
        if m[2] and int(m[2]) < start:
            return None
    else:
        start, end = max(0, size - int(m[2])), size - 1
        if int(m[2]) == 0:
            start = size
    if start >= size:
        raise ValueError("unsatisfiable range")
    return start, end


def _json(data, status=200):
    return web.json_response(data, status=status,
                             dumps=lambda o: json.dumps(o, separators=(",", ":")))


def _int(q, key, default, lo, hi):
    try:
        return min(hi, max(lo, int(q.get(key, default))))
    except ValueError:
        return default


class Files(Plugin):
    name = "files"
    title = "Files"
    description = "Browse the NAS and shared folders from the phone (read only)"
    icon = "folder"
    schema = SCHEMA

    io_timeout = IO_TIMEOUT
    big_timeout = BIG_TIMEOUT

    async def start(self) -> None:
        self.roots: dict[str, dict] = {}
        self._pools: dict[tuple[str, str], Pool] = {}
        self._cache: OrderedDict = OrderedDict()   # (root, rel, hidden) -> listing
        self._recent: OrderedDict = OrderedDict()
        self._sizes: dict = {}                     # (root_real, rel) -> (when, bytes)
        self._walking = asyncio.Semaphore(1)       # one long walk at a time: the Pi is small
        self._thumbing = asyncio.Semaphore(1)
        self._thumb_queue = 0
        self._searches: dict[str, threading.Event] = {}
        self._ffmpeg = shutil.which("ffmpeg")
        self._configure()

    def _configure(self) -> None:
        conf = self.config.get("roots") or []
        if isinstance(conf, str):
            conf = [conf]
        paths = [os.path.abspath(os.path.expanduser(str(p).strip())) for p in conf if str(p).strip()]
        self.auto = not paths
        if self.auto:
            paths = detect_roots()
        names = [os.path.basename(p) or p for p in paths]
        for p, n in zip(paths, names):
            if names.count(n) > 1:
                n = f"{os.path.basename(os.path.dirname(p))}/{n}"
            rid = hashlib.sha1(p.encode("utf-8", "surrogateescape")).hexdigest()[:8]
            self.roots.setdefault(rid, {"id": rid, "path": p, "name": n, "ok": None})

    async def stop(self) -> None:
        for ev in getattr(self, "_searches", {}).values():
            ev.set()
        for p in getattr(self, "_pools", {}).values():
            p.close()

    def status(self) -> dict:
        return {"folders": [r["path"] for r in self.roots.values()],
                "offline": [r["path"] for r in self.roots.values() if r["ok"] is False]}

    def attention(self) -> list[dict]:
        action = {"type": "settings", "plugin": self.name}
        if not self.roots:
            return [{"id": "files-roots", "level": "info", "title": _("Files: no shared folder found"),
                     "detail": _("Mount the NAS or choose the folders to show."), "action": action}]
        down = [r["name"] for r in self.roots.values() if r["ok"] is False]
        if down:
            return [{"id": "files-offline", "level": "warning", "title": _("NAS not reachable"),
                     "detail": ", ".join(down), "action": {"type": "page", "page": "files"}}]
        return []

    # -- running blocking work ----------------------------------------------------------------

    def _pool(self, root: dict, kind: str) -> Pool:
        key = (root["id"], kind)
        if key not in self._pools:
            self._pools[key] = Pool(4 if kind == "io" else 2, f"{kind}-{root['id']}")
        return self._pools[key]

    async def _run(self, root: dict, fn, *args, timeout: float | None = None, kind="io"):
        """``fn(root_real, *args)`` on the root's own threads; Offline if the share is silent."""
        if any(p.stuck for (rid, _k), p in self._pools.items() if rid == root["id"]):
            root["ok"] = False
            raise Offline()
        protected = [os.path.realpath(self.hub.root), str(self.hub.data_dir.resolve()),
                     os.path.realpath(self.hub.cfg.path)]

        def work():
            real = os.path.realpath(root["path"])
            if not allowed_root(real, protected):
                raise PermissionError(_("This folder cannot be shared"))
            return fn(real, *args)

        try:
            res = await self._pool(root, kind).run(work, timeout or self.io_timeout)
        except Offline:
            root["ok"] = False
            raise
        except OSError as err:
            if err.errno in OFFLINE_ERRNOS:
                root["ok"] = False
                raise Offline() from err
            if err.errno is not None:
                root["ok"] = True
            raise
        root["ok"] = True
        return res

    def _root(self, request) -> dict:
        r = self.roots.get(request.query.get("root", ""))
        if r is None:
            raise KeyError(_("Unknown folder"))
        return r

    async def _walk(self, request, root: dict, fn, budget: Budget, *args):
        """A long walk: one at a time, and stopped when the phone closes the request."""
        def gone():
            return request.transport is None or request.transport.is_closing()

        async with self._walking:
            if gone() or budget.cancel.is_set():
                raise asyncio.CancelledError()
            task = asyncio.ensure_future(self._run(root, fn, *args, budget, kind="walk",
                                                   timeout=budget.seconds + self.io_timeout))
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=0.25)
                    if gone():
                        budget.cancel.set()
                return task.result()
            except asyncio.CancelledError:
                budget.cancel.set()  # the walk ends by itself at its next entry
                raise

    # -- routes ------------------------------------------------------------------------------

    def routes(self) -> list:
        def guard(handler):
            async def wrapped(request):
                try:
                    return await handler(request)
                except Offline:
                    return _json({"error": _("NAS not reachable"), "offline": True}, 503)
                except PermissionError as err:
                    msg = str(err) if err.errno is None else _("No permission to read this")
                    return _json({"error": msg}, 403)
                except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                    return _json({"error": _("The file is no longer there")}, 404)
                except OSError as err:
                    self.log.warning("%s: %s", request.path, err.strerror or err)
                    return _json({"error": _("The folder could not be read")}, 500)
            return wrapped

        return [web.get("/roots", guard(self.get_roots)), web.get("/list", guard(self.get_list)),
                web.get("/search", guard(self.get_search)), web.get("/recent", guard(self.get_recent)),
                web.get("/sizes", guard(self.get_sizes)), web.get("/text", guard(self.get_text)),
                web.get("/thumb", guard(self.get_thumb)), web.get("/raw", guard(self.get_raw))]

    async def get_roots(self, request):
        async def one(r):
            info = {"id": r["id"], "name": r["name"], "path": r["path"], "ok": True}
            try:
                usage = await self._run(r, lambda real: shutil.disk_usage(real))
                info.update(total=usage.total, free=usage.free)
            except Offline:
                info.update(ok=False, error=_("NAS not reachable"))
            except FileNotFoundError:
                info.update(ok=False, error=_("Folder not found"))
            except OSError as err:
                info.update(ok=False, error=str(err) if err.errno is None else _("The folder could not be read"))
            return info

        if self.auto:
            self._configure()  # a share may have been mounted after the hub started
        return _json({"roots": await asyncio.gather(*(one(r) for r in list(self.roots.values()))),
                      "auto": self.auto})

    async def get_list(self, request):
        root = self._root(request)
        q = request.query
        rel = clean_rel(q.get("p", ""))
        show = q.get("all") == "1"
        sort = q.get("sort") if q.get("sort") in ("name", "date", "size") else "name"
        desc = q.get("desc") == "1"
        offset, limit = _int(q, "offset", 0, 0, 10**7), _int(q, "limit", PAGE, 1, 500)

        key = (root["id"], rel, show)
        c = self._cache.get(key)
        if c is None or time.monotonic() - c["when"] > CACHE_TTL or q.get("refresh") == "1":
            rows = await self._run(root, scan, rel, show, timeout=self.big_timeout)
            c = {"when": time.monotonic(), "rows": rows, "stats": {}}
            self._cache[key] = c
            while len(self._cache) > 8 or (len(self._cache) > 1 and
                                           sum(len(x["rows"]) for x in self._cache.values()) > 40_000):
                self._cache.popitem(last=False)
        self._cache.move_to_end(key)
        rows, stats = c["rows"], c["stats"]

        async def need(names):
            names = [n for n in names if n not in stats]
            if names:
                stats.update(await self._run(root, stat_many, rel, names, timeout=max(
                    self.io_timeout, min(self.big_timeout, len(names) / 200))))

        if sort != "name":
            await need([n for n, _d, _l in rows])
        order = sorted(rows, key=lambda r: natural(r[0]), reverse=desc and sort == "name")
        if sort == "date":
            order.sort(key=lambda r: getattr(stats.get(r[0]), "st_mtime", 0), reverse=desc)
        elif sort == "size":
            order.sort(key=lambda r: 0 if r[1] else getattr(stats.get(r[0]), "st_size", 0), reverse=desc)
        order.sort(key=lambda r: not r[1])  # folders first, whatever the order
        page = order[offset:offset + limit]
        await need([n for n, _d, _l in page])
        items = [entry(n, f"{rel}/{n}" if rel else n, d, stats.get(n)) for n, d, _l in page]
        return _json({"items": items, "total": len(order), "offset": offset, "path": rel})

    async def get_search(self, request):
        root = self._root(request)
        rel = clean_rel(request.query.get("p", ""))
        text = request.query.get("q", "").strip()[:100]
        if len(text) < 2:
            raise ValueError(_("Type at least two letters"))
        sid = request.query.get("sid", "")[:40]
        cancel = threading.Event()
        if sid:
            old = self._searches.pop(sid, None)
            if old:
                old.set()
            self._searches[sid] = cancel
        try:
            res = await self._walk(request, root, do_search, Budget(SEARCH_SECONDS, cancel), rel, text,
                                   request.query.get("all") == "1")
        finally:
            if self._searches.get(sid) is cancel:
                del self._searches[sid]
        return _json(res)

    async def get_recent(self, request):
        root = self._root(request)
        rel = clean_rel(request.query.get("p", ""))
        kind = request.query.get("kind", "")
        kinds = {kind} if kind in ("video", "audio", "image", "pdf") else {"video", "audio", "image", "pdf"}
        key = (root["id"], rel, tuple(sorted(kinds)))
        hit = self._recent.get(key)
        if hit is None or time.monotonic() - hit[0] > 300 or request.query.get("refresh") == "1":
            res = await self._walk(request, root, do_recent, Budget(RECENT_SECONDS), rel, kinds)
            hit = self._recent[key] = (time.monotonic(), res)
            while len(self._recent) > 12:
                self._recent.popitem(last=False)
        return _json(hit[1])

    async def get_sizes(self, request):
        root = self._root(request)
        rel = clean_rel(request.query.get("p", ""))
        now = time.monotonic()
        fresh = request.query.get("refresh") == "1"
        for k, (when, _size) in list(self._sizes.items()):
            if fresh or now - when > 900:
                del self._sizes[k]
        res = await self._walk(request, root, do_sizes, Budget(SIZES_SECONDS), rel, self._sizes)
        while len(self._sizes) > 2000:
            del self._sizes[next(iter(self._sizes))]
        return _json(res)

    async def get_text(self, request):
        root = self._root(request)
        rel = clean_rel(request.query.get("p", ""))
        if KIND_OF.get(os.path.splitext(rel)[1].lower()) != "text":
            raise ValueError(_("No preview for this file"))
        data, st = await self._run(root, read_head, rel, TEXT_BYTES)
        text = decode_text(data, st.st_size > len(data))
        if text is None:
            raise ValueError(_("No preview for this file"))
        return _json({"text": text, "truncated": st.st_size > len(data)})

    async def get_thumb(self, request):
        root = self._root(request)
        rel = clean_rel(request.query.get("p", ""))
        ext = os.path.splitext(rel)[1].lower()
        if not self.config.get("thumbnails", True) or KIND_OF.get(ext) != "image" or ext == ".svg":
            raise web.HTTPNotFound()

        def look(real):
            f, st = open_file(real, rel)
            f.close()
            return st

        st = await self._run(root, look)
        headers = {"Cache-Control": "private, max-age=604800", "X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "default-src 'none'; sandbox"}
        # a smallish picture is its own thumbnail: ffmpeg on a Pi 3 takes seconds
        if ext in INLINE and st.st_size <= THUMB_AS_IS:
            data, _st = await self._run(root, read_head, rel, THUMB_AS_IS)
            return web.Response(body=data, content_type=INLINE[ext], headers=headers)
        if not (self._ffmpeg and ext in DEMUXER and st.st_size <= THUMB_SOURCE):
            raise web.HTTPNotFound()
        key = hashlib.sha1(f"{root['id']}\0{rel}\0{st.st_mtime_ns}\0{st.st_size}".encode()).hexdigest()
        out = self.hub.data_dir / "cache" / "files-thumbs" / f"{key}.jpg"
        try:
            jpg = await asyncio.to_thread(out.read_bytes)  # the hub's own disk
        except OSError:
            # waiting requests hold the phone's few connections: better no picture than a stuck app
            if self._thumb_queue >= THUMB_QUEUE:
                raise web.HTTPServiceUnavailable()
            self._thumb_queue += 1
            try:
                async with self._thumbing:
                    if request.transport is None or request.transport.is_closing():
                        raise web.HTTPNotFound()
                    data, _st = await self._run(root, read_head, rel, THUMB_SOURCE, timeout=self.big_timeout)
                    jpg = await self._thumbnail(data, DEMUXER[ext])
                    await asyncio.to_thread(self._keep, out, jpg)
            finally:
                self._thumb_queue -= 1
        if not jpg:
            raise web.HTTPNotFound()
        return web.Response(body=jpg, content_type="image/jpeg", headers=headers)

    async def _thumbnail(self, data: bytes, demuxer: str) -> bytes:
        """ffmpeg reads the bytes from a pipe (it never touches the share). b"" if it fails."""
        proc = await asyncio.create_subprocess_exec(
            self._ffmpeg, "-v", "error", "-threads", "1", "-protocol_whitelist", "pipe",
            "-f", demuxer, "-i", "pipe:0", "-frames:v", "1",
            "-vf", "scale=w=320:h=320:force_original_aspect_ratio=decrease", "-threads", "1",
            "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _err = await asyncio.wait_for(proc.communicate(data), 20)
        except asyncio.TimeoutError:
            return b""
        finally:
            if proc.returncode is None:
                proc.kill()
        return out if proc.returncode == 0 else b""

    @staticmethod
    def _keep(out: Path, data: bytes) -> None:
        """Cache a thumbnail (an empty file remembers a failure); drop the oldest ones."""
        out.parent.mkdir(parents=True, exist_ok=True)
        old = sorted(out.parent.glob("*.jpg"), key=lambda p: p.stat().st_mtime)
        for p in old[:max(0, len(old) - THUMB_KEEP + 1)]:
            p.unlink(missing_ok=True)
        out.write_bytes(data)

    async def get_raw(self, request):
        """A file, with Range support. Read in chunks on the root's own threads (not
        web.FileResponse, which would stat and read on the default executor)."""
        root = self._root(request)
        rel = clean_rel(request.query.get("p", ""))
        name = rel.rpartition("/")[2]
        ext = os.path.splitext(name)[1].lower()
        f, st = await self._run(root, open_file, rel)
        try:
            inline = ext in INLINE and request.query.get("dl") != "1"
            headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                       "Accept-Ranges": "bytes"}
            if inline:
                headers["Content-Type"] = INLINE[ext]
                if ext != ".pdf":  # a sandbox would break the browser's PDF viewer
                    headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; media-src 'self'"
            else:
                ctype = mimetypes.guess_type(name)[0]
                if not ctype or not ctype.startswith(("audio/", "video/", "image/")) or "svg" in ctype:
                    ctype = "application/octet-stream"
                headers["Content-Type"] = ctype
                headers["Content-Disposition"] = content_disposition(name)
                headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
            try:
                span = parse_range(request.headers.get("Range", ""), st.st_size)
            except ValueError:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{st.st_size}"})
            start, end = span or (0, st.st_size - 1)
            length = max(0, end - start + 1)
            resp = web.StreamResponse(status=206 if span else 200, headers=headers)
            resp.content_length = length
            if span:
                resp.headers["Content-Range"] = f"bytes {start}-{end}/{st.st_size}"
            await resp.prepare(request)
            if request.method == "HEAD":
                return resp

            def read(_real, pos, n):
                return os.pread(f.fileno(), n, pos)

            pos, left = start, length
            try:
                while left:
                    data = await self._run(root, read, pos, min(CHUNK, left), timeout=self.big_timeout)
                    if not data:
                        raise OSError("file got shorter")
                    await resp.write(data)
                    pos, left = pos + len(data), left - len(data)
                await resp.write_eof()
            except (ConnectionError, asyncio.CancelledError):
                raise
            except (Offline, OSError) as err:
                # headers are gone already: cut the connection so the phone sees a failure
                self.log.warning("download of a file stopped: %s", type(err).__name__)
                if request.transport:
                    request.transport.close()
            return resp
        finally:
            # close() of a file on a dead share can hang too: not on the event loop. If a read
            # is still stuck on this file, the close happens when its thread lets go.
            self._pool(root, "io").q.put({"fn": f.close, "state": "queued",
                                          "fut": asyncio.get_running_loop().create_future(),
                                          "loop": asyncio.get_running_loop()})


PLUGIN = Files

if sys.platform == "darwin":  # no /proc/mounts: folders come from the settings only
    SCHEMA[0]["help"] = "The folders to show, read only (for example a share mounted in /Volumes)."
