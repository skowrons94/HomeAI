"""Automatic subtitles: find, validate and re-sync a subtitle in the user's first language.

When a release is imported and its audio lacks the wanted language (profile.languages[0]) and no
subtitle in that language sits next to the video, we ask OpenSubtitles / SubDL (free API keys), drop
what is for another film, episode or a cinema recording (``subs_match``), and for the best three:

    decode -> parse SRT -> language check -> duration check -> timing check against a reference
    (sidecar subtitle in another language > subtitle inside the video > speech sampled from the audio)

The timing fit is one global line t' = a*t + b (a from the usual fps ratios), checked piece by piece
(``subs_fit``). A subtitle that doesn't fit belongs to another cut and is not saved; the closest ones
stay in the state as ``options`` for a person to choose. The result is written next to the video as
``<stem>.<lang>.srt`` (what Infuse picks up). Videos without a result are retried every 6 hours for
14 days, and right after the OpenSubtitles limit resets when that was what stopped us.

Jobs run one at a time, by urgency (``subs_queue``). OpenSubtitles gives a free account a few
downloads a day: retries and the library scan leave part of them for new films and for the app
(``Providers.os_left``). References and downloads are kept in the data dir (``subs_ref``).

Per-video state lives in kv ``media.subs.<sha1(path)>``:
    {path, status, provider, release, score, offset, scale, checked_at, message}
status: searching | found | in_sync | adapted | unverified | translated | not_found | error | skipped
Also in the state: ``sha`` (of the file we wrote, so a hand-edited file is left alone), ``translated``
({provider, from, cues, chars, usd, at}: the Italian file is a machine translation and is replaced as soon
as a real one is found), ``job`` (the search / pick / adapt / translate that runs or just ran), ``rejected``
(candidates not to download again), ``options`` and ``blocked_until`` (waiting for the daily limit).
What a running job is doing right now is only in memory: ``Subtitles.progress``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import struct
import time
import zipfile
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

from .downloads import LANG3, _is_within
from .library import VIDEO_EXT, _videos
from .ranking import parse
from . import mkv_index, subs_fit, subs_match, subs_ref
from . import subs_translate as T
from .subs_fit import Ref
from .subs_queue import IMPORT, MANUAL, RETRY, SCAN, JobQueue, Preempted
from ...i18n import _

log = logging.getLogger("hub.media.subtitles")

UA = "Casa v1"
TIMEOUT = aiohttp.ClientTimeout(total=20)
MAX_ZIP = 5 * 1024 * 1024
MAX_TRIES = 3
JUDGE = 2         # version of the timing check: raise it when it changes what is accepted
RETRY_EVERY = 6 * 3600
RETRY_DAYS = 14
SUB_EXTS = {".srt", ".ass", ".ssa", ".sub", ".vtt"}
OK_STATUS = ("found", "in_sync", "adapted", "unverified", "translated")
LANG_WORDS = {"italian": "it", "english": "en", "spanish": "es", "french": "fr", "german": "de",
              "portuguese": "pt"}

THRESH_SUB = 0.40      # normalised overlap score needed against a subtitle reference
PEAK_AUDIO = 4.5       # sampled speech: how far the best offset stands out, in standard deviations of
                       # the others. 227 comparisons with other films' subtitles gave at most 4.2.
WIN_LEN = 180
WIN_COUNT = 6
WIN_BATCHES = ((0, 3, 5), (1, 2, 4))     # start, middle and end first
SPEECH_FILTER = "silencedetect=noise=-30dB:d=0.3"
EXTRACT_MAX_BYTES = 2 * 1024 ** 3        # ffmpeg reads the whole film to extract a stream
KEEP_OPTIONS = 3
OS_FREE_LIMIT = 5      # downloads a day of a free OpenSubtitles account, until the API tells
QUOTA_KEY = "media.subs.quota.opensubtitles"

# --------------------------------------------------------------------------- text

STOP = {
    "it": "il lo la le gli un una di del della che non per con sono ho hai ha mi ti ci si ma più come "
          "anche questo quello cosa io tu noi voi lei lui è e da in al nel sì no perché quando dove "
          "ora qui essere stato fare molto tutto tutti niente solo".split(),
    "en": "the a an and of to in is you that it he was for on are with as his they be at have this "
          "from or had by not but what all were we when your can said there use each which she do "
          "how if will up about out them then so no i me my just don't it's".split(),
    "es": "el la los las un una de del que y en es por con para se lo me te mi pero su al como más "
          "muy yo tú qué está esto eso ya bien aquí cuando donde nada todo todos son soy eres tiene "
          "hay también porque".split(),
    "fr": "le la les un une des du de et est en que qui pas pour dans ce il elle je tu nous vous "
          "ils sur avec ne se au aux mais ou où si très plus comme tout tous suis es sont être "
          "avoir fait c'est j'ai n'est".split(),
    "de": "der die das ein eine und ist nicht ich du er sie es wir ihr zu den dem des mit auf für "
          "von im in dass ja nein was wie wo auch aber oder wenn noch nur schon sind bin hat haben "
          "wird kann mir dir mich dich".split(),
    "pt": "o a os as um uma de do da dos das que e em é por com para se me te meu minha mas não "
          "mais muito eu tu você ele ela nós está isso isto já bem aqui quando onde nada tudo são "
          "sou tem também porque".split(),
}
STOP = {k: set(v) for k, v in STOP.items()}
WORD_RE = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?", re.U)


def decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("latin-1")
    return text.replace("\r\n", "\n").replace("\r", "\n")


TIME_RE = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})")


def _secs(h, m, s, ms) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000


def parse_srt(text: str) -> list[tuple[float, float, str]]:
    """Tolerant SRT parser -> [(start, end, text)] sorted by start."""
    lines = text.lstrip("﻿").split("\n")
    cues: list[list] = []
    cur = None
    for i, line in enumerate(lines):
        m = TIME_RE.search(line)
        if m:
            g = m.groups()
            cur = [_secs(*g[:4]), _secs(*g[4:]), []]
            cues.append(cur)
            continue
        s = line.strip()
        if cur is None or not s:
            continue
        if s.isdigit():  # the index line of the next cue
            nxt = next((x for x in lines[i + 1:i + 4] if x.strip()), "")
            if TIME_RE.search(nxt):
                continue
        cur[2].append(s)
    out = [(a, b, "\n".join(t)) for a, b, t in cues if b >= a and t]
    out.sort(key=lambda c: c[0])
    return out


def format_srt(cues) -> str:
    def ts(t):
        t = max(0.0, t)
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    return "".join(f"{i}\n{ts(a)} --> {ts(b)}\n{t}\n\n" for i, (a, b, t) in enumerate(cues, 1))


def clean_text(t: str) -> str:
    return re.sub(r"\{[^}]*\}|<[^>]+>", " ", t)


def language_scores(text: str) -> dict[str, float]:
    words = [w.lower() for w in WORD_RE.findall(clean_text(text))]
    if not words:
        return {k: 0.0 for k in STOP}
    return {k: sum(1 for w in words if w in v) / len(words) for k, v in STOP.items()}


def language_ok(text: str, lang: str) -> bool:
    """True when the text is clearly `lang` (unknown languages are not checked)."""
    if lang not in STOP:
        return True
    sc = language_scores(text)
    mine = sc[lang]
    others = max((v for k, v in sc.items() if k != lang), default=0)
    return mine >= 0.10 and mine >= 1.3 * others


def osdb_hash(path: str) -> str:
    """OpenSubtitles hash: size + 64-bit sum of the first and last 64 KiB."""
    size = os.path.getsize(path)
    if size < 131072:
        return ""
    h = size
    with open(path, "rb") as f:
        for off in (0, size - 65536):
            f.seek(off)
            for (v,) in struct.iter_unpack("<Q", f.read(65536)):
                h = (h + v) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def extract_srt(data: bytes, season=None, episode=None) -> bytes | None:
    """Raw .srt bytes out of a download that may be a zip (size capped)."""
    if data[:2] != b"PK":
        return data if len(data) <= MAX_ZIP else None
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return None
    members = [i for i in zf.infolist() if i.filename.lower().endswith(".srt") and not i.is_dir()
               and 0 < i.file_size <= MAX_ZIP]
    if not members:
        return None
    pick = members[0]
    if len(members) > 1:
        if season is not None and episode is not None:
            rx = re.compile(rf"s0*{season}[ ._-]*e0*{episode}(?!\d)|\b0*{season}x0*{episode}(?!\d)", re.I)
            hit = [i for i in members if rx.search(i.filename)]
            if hit:
                members = hit
        pick = max(members, key=lambda i: i.file_size)
    return zf.read(pick)


# --------------------------------------------------------------------------- alignment

def _settled(f: dict) -> dict:
    same = f["scale"] == 1.0 and abs(f["offset"]) < 0.15
    return {**f, "status": "in_sync" if same else "adapted", "why": "", **({"offset": 0.0} if same else {})}


def verdict_sub(f: dict, thresh: float) -> dict:
    """What a fit against another subtitle means: in_sync, adapted, or rejected with ``why`` = blind (the
    reference can't tell), score (no offset fits) or cut (it fits a part of the film only)."""
    f = {**f, "status": "rejected"}
    if f["why"] == "blind" or f["score"] < thresh:
        return f
    if f["pieces"] < 3:
        return {**f, "why": "blind"}
    fits = sum(1 for d in f["detail"] if d[0] >= 0.3)
    if fits < max(3, 0.6 * f["pieces"]):
        return {**f, "why": "cut" if fits >= 2 else "score"}
    off = [d for d in f["detail"] if abs(d[2]) > subs_fit.NEAR and d[1] - d[0] >= 0.1]
    if len(off) > (1 if f["pieces"] >= 6 else 0) or any(there >= 0.6 and here < 0.4 for here, there, _ in off):
        return {**f, "why": "cut"}
    return _settled(f)


def verdict_audio(f: dict, first: bool = False) -> dict:
    """The same against sampled speech, a rough reference (music and noise count as speech): the offset must
    stand out among all others and each window, on its own, must point to it. ``first``: only the first
    batch was heard, so all of it has to agree closely. Also ``why`` = unsure: fits, but not provably."""
    f = {**f, "status": "rejected"}
    if f["why"] == "blind" or f["pieces"] < 2:
        return {**f, "why": "blind"}
    n = f["pieces"]
    near = sum(1 for d in f["detail"] if abs(d[2]) <= (0.4 if first else subs_fit.NEAR))
    off = sum(1 for d in f["detail"] if abs(d[2]) > subs_fit.NEAR and d[1] - d[0] >= 0.1)
    peak = f["peak"]
    if first:
        return _settled(f) if n >= 3 and near == n and peak >= PEAK_AUDIO else f
    if near >= 3 and near >= 0.6 * n and off <= (1 if near >= 5 else 0) and peak >= PEAK_AUDIO:
        return _settled(f)
    if n >= 4 and near == n and peak >= 3.5 and f["score"] >= 0.4:
        return _settled(f)
    if near >= 2 and not off and peak >= 3.5:
        return {**f, "why": "unsure"}
    return {**f, "why": "cut" if near >= 2 and peak >= PEAK_AUDIO else "score"}


def fit_single(cues, ref: Ref, thresh: float = THRESH_SUB) -> dict:
    """Fit against one reference covering the film (a sidecar / embedded subtitle)."""
    return verdict_sub(subs_fit.fit(cues, [ref], thresh, True), thresh)


def fit_windows(cues, refs: list[Ref], first: bool = False) -> dict:
    """Fit against speech sampled in separate windows; it must hold in each of them."""
    return verdict_audio(subs_fit.fit(cues, refs, 0.3, False), first)


def window_starts(duration: float, n: int = WIN_COUNT, length: int = WIN_LEN) -> list[float]:
    lo, hi = duration * 0.05, duration * 0.95
    n = min(n, int((hi - lo) // length))
    if n < 1:
        return []
    if n == 1:
        return [lo]
    return [lo + i * (hi - lo - length) / (n - 1) for i in range(n)]


def speech_from_silence(stderr: str, length: float, offset: float = 0.0) -> list[tuple[float, float]]:
    """Parse ffmpeg silencedetect output -> speech intervals (shifted by `offset`)."""
    sil: list[list[float]] = []
    for line in stderr.splitlines():
        m = re.search(r"silence_start:\s*(-?[\d.]+)", line)
        if m:
            sil.append([max(0.0, float(m.group(1))), length])
            continue
        m = re.search(r"silence_end:\s*(-?[\d.]+)", line)
        if m and sil:
            sil[-1][1] = float(m.group(1))
    out, t = [], 0.0
    for a, b in sil:
        if a - t >= 0.15:
            out.append((t + offset, a + offset))
        t = max(t, b)
    if length - t >= 0.15:
        out.append((t + offset, length + offset))
    return out


# --------------------------------------------------------------------------- ranking

SOURCES = {"webdl": "web", "web": "web", "webrip": "webrip", "bluray": "bluray", "brrip": "bluray",
           "bdrip": "bluray", "hdtv": "hdtv", "dvdrip": "dvd", "remux": "bluray"}


def _release_info(name: str) -> tuple[set, str, str]:
    n = re.sub(r"web[-. ]dl", "webdl", (name or "").lower())
    toks = {t for t in re.split(r"[^a-z0-9]+", n) if t}
    src = next((SOURCES[t] for t in toks if t in SOURCES), "")
    m = re.search(r"-([a-z0-9]+)(?:\.[a-z0-9]{2,4})?$", n.strip())
    return toks, src, m.group(1) if m else ""


def release_sim(a: str, b: str) -> float:
    """0..1: token overlap, with source tag and release group weighing most."""
    ta, sa, ga = _release_info(a)
    tb, sb, gb = _release_info(b)
    if not ta or not tb:
        return 0.0
    jac = len(ta & tb) / len(ta | tb)
    return 0.4 * jac + 0.3 * (1 if sa and sa == sb else 0) + 0.3 * (1 if ga and ga == gb else 0)


@dataclass
class Cand:
    provider: str
    id: str
    release: str = ""
    fps: float = 0.0
    hi: bool = False
    forced: bool = False
    downloads: int = 0
    hash_match: bool = False
    lang: str = ""
    name: str = ""
    data: dict = field(default_factory=dict)      # what the provider says about it (see subs_match)
    score: float = 0.0


def rank_candidates(cands: list[Cand], release: str, fps: float = 0.0) -> list[Cand]:
    for c in cands:
        c.score = (1000 * c.hash_match + 100 * release_sim(c.release, release)
                   + (5 if fps and c.fps and abs(fps - c.fps) < 0.02 else 0)
                   + 3 * min(c.downloads, 10000) / 10000
                   - 400 * c.hi - 600 * c.forced - 50 * bool(c.data.get("machine")))
    return sorted(cands, key=lambda c: -c.score)


@dataclass
class Video:
    path: str
    title: str = ""
    year: int | None = None
    imdb_id: str = ""
    season: int | None = None
    episode: int | None = None
    release: str = ""
    tmdb_id: str = ""
    absolute: bool = False      # the show's episodes are numbered straight through its seasons
    titles: tuple = ()          # other names of it
    duration: float = 0.0
    fps: float = 0.0
    size: int = 0
    hash: str = ""

    def meta(self) -> dict:
        return {k: getattr(self, k) for k in ("path", "title", "year", "imdb_id", "season",
                                              "episode", "release", "tmdb_id")}


def sha(path: str) -> str:
    return hashlib.sha1(path.encode()).hexdigest()


# --------------------------------------------------------------------------- ffmpeg

def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


async def _run(cmd: list[str], timeout: float, want_stdout=False) -> tuple[int, bytes, str]:
    if shutil.which("nice"):
        cmd = ["nice", "-n", "15", *(["ionice", "-c", "3"] if shutil.which("ionice") else []), *cmd]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise
    return proc.returncode, out, err.decode("utf-8", "replace")


async def probe(path: str) -> dict:
    """{duration, fps, audio: [codes], subs: [(rel_index, codec, lang)]}; {} without ffprobe."""
    if not shutil.which("ffprobe"):
        return {}
    try:
        rc, out, _ = await _run(["ffprobe", "-v", "error", "-show_entries",
                                 "format=duration:stream=index,codec_type,codec_name,r_frame_rate,channels"
                                 ":stream_tags=language", "-of", "json", path], 60)
        info = json.loads(out or b"{}")
    except Exception as err:
        log.debug("ffprobe %s: %s", path, err)
        return {}
    res = {"duration": 0.0, "fps": 0.0, "audio": [], "channels": [], "subs": []}
    with contextlib.suppress(KeyError, TypeError, ValueError):
        res["duration"] = float(info["format"]["duration"])
    n_sub = 0
    for s in info.get("streams", []):
        lang = (s.get("tags") or {}).get("language", "").lower()
        lang = LANG3.get(lang, lang)
        kind = s.get("codec_type")
        if kind == "video" and not res["fps"]:
            with contextlib.suppress(ValueError, ZeroDivisionError):
                a, _, b = s.get("r_frame_rate", "0/1").partition("/")
                res["fps"] = float(a) / float(b or 1)
        elif kind == "audio":
            res["audio"].append(lang)
            res["channels"].append(s.get("channels") or 0)
        elif kind == "subtitle":
            if s.get("codec_name") in ("subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"):
                res["subs"].append((n_sub, s["codec_name"], lang))
            n_sub += 1
    return res


async def extract_embedded(path: str, idx: int) -> str:
    rc, out, err = await _run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", f"0:s:{idx}",
                               "-f", "srt", "-"], 300, True)
    if rc != 0:
        raise RuntimeError(err.strip()[-200:])
    return decode_text(out)


async def sample_window(path: str, start: float, center: bool) -> list[tuple[float, float]] | None:
    """Speech in WIN_LEN seconds of the first audio track (input seeking: only that part is read).
    Films keep the dialogue in the centre channel, away from most of the music. The sound is reduced to
    8 kHz mono before the silence detector, which otherwise costs more than the decoding."""
    mix = "pan=mono|c0=FC,aresample=8000" if center else "aresample=8000:ochl=mono"
    try:
        rc, _, err = await _run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-ss", f"{start:.2f}", "-t", str(WIN_LEN), "-i", path,
             "-map", "0:a:0", "-vn", "-sn", "-af", f"{mix},{SPEECH_FILTER}", "-f", "null", "-"], 120)
    except asyncio.TimeoutError:
        log.debug("speech window at %.0fs timed out", start)
        return None
    if rc != 0:
        log.debug("speech window at %.0fs: %s", start, err.strip()[-200:])
        return None
    return speech_from_silence(err, WIN_LEN, start)


class Speech:
    """Speech windows of one video, decoded a batch at a time and remembered."""

    def __init__(self, path: str, duration: float, store: subs_ref.RefStore, known: dict | None = None,
                 center=True, width: int = 3):
        self.path, self.store, self.center = path, store, center
        self.width = asyncio.Semaphore(width)
        self.starts = window_starts(duration)
        self.found: dict[str, list] = dict(known or {})
        self.lock = asyncio.Lock()

    def batches(self) -> list[list[int]]:
        out = [[i for i in b if i < len(self.starts)] for b in WIN_BATCHES]
        return [b for b in out if b]

    def ready(self, upto: int) -> bool:
        return all(str(i) in self.found for b in self.batches()[:upto] for i in b)

    async def sample(self, upto: int, on_window=None) -> list[Ref]:
        """The windows of the first ``upto`` batches."""
        async with self.lock:
            want = [i for b in self.batches()[:upto] for i in b]
            todo = [i for i in want if str(i) not in self.found]
            if todo:
                left = [len(todo)]
                if on_window:
                    on_window(len(want) - left[0], len(want))

                async def one(i):
                    async with self.width:
                        iv = await sample_window(self.path, self.starts[i], self.center)
                    if iv is not None:
                        self.found[str(i)] = [[round(a, 2), round(b, 2)] for a, b in iv]
                    left[0] -= 1
                    if on_window:
                        on_window(len(want) - left[0], len(want))
                tasks = [asyncio.ensure_future(one(i)) for i in todo]
                try:
                    await asyncio.gather(*tasks)
                finally:
                    for t in tasks:
                        t.cancel()
                await asyncio.to_thread(self.store.save, self.path, audio=self.found)
        return [Ref([tuple(x) for x in self.found[str(i)]], self.starts[i], self.starts[i] + WIN_LEN)
                for i in want if str(i) in self.found]


# --------------------------------------------------------------------------- providers

def _imdb_num(imdb: str) -> str:
    return re.sub(r"\D", "", imdb or "")


class QuotaError(RuntimeError):
    """No downloads left today."""


class Providers:
    """The online sources; every call may raise, the caller moves on to the next provider."""

    def __init__(self, cfg: dict, store, lang: str):
        self.store = store
        self.lang = lang
        self.os_key = (cfg.get("opensubtitles_api_key") or "").strip()
        self.os_user = (cfg.get("opensubtitles_username") or "").strip()
        self.os_pass = cfg.get("opensubtitles_password") or ""
        self.subdl_key = (cfg.get("subdl_api_key") or "").strip()
        self.session: aiohttp.ClientSession | None = None
        self._token: str | None = None

    def configured(self) -> list[str]:
        return (["opensubtitles"] if self.os_key else []) + (["subdl"] if self.subdl_key else [])

    async def open(self):
        self.session = aiohttp.ClientSession(timeout=TIMEOUT, headers={"User-Agent": UA})

    async def close(self):
        if self.session:
            await self.session.close()

    async def search(self, v: Video, lang: str | None = None) -> list[Cand]:
        """Every configured provider, side by side."""
        lang = lang or self.lang

        async def one(name, fn):
            try:
                got = await fn(v, lang)
            except Exception as err:
                log.warning("subtitles: %s search failed: %s", name, err or type(err).__name__)
                return []
            for c in got:
                c.lang = lang
            log.debug("%s: %d candidates for %s", name, len(got), Path(v.path).name)
            return got
        fns = {"opensubtitles": self._os_search, "subdl": self._subdl_search}
        found = await asyncio.gather(*(one(n, fns[n]) for n in self.configured()))
        return [c for part in found for c in part]

    async def download(self, c: Cand) -> bytes:
        fn = {"opensubtitles": self._os_download, "subdl": self._subdl_download}[c.provider]
        return await fn(c)

    async def _get(self, url: str, **kw) -> bytes:
        async with self.session.get(url, **kw) as r:
            r.raise_for_status()
            return await r.read()

    # -- OpenSubtitles.com ---------------------------------------------------------

    OS = "https://api.opensubtitles.com/api/v1"

    def os_quota(self) -> dict:
        """{limit, remaining, reset, until}: what we know of today's OpenSubtitles downloads."""
        q = self.store.get(QUOTA_KEY) or {}
        now = time.time()
        limit = q.get("limit") or OS_FREE_LIMIT
        remaining = q.get("remaining")
        if remaining is None or now >= (q.get("reset") or 0):
            remaining = limit
        until = q.get("until") or 0
        if now < until:
            remaining = 0
        return {"limit": limit, "remaining": max(0, remaining), "reset": q.get("reset") or until, "until": until}

    def os_left(self, prio: int = MANUAL) -> int:
        """Downloads a job of this urgency may still spend today. Retries and the scan leave some for
        new films and for the app; what is left in the last hour before the reset is free for all."""
        q = self.os_quota()
        keep = {RETRY: 2, SCAN: max(3, q["limit"] // 4)}.get(prio, 0)
        if 0 < q["reset"] - time.time() < 3600:
            keep = 0
        return max(0, q["remaining"] - keep)

    def os_quota_left(self) -> bool:
        return self.os_left() > 0

    def _os_headers(self) -> dict:
        h = {"Api-Key": self.os_key, "Content-Type": "application/json", "Accept": "application/json"}
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    async def _os_login(self):
        if not (self.os_user and self.os_pass):
            return
        async with self.session.post(f"{self.OS}/login", headers=self._os_headers(),
                                     json={"username": self.os_user, "password": self.os_pass}) as r:
            r.raise_for_status()
            d = await r.json(content_type=None)
            self._token = d.get("token")
            limit = (d.get("user") or {}).get("allowed_downloads")
            if isinstance(limit, int) and limit > 0 and limit != self.os_quota()["limit"]:
                q = self.store.get(QUOTA_KEY) or {}
                self.store.set(QUOTA_KEY, {**q, "limit": limit, "remaining": None})

    async def _os_json(self, method: str, path: str, **kw) -> dict:
        for attempt in (0, 1, 2):
            if not self._token and self.os_user and self.os_pass:
                await self._os_login()
            async with self.session.request(method, f"{self.OS}{path}", headers=self._os_headers(),
                                            **kw) as r:
                if r.status == 401 and attempt == 0:
                    self._token = None
                    if self.os_user:
                        continue
                if r.status == 429 and attempt < 2:      # too fast, not used up
                    await asyncio.sleep(2)
                    continue
                if r.status == 406 and path == "/download":
                    d = {}
                    with contextlib.suppress(Exception):
                        d = await r.json(content_type=None)
                    self._os_exhausted(d.get("reset_time_utc"))
                    raise QuotaError(_("OpenSubtitles daily quota used up"))
                r.raise_for_status()
                return await r.json(content_type=None)
        return {}

    @staticmethod
    def _reset_time(reset: str | None) -> float | None:
        with contextlib.suppress(ValueError, AttributeError):
            t = datetime.fromisoformat(reset.replace("Z", "+00:00"))
            return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()
        return None

    def _os_exhausted(self, reset: str | None):
        until = self._reset_time(reset)
        if not until or until < time.time():
            now = datetime.now(timezone.utc)
            until = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0).timestamp()
        self.store.set(QUOTA_KEY, {**(self.store.get(QUOTA_KEY) or {}), "until": until, "reset": until, "remaining": 0})
        log.info("OpenSubtitles download quota used up; pausing until %s",
                 datetime.fromtimestamp(until).isoformat(timespec="minutes"))

    async def _os_search(self, v: Video, lang: str) -> list[Cand]:
        imdb, tmdb = _imdb_num(v.imdb_id), _imdb_num(v.tmdb_id)
        episode = v.season is not None and v.episode is not None
        base = {"languages": lang}
        if v.hash:
            base["moviehash"] = v.hash
        if episode:
            base["season_number"], base["episode_number"] = v.season, v.episode
        got = []
        if imdb or tmdb:
            key = "imdb_id" if imdb else "tmdb_id"
            got = await self._os_query({**base, f"parent_{key}" if episode else key: imdb or tmdb})
        if not got and v.title:
            got = await self._os_query({**base, "query": v.title, **({"year": v.year} if v.year and not episode else {})})
        return got

    async def _os_query(self, params: dict) -> list[Cand]:
        data = await self._os_json("GET", "/subtitles", params=dict(sorted(params.items())))
        out = []
        for it in data.get("data", []):
            a = it.get("attributes") or {}
            files = a.get("files") or []
            if not files:
                continue
            f = a.get("feature_details") or {}
            about = {"type": str(f.get("feature_type") or "").lower(), "title": f.get("title") or f.get("movie_name"),
                     "year": f.get("year"), "imdb_id": f.get("imdb_id"), "tmdb_id": f.get("tmdb_id"),
                     "season": f.get("season_number"), "episode": f.get("episode_number"),
                     "parent_imdb_id": f.get("parent_imdb_id"), "parent_tmdb_id": f.get("parent_tmdb_id"),
                     "parts": a.get("nb_cd") or len(files),
                     "machine": bool(a.get("ai_translated") or a.get("machine_translated"))}
            out.append(Cand("opensubtitles", str(files[0].get("file_id")),
                            release=a.get("release") or "", name=files[0].get("file_name") or "",
                            fps=float(a.get("fps") or 0),
                            hi=bool(a.get("hearing_impaired")), forced=bool(a.get("foreign_parts_only")),
                            downloads=int(a.get("download_count") or 0),
                            hash_match=bool(a.get("moviehash_match")),
                            data={k: x for k, x in about.items() if x}))
        return out

    async def _os_download(self, c: Cand) -> bytes:
        if not self.os_quota_left():
            raise QuotaError(_("OpenSubtitles daily quota used up"))
        d = await self._os_json("POST", "/download", json={"file_id": int(c.id), "sub_format": "srt"})
        left = d.get("remaining")
        if isinstance(left, int):
            old, used = self.os_quota(), d.get("requests")
            limit = used + left if isinstance(used, int) and used > 0 and left >= 0 else old["limit"]
            reset = self._reset_time(d.get("reset_time_utc")) or time.time() + 86400
            self.store.set(QUOTA_KEY, {"limit": limit, "remaining": max(0, left), "reset": reset})
            if left <= 0:
                self._os_exhausted(d.get("reset_time_utc"))
        if not d.get("link"):
            raise RuntimeError(d.get("message") or _("no download link"))
        return await self._get(d["link"])

    # -- SubDL ---------------------------------------------------------------------

    async def _subdl_search(self, v: Video, lang: str) -> list[Cand]:
        imdb = _imdb_num(v.imdb_id)
        params = {"api_key": self.subdl_key, "languages": lang.upper(),
                  "type": "tv" if v.season is not None else "movie"}
        if imdb:
            params["imdb_id"] = f"tt{imdb}"
        elif v.tmdb_id:
            params["tmdb_id"] = _imdb_num(v.tmdb_id)
        elif v.title:
            params["film_name"] = v.title
            if v.year:
                params["year"] = v.year
        else:
            return []
        if v.season is not None:
            params["season_number"] = v.season
            if v.episode is not None:
                params["episode_number"] = v.episode
        data = json.loads(await self._get("https://api.subdl.com/api/v1/subtitles", params=params))
        if data.get("status") is False and data.get("error") != "no subtitles found":
            raise RuntimeError(data.get("message") or data.get("error") or "SubDL error")
        out = []
        for it in data.get("subtitles", []):
            if it.get("url"):
                out.append(Cand("subdl", it["url"], release=it.get("release_name") or it.get("name") or "",
                                name=it.get("name") or "", hi=bool(it.get("hi")),
                                downloads=int(it.get("downloads") or it.get("download_count") or 0),
                                data={k: it[k] for k in ("season", "episode") if it.get(k)}
                                if not it.get("full_season") else {"pack": True}))
        return out

    async def _subdl_download(self, c: Cand) -> bytes:
        return await self._get("https://dl.subdl.com" + c.id)


# --------------------------------------------------------------------------- manager

class Subtitles:
    def __init__(self, plugin, cfg: dict):
        self.plugin = plugin
        self.hub = plugin.hub
        self.store = plugin.hub.store
        c = cfg.get("subtitles") or {}
        self.enabled = bool(c.get("enabled", True))
        langs = cfg.get("languages") or ["it", "en"]
        self.lang = (langs[0] if langs else "it").lower()
        self.movies_dir = cfg.get("movies_dir", "")
        self.series_dir = cfg.get("series_dir", "")
        self.cfg = c
        self.providers = Providers(c, self.store, self.lang)
        self.queue = JobQueue()
        self._running: set[str] = set()
        self.progress: dict[str, dict] = {}      # what each queued or running job is doing (memory only)
        self._probes: OrderedDict = OrderedDict()
        dd = getattr(self.hub, "data_dir", None)
        self.refs = subs_ref.RefStore(dd)
        self.orig_dir = Path(dd) / "subs-orig" if dd else None
        self._tsession: aiohttp.ClientSession | None = None
        self._translators: dict[str, object] = {}

    async def open(self):
        if self.enabled:
            await self.providers.open()

    async def close(self):
        await self.providers.close()
        if self._tsession:
            await self._tsession.close()

    def status(self) -> dict:
        return {"enabled": self.enabled, "language": self.lang,
                "providers": self.providers.configured() if self.enabled else [],
                "translators": self.translator_names() if self.enabled else [],
                "ffmpeg": have_ffmpeg()}

    # -- translators ---------------------------------------------------------------------

    def translator_names(self) -> list[str]:
        out = []
        if (self.cfg.get("deepl_api_key") or "").strip():
            out.append("deepl")
        if (self.cfg.get("anthropic_api_key") or "").strip():
            out.append("claude")
        pref = (self.cfg.get("translator") or "auto").lower()
        if pref in out:  # the preferred one first
            out.remove(pref)
            out.insert(0, pref)
        return out

    def translator(self, name: str | None = None):
        """A DeepL / Claude client, or None when that provider has no key."""
        names = self.translator_names()
        name = name or (names[0] if names else None)
        if name not in names:
            return None
        if name not in self._translators:
            if not self._tsession:
                self._tsession = aiohttp.ClientSession(headers={"User-Agent": UA})
            self._translators[name] = (
                T.DeepL(self.cfg["deepl_api_key"], self.store, self._tsession) if name == "deepl" else
                T.Claude(self.cfg["anthropic_api_key"], self.cfg.get("claude_model") or "claude-haiku-5-5",
                         self.store, self._tsession))
        return self._translators[name]

    # -- state ----------------------------------------------------------------------

    def state(self, path: str) -> dict | None:
        return self.store.get(f"media.subs.{sha(path)}")

    def _set(self, v: Video, **kw) -> dict:
        st = {**(self.state(v.path) or {}), "path": v.path, **kw}
        self.store.set(f"media.subs.{sha(v.path)}", st)
        return st

    def view(self, path: str) -> dict | None:
        """The state for the app: with the live progress, and without a "running" left by a restart."""
        st = self.state(path)
        if path in self._running:
            return {**(st or {"path": path, "status": "searching"}), "progress": self._progress(path)}
        if not st:
            return None
        if st.get("status") == "searching":
            st = {**st, "status": "none"}
        if (st.get("job") or {}).get("phase") == "running":
            st = {**st, "job": {**st["job"], "phase": "done", "ok": False,
                                "message": _("interrupted by a restart: try again")}}
        return st

    def _progress(self, path: str) -> dict:
        p = dict(self.progress.get(path) or {"stage": "wait"})
        p["seconds"] = int(time.time() - p.pop("since", time.time()))
        return p

    def _stage(self, v: Video, stage: str, **kw) -> None:
        """stage: wait | search | download | reference | audio | check | write | translate"""
        p = self.progress.get(v.path) or {"since": time.time()}
        keep = {k: p[k] for k in ("since", "kind", "try", "tries") if k in p}
        self.progress[v.path] = {**keep, "stage": stage, **kw}

    def allowed(self, path: str) -> bool:
        return any(_is_within(path, r) for r in (self.movies_dir, self.series_dir))

    def videos_in(self, path: str) -> list[str]:
        if os.path.isdir(path):
            return sorted(p for p, _, _ in _videos(path, 3))
        return [path] if Path(path).suffix.lower() in VIDEO_EXT else []

    # -- entry points -----------------------------------------------------------------

    def wanted_audio(self, audio) -> bool:
        """True when the release audio is known and already has the wanted language."""
        return bool(audio) and self.lang in audio

    def on_imported(self, row: dict, targets: list[str]) -> None:
        if not self.enabled:
            return
        data = row.get("data") or {}
        if self.wanted_audio(data.get("audio")):
            return
        for t in targets:
            if Path(t).suffix.lower() not in VIDEO_EXT:
                continue
            p = parse(Path(t).name)
            v = Video(t, title=data.get("title") or row.get("title") or "",
                      year=row.get("year"), imdb_id=data.get("imdb_id") or "",
                      season=p.season if p.season is not None else row.get("season"),
                      episode=p.episode if p.episode is not None else row.get("episode"),
                      release=row.get("name") or "")
            self.spawn(v, check_audio=not data.get("audio"))

    def spawn(self, v: Video, check_audio=False, manual=False):
        if v.path in self._running:
            if manual:
                self.queue.promote(v.path)
            return
        self._running.add(v.path)
        self._set(v, status="searching", message="", checked_at=time.time())
        if manual:
            self._job(v, kind="auto", phase="running", message="")
        else:       # a restart in the middle must not lose it
            self._add_pending(v, time.time() + 600, check=check_audio)
        self._begin(v, "auto")
        self.hub.spawn(self._guard(v, check_audio, MANUAL if manual else IMPORT), "subtitles")

    def _begin(self, v: Video, kind: str) -> None:
        self.progress[v.path] = {"kind": kind, "stage": "wait", "since": time.time()}

    def _end(self, v: Video) -> None:
        self._running.discard(v.path)
        self.progress.pop(v.path, None)

    def _slot(self, v: Video, prio: int):
        return self.queue.slot(prio, v.path, lambda label: self._stage(v, "wait", behind=Path(label).stem))

    async def _guard(self, v: Video, check_audio: bool, prio: int):
        before = self.state(v.path)
        try:
            async with self._slot(v, prio) as job:
                st = await self.fetch(v, check_audio=check_audio, prio=prio, job=job)
        except Preempted:
            log.info("subtitles: %s gives way to a more urgent job", Path(v.path).name)
            self._add_pending(v, time.time() + 300)
            self._restore_state(v, before)
        except asyncio.CancelledError:      # the plugin stops
            self._restore_state(v, before)
            raise
        except Exception as err:
            log.exception("subtitle job for %s failed", v.path)
            st = self._set(v, status="error", message=str(err) or type(err).__name__, checked_at=time.time())
            if prio == MANUAL:
                self._job(v, phase="done", ok=False, message=st["message"])
        else:
            if prio == MANUAL:
                self._job(v, phase="done", ok=st.get("status") in OK_STATUS, outcome=st.get("status"),
                          offset=st.get("offset"), message=st.get("message") or st.get("search_message") or "")
        finally:
            self._end(v)

    def _restore_state(self, v: Video, before: dict | None) -> None:
        """An interrupted search leaves no trace, except the candidates it has already ruled out."""
        now = self.state(v.path) or {}
        if now.get("status") != "searching":
            return
        if before is None and not now.get("rejected"):
            self.store.delete(f"media.subs.{sha(v.path)}")
            return
        keep = {k: now[k] for k in ("rejected", "judge", "options") if k in now}
        st = {**(before or {"path": v.path, "status": "none"}), **keep}
        if st.get("status") == "searching":
            st["status"] = "none"
        self.store.set(f"media.subs.{sha(v.path)}", st)

    # -- retries ----------------------------------------------------------------------

    def _pending(self) -> dict:
        return self.store.get("media.subs.pending") or {}

    def _add_pending(self, v: Video, again: float, check: bool | None = None):
        p = self._pending()
        old = p.get(sha(v.path)) or {}
        p[sha(v.path)] = {**v.meta(), "since": old.get("since") or time.time(), "next": again,
                          "check": bool(old.get("check") if check is None else check)}
        self.store.set("media.subs.pending", p)

    def _drop_pending(self, v: Video):
        p = self._pending()
        if p.pop(sha(v.path), None) is not None:
            self.store.set("media.subs.pending", p)

    async def retry(self):
        """Called every few minutes: look again for the videos whose time has come."""
        if not self.enabled:
            return
        for key, m in list(self._pending().items()):
            if (time.time() - m.get("since", 0) > RETRY_DAYS * 86400
                    or not await asyncio.to_thread(os.path.exists, m["path"])):
                p = self._pending()
                p.pop(key, None)
                self.store.set("media.subs.pending", p)
                continue
            if m.get("next", 0) > time.time() or m["path"] in self._running:
                continue
            v = Video(**{k: m.get(k) for k in Video(m["path"]).meta()})
            v.title, v.imdb_id, v.release, v.tmdb_id = v.title or "", v.imdb_id or "", v.release or "", v.tmdb_id or ""
            self._add_pending(v, time.time() + RETRY_EVERY)
            self._running.add(v.path)
            self._begin(v, "auto")
            await self._guard(v, bool(m.get("check")), RETRY)

    # -- the job ------------------------------------------------------------------------

    def target_path(self, v: Video, lang: str | None = None) -> str:
        return str(Path(v.path).with_suffix("")) + f".{lang or self.lang}.srt"

    def existing_sub(self, v: Video, lang: str | None = None) -> str | None:
        lang = lang or self.lang
        p = Path(v.path)
        try:
            names = os.listdir(p.parent)
        except OSError:
            return None
        for n in sorted(names):
            if not n.startswith(p.stem + ".") or Path(n).suffix.lower() not in SUB_EXTS:
                continue
            tags = n[len(p.stem) + 1:].lower().rsplit(".", 1)[0].split(".")
            if lang in tags and "forced" not in tags:
                return str(p.parent / n)
        return None

    def other_sidecars(self, v: Video, all_langs=False) -> list[str]:
        p = Path(v.path)
        out = []
        with contextlib.suppress(OSError):
            for n in sorted(os.listdir(p.parent)):
                if n.startswith(p.stem + ".") and n.lower().endswith(".srt"):
                    tags = n[len(p.stem) + 1:-4].lower().split(".")
                    if (all_langs or self.lang not in tags) and "forced" not in tags:
                        out.append(str(p.parent / n))
        return sorted(out, key=lambda n: ".en." not in n.lower())

    def _ours(self, prev: dict, old: str | None, target: str) -> bool:
        """The file at ``target`` is one we wrote and nobody has replaced since (sync I/O)."""
        if not old or old != target or not (prev.get("written") or prev.get("translated")):
            return False
        want = prev.get("sha")
        if want:
            try:
                return hashlib.sha1(Path(target).read_bytes()).hexdigest() == want
            except OSError:
                return False
        return True

    async def probe(self, path: str) -> dict:
        """ffprobe takes seconds on a Pi: remembered while the file stays the same."""
        try:
            st = await asyncio.to_thread(os.stat, path)
        except OSError:
            return {}
        key = (path, st.st_size, st.st_mtime)
        if key not in self._probes:
            info = await probe(path)
            if not info:
                return {}
            self._probes[key] = info
            while len(self._probes) > 64:
                self._probes.popitem(last=False)
        return self._probes[key]

    async def prepare(self, v: Video):
        """Duration / frame rate (ffprobe), size, OpenSubtitles hash, and who this is in the library."""
        if v.duration and v.hash:
            return

        def look():
            with contextlib.suppress(OSError):
                v.size = os.path.getsize(v.path)
                v.hash = osdb_hash(v.path)
            self._identify(v)
        info, _done = await asyncio.gather(self.probe(v.path), asyncio.to_thread(look))
        v.duration, v.fps = info.get("duration", 0.0), info.get("fps", 0.0)

    def _identify(self, v: Video) -> None:
        """Ids from the library's own match: searching by id instead of by name is what keeps
        "Hannah Montana: The Movie" out of the results for a Naruto film (thread)."""
        ups = [v.path, *map(str, Path(v.path).parents)][:4]
        marks = ",".join("?" * len(ups))
        table = "media_lib_shows" if v.season is not None else "media_lib_movies"
        try:
            rows = self.store.query(f"SELECT path, title, year, meta_id FROM {table} WHERE path IN ({marks})", tuple(ups))
        except Exception:       # no library (yet)
            return
        if not rows:
            return
        r = max(rows, key=lambda x: len(x["path"]))
        kind, _sep, num = str(r["meta_id"] or "").rpartition(":")
        if kind == "tmdb" and num.isdigit():
            v.tmdb_id = v.tmdb_id or num
        elif not kind and num.startswith("tt"):
            v.imdb_id = v.imdb_id or num
        v.titles = tuple(t for t in (r["title"], *v.titles) if t and t != v.title)
        v.title = v.title or r["title"] or ""
        if v.season is not None:
            first = {e["season"]: (e["lo"], e["hi"]) for e in self.store.query(
                "SELECT season, min(episode) lo, max(episode) hi FROM media_lib_episodes "
                "WHERE show_path=? AND season>0 GROUP BY season", (r["path"],))}
            later = [s for s in first if s > 1]
            v.absolute = (any(s - 1 in first and first[s][0] == first[s - 1][1] + 1 for s in later)
                          and all(first[s][0] > 1 for s in later))

    async def candidates(self, v: Video, lang: str | None = None) -> tuple[list[Cand], int]:
        """(worth a download, best first; how many were for something else)."""
        found = await self.providers.search(v, lang)
        good = []
        for c in found:
            c.data["why"] = subs_match.mismatch(v, c)
            if not c.data["why"]:
                good.append(c)
        if len(good) < len(found):
            log.info("subtitles: %s: %d of %d results are for something else (%s)", Path(v.path).name,
                     len(found) - len(good), len(found),
                     ", ".join(sorted({c.data["why"] for c in found if c.data["why"]})))
        return rank_candidates(good, v.release or Path(v.path).stem, v.fps), len(found) - len(good)

    async def raw(self, c: Cand) -> bytes:
        """The downloaded file; one we already have is not paid for twice."""
        data = await asyncio.to_thread(self.refs.download, c.provider, c.id)
        if data is None:
            data = await self.providers.download(c)
            await asyncio.to_thread(self.refs.keep_download, c.provider, c.id, data)
        return data

    async def _affordable(self, c: Cand, prio: int) -> bool:
        return (c.provider != "opensubtitles" or self.providers.os_left(prio) > 0
                or await asyncio.to_thread(self.refs.download, c.provider, c.id) is not None)

    async def fetch(self, v: Video, check_audio=False, prio: int = IMPORT, job=None) -> dict:
        now = time.time
        manual, scan = prio == MANUAL, prio == SCAN
        uncut = job.uncut if job else contextlib.nullcontext
        target = self.target_path(v)
        old = await asyncio.to_thread(self.existing_sub, v)
        prev = self.state(v.path) or {}
        ours = await asyncio.to_thread(self._ours, prev, old, target)
        translated = ours and bool(prev.get("translated"))  # a machine translation: keep looking
        if old and not ours:
            self._drop_pending(v)
            return self._set(v, status="found", provider="", message=_("a subtitle already exists"),
                             checked_at=now(), written=False, translated=None)
        self._stage(v, "search")
        await self.prepare(v)
        info = await self.probe(v.path)
        if check_audio and not manual and self.lang in info.get("audio", []):
            self._drop_pending(v)
            return self._set(v, status="skipped", message=_("audio already has the language"),
                             checked_at=now())
        if (check_audio or scan) and not manual and any(lang == self.lang for _i, _c, lang in info.get("subs", [])):
            self._drop_pending(v)
            return self._set(v, status="skipped", message=_("an embedded subtitle has the language"),
                             checked_at=now())
        if not translated:
            self._set(v, status="searching", message="", checked_at=now())

        miss = lambda msg, **kw: self._miss(v, msg, keep=translated, scan=scan, **kw)  # noqa: E731
        if not self.providers.configured():
            return miss(_("add an OpenSubtitles or SubDL API key in Settings → Media"))
        cands, others = await self.candidates(v)
        if not cands:
            return miss(_("only subtitles for other films or versions were found") if others
                        else _("no subtitles found online"))
        # verdicts of an older checker don't count: it refused subtitles that do fit
        rejected = set(prev.get("rejected") or []) if prev.get("judge") == JUDGE else set()
        fresh = [c for c in cands if f"{c.provider}:{c.id}" not in rejected]
        if not fresh:
            return miss(_("nothing new since the last search"))
        payable = [c for c in fresh if await self._affordable(c, prio)]
        if not payable:
            return miss(self._quota_text(), blocked=True)
        # the reference takes the longest: have it ready while the first candidate downloads
        cache: dict = {"hurry": prio <= IMPORT}
        ahead = asyncio.ensure_future(self._reference(v, payable[0], cache))
        try:
            return await self._try(v, payable, len(fresh), prio, prev, rejected, cache, miss, uncut, bool(old))
        finally:
            ahead.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ahead

    async def _try(self, v, payable, fresh, prio, prev, rejected, cache, miss, uncut, had_file) -> dict:
        """Download and check candidates, best first, until one passes."""
        last, tried, blocked, blind = _("no candidate passed the checks"), 0, False, False
        options = [o for o in prev.get("options") or [] if isinstance(o, dict)]
        for c in payable:
            if tried >= MAX_TRIES:
                break
            if not await self._affordable(c, prio):
                blocked = True
                continue
            tried += 1
            self.progress.get(v.path, {}).update({"try": tried, "tries": min(MAX_TRIES, len(payable))})
            self._stage(v, "download")
            try:
                with uncut():
                    raw = await self.raw(c)
                srt = extract_srt(raw, v.season, v.episode)
                if not srt:
                    last = _("download had no usable .srt")
                    rejected.add(f"{c.provider}:{c.id}")
                    continue
                res = await self._check(v, c, decode_text(srt), cache)
            except Preempted:
                raise
            except QuotaError as err:
                blocked, last = True, str(err)
                continue
            except Exception as err:
                log.warning("subtitles: %s %s failed: %s", c.provider, c.id, err or type(err).__name__)
                last = f"{c.provider}: {err or type(err).__name__}"
                continue
            if res.get("reject"):
                last = res["reject"]
                rejected.add(f"{c.provider}:{c.id}")
                if res.get("choice"):
                    options = [o for o in options if (o.get("provider"), o.get("id")) != (c.provider, c.id)]
                    options.append({"provider": c.provider, "id": c.id, "release": c.release or c.name, "lang": self.lang,
                                    "score": res.get("score") or 0, "why": last, "hi": c.hi})
                    options = sorted(options, key=lambda o: -o["score"])[:KEEP_OPTIONS]
                self._set(v, rejected=sorted(rejected)[-50:], judge=JUDGE, options=options)
                log.info("subtitles: rejected %s %s for %s: %s", c.provider, c.release,
                         Path(v.path).name, last)
                if res.get("blind"):        # the next one could not be judged either: don't spend a download on it
                    blind = True
                    break
                continue
            with contextlib.suppress(Preempted), uncut():
                self._stage(v, "write")
                digest = await self._commit(v, self.lang, res["text"], backup=had_file)
                st = self._saved(v, c, res, digest)
            await self._notify(v, st)
            return st
        if blocked:
            return miss(self._quota_text(), blocked=True)
        return miss(last, blind=blind, more=max(0, fresh - tried))

    def _saved(self, v: Video, c: Cand, res: dict, digest: str) -> dict:
        st = self._set(v, status=res["status"], provider=c.provider, release=c.release,
                       score=res.get("score"), offset=round(res.get("offset", 0.0), 2),
                       scale=round(res.get("scale", 1.0), 5), checked_at=time.time(), written=True,
                       sha=digest, translated=None, message=res.get("note", ""), options=[],
                       blocked_until=None, more=0, search_message="")
        self._drop_pending(v)
        return st

    def _quota_text(self) -> str:
        until = self.providers.os_quota()["reset"]
        if until <= time.time():
            return _("OpenSubtitles daily quota used up")
        return _("OpenSubtitles daily limit reached: Casa tries again after {time}",
                 time=datetime.fromtimestamp(until).strftime("%H:%M"))

    def _miss(self, v: Video, msg: str, keep=False, scan=False, blocked=False, blind=False, more=0) -> dict:
        """No real subtitle this time. ``keep``: the file on disk is a translation, which stays (and
        stays marked translated). ``scan``: the library scan does its own re-checks, no retry queue.
        ``blocked``: only the daily limit was in the way. ``blind``: no way to check the timing here."""
        until = max(self.providers.os_quota()["reset"], time.time() + 900) + 60 if blocked else None
        if blind:
            self._drop_pending(v)
        elif not scan:
            self._add_pending(v, until or time.time() + RETRY_EVERY)
        kw = {"blocked_until": until, "more": more, "checked_at": time.time()}
        if keep:
            return self._set(v, search_message=msg, **kw)
        return self._set(v, status="not_found", message=msg, **kw)

    async def _notify(self, v: Video, st: dict):
        what = v.title or Path(v.path).stem
        if v.season is not None and v.episode is not None:
            what += f" S{v.season:02d}E{v.episode:02d}"
        names = {"it": _("Italian"), "en": _("English"), "es": _("Spanish"), "fr": _("French"),
                 "de": _("German"), "pt": _("Portuguese")}
        lang = names.get(self.lang, self.lang.upper())
        note = {"adapted": _("Timing adjusted to the video. Choose them in Infuse."),
                "unverified": _("Timing not checked: if they're off, tell Casa from the film's page.")
                }.get(st["status"], _("In sync with the video. Choose them in Infuse."))
        with contextlib.suppress(Exception):
            await self.hub.notify.send(_("{lang} subtitles ready: {what}", lang=lang, what=what), note,
                                       tag="subtitles")

    @staticmethod
    def _write(target: str, text: str):
        tmp = f"{target}.tmp{os.getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise

    def _backup(self, v: Video, target: str, overwrite: bool) -> bool:
        """Copy the file about to be replaced to the hub's data dir (never onto the NAS)."""
        if not self.orig_dir or not os.path.exists(target):
            return False
        dest = self.orig_dir / sha(v.path) / Path(target).name
        if dest.exists() and not overwrite:
            return True
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(target, dest)
        return True

    def has_backup(self, v: Video, target: str) -> bool:
        return bool(self.orig_dir and (self.orig_dir / sha(v.path) / Path(target).name).exists())

    async def _commit(self, v: Video, lang: str, text: str, backup=False, overwrite_backup=True,
                      target: str | None = None) -> str:
        """Write the subtitle next to the video (off the event loop); returns the sha1 of the text."""
        target = target or self.target_path(v, lang)

        def work():
            if backup:
                with contextlib.suppress(OSError):
                    self._backup(v, target, overwrite_backup)
            self._write(target, text)
        await asyncio.to_thread(work)
        return hashlib.sha1(text.encode("utf-8")).hexdigest()

    # -- validation -----------------------------------------------------------------------

    async def _check(self, v: Video, c: Cand, text: str, ref_cache: dict, lang: str | None = "",
                     force: bool = False) -> dict:
        """Validate and, if needed, re-time a candidate. ``lang``: the language it must be (default the
        wanted one, None = don't check). ``force``: the user insists: keep the text as it is, unchecked."""
        cues = await asyncio.to_thread(parse_srt, text)
        if force and cues:
            return {"status": "unverified", "scale": 1.0, "offset": 0.0, "score": None,
                    "text": format_srt(cues), "note": _("your choice, timing not verified")}
        return await self._check_strict(v, c, cues, ref_cache, self.lang if lang == "" else lang)

    async def _check_strict(self, v: Video, c: Cand, cues: list, ref_cache: dict, lang: str | None) -> dict:
        need = 20 if v.season is not None else 50
        if len(cues) < need:
            return {"reject": _("only {n} cues", n=len(cues))}
        if lang and not language_ok(" ".join(t for _a, _b, t in cues), lang):
            return {"reject": _("wrong language")}
        if v.duration and cues[-1][1] > v.duration * 1.06 + 60:
            return {"reject": _("longer than the video")}
        if v.duration and (cues[-1][1] - cues[0][0]) < 0.6 * v.duration:
            return {"reject": _("covers too little of the runtime")}

        res = {"status": "unverified", "scale": 1.0, "offset": 0.0, "score": None}
        ref = await self._reference(v, c, ref_cache)
        if ref is None:
            if c.hash_match:
                res.update(status="in_sync", note=_("made for this very file"))
        else:
            kind, refs = ref
            self._stage(v, "check")
            if kind == "audio":
                fit = await self._fit_audio(v, cues, refs)
            else:
                fit = await asyncio.to_thread(fit_single, cues, refs)
            log.debug("subtitles: %s fit vs %s: %s", Path(v.path).name, kind, fit)
            name = _("audio") if kind == "audio" else _("subtitle")
            if fit["status"] == "rejected":
                why = {"blind": _("not enough clear speech to check the timing"),
                       "unsure": _("probably right, but the speech in the video is not clear enough to be sure"),
                       "cut": _("fits only a part of the video: made for another version")}.get(
                    fit["why"]) or _("timing doesn't match the video ({kind} score {score})", kind=name, score=fit["score"])
                return {"reject": why, "score": fit["score"], "blind": fit["why"] == "blind", "choice": True}
            res.update(status=fit["status"], scale=fit["scale"], offset=fit["offset"],
                       score=fit["score"], note=_("checked against {kind}", kind=name))
        a, b = res["scale"], res["offset"]
        if res["status"] == "adapted":
            cues = [(max(0.0, a * s + b), a * e + b, t) for s, e, t in cues if a * e + b > 0]
        if v.duration and cues and cues[-1][1] > v.duration + 60:
            return {"reject": _("longer than the video after alignment")}
        res["text"] = format_srt(cues)
        return res

    async def _fit_audio(self, v: Video, cues: list, speech: Speech) -> dict:
        """Compare with the first windows (start, middle, end); decode the others only if in doubt."""
        steps = len(speech.batches())
        fit = {}
        for upto in range(1, steps + 1):
            if not speech.ready(upto):
                self._stage(v, "audio")
            refs = await speech.sample(upto, lambda n, of: self._stage(v, "audio", n=n, of=of))
            fit = await asyncio.to_thread(fit_windows, cues, refs, upto < steps)
            if fit["status"] != "rejected":
                break
        return fit

    async def _reference(self, v: Video, c: Cand, cache: dict):
        """('sub', Ref) | ('audio', Speech) | None, cheapest first; each is found once per job.
        Sampling the audio is skipped for a moviehash match (accepted as in sync)."""
        lock = cache.setdefault("lock", asyncio.Lock())
        async with lock:
            if "free" not in cache:
                self._stage(v, "reference")
                cache["free"] = await self._free_reference(v, cache.get("exclude"))
            if cache["free"] or c.hash_match or not v.duration or not have_ffmpeg():
                return cache["free"]
            if "audio" not in cache:
                known = await asyncio.to_thread(self.refs.load, v.path)
                info = await self.probe(v.path)
                speech = Speech(v.path, v.duration, self.refs, known.get("audio"),
                                (info.get("channels") or [0])[0] in (6, 7, 8), 3 if cache.get("hurry", True) else 1)
                cache["audio"] = ("audio", speech) if speech.starts and info.get("audio") else None
        if cache["audio"]:
            await cache["audio"][1].sample(1, lambda n, of: self._stage(v, "audio", n=n, of=of))
        return cache["audio"]

    async def _free_reference(self, v: Video, exclude: str | None = None):
        """A subtitle for this very video: a sidecar in another language, else one inside the file.
        ``exclude``: the file being checked, which must not serve as its own reference."""
        for side in await asyncio.to_thread(self.other_sidecars, v, bool(exclude)):
            if exclude and os.path.abspath(side) == os.path.abspath(exclude):
                continue
            try:
                cues = parse_srt(decode_text(await asyncio.to_thread(Path(side).read_bytes)))
            except OSError:
                continue
            if len(cues) >= 30:
                return ("sub", Ref([(s, e) for s, e, _ in cues]))
        iv = await self._embedded_times(v)
        return ("sub", Ref(iv)) if iv else None

    async def _embedded_times(self, v: Video) -> list:
        known = (await asyncio.to_thread(self.refs.load, v.path)).get("sub")
        if known:
            return [tuple(x) for x in known]
        iv = []
        if v.path.lower().endswith(".mkv"):
            tracks = await asyncio.to_thread(mkv_index.subtitle_tracks, v.path)
            iv = await asyncio.to_thread(subs_ref.from_index, tracks, v.duration)
        if not iv and have_ffmpeg() and 0 < v.size <= EXTRACT_MAX_BYTES:
            subs = sorted((await self.probe(v.path)).get("subs", []), key=lambda s: s[2] != "en")
            if subs:
                try:
                    cues = parse_srt(await extract_embedded(v.path, subs[0][0]))
                    iv = [(s, e) for s, e, _ in cues] if len(cues) >= 30 else []
                except Exception as err:
                    log.debug("embedded subtitle extraction failed: %s", err)
        if iv:
            await asyncio.to_thread(lambda: self.refs.save(v.path, sub=[[round(a, 2), round(b, 2)] for a, b in iv]))
        return iv

    # -- manual tools: list, search, pick, adapt, translate ---------------------------------

    def sidecar_lang(self, v: Video, name: str) -> str:
        tags = name[len(Path(v.path).stem) + 1:].lower().rsplit(".", 1)[0].split(".")
        for t in tags:
            t = LANG_WORDS.get(t, LANG3.get(t, t))
            if len(t) == 2 and t.isalpha() and t not in ("hi", "cc"):
                return t
        return ""

    def sidecar_path(self, v: Video, name: str, editable=True) -> str:
        """The full path of a subtitle next to the video, validated (same folder, subtitle extension)."""
        p = Path(v.path)
        ok = {".srt"} if editable else SUB_EXTS
        if (Path(name).name != name or not name.startswith(p.stem + ".")
                or Path(name).suffix.lower() not in ok):
            raise ValueError(_("not a subtitle of this video"))
        full = p.parent / name
        if not full.is_file():
            raise FileNotFoundError(_("The file is no longer there"))
        return str(full)

    def _sidecars(self, v: Video) -> list[dict]:
        p = Path(v.path)
        out = []
        for n in sorted(os.listdir(p.parent)):
            if not n.startswith(p.stem + ".") or Path(n).suffix.lower() not in SUB_EXTS:
                continue
            tags = n[len(p.stem) + 1:].lower().rsplit(".", 1)[0].split(".")
            try:
                size = os.path.getsize(p.parent / n)
            except OSError:
                size = 0
            row = {"name": n, "kind": "sidecar", "lang": self.sidecar_lang(v, n), "size": size,
                   "forced": "forced" in tags, "hi": bool({"hi", "sdh", "cc"} & set(tags)),
                   "editable": n.lower().endswith(".srt"), "has_backup": self.has_backup(v, str(p.parent / n))}
            out.append(row)
        return out

    async def listing(self, v: Video) -> dict:
        """What sits next to (and inside) the video, plus the state of the last job."""
        busy = v.path in self._running      # as of before the look: a job ending meanwhile means "ask again"
        try:
            side = await asyncio.to_thread(self._sidecars, v)
        except OSError as err:
            raise FileNotFoundError(_("The file is no longer there")) from err
        emb = []
        if have_ffmpeg():
            emb = [{"name": f"#{i}", "kind": "embedded", "lang": lang, "codec": codec, "index": i}
                   for i, codec, lang in (await self.probe(v.path)).get("subs", [])]
        st = self.view(v.path) or {}
        for row in side:
            if row["name"] == Path(self.target_path(v)).name:
                row["origin"] = ("translated" if st.get("translated") else
                                 st.get("status") if st.get("written") else "")
        tr = self.translator()
        info = {"video": Path(v.path).name, "language": self.lang, "subs": side, "embedded": emb,
                "state": st, "busy": busy or v.path in self._running,
                "providers": self.providers.configured() if self.enabled else [],
                "translators": [{"name": n, "label": "DeepL" if n == "deepl" else "Claude"}
                                for n in self.translator_names()],
                "os_quota_left": self.providers.os_quota_left()}
        if "opensubtitles" in info["providers"]:
            q = self.providers.os_quota()
            info["quota"] = {k: q[k] for k in ("remaining", "limit", "reset")}
        if tr is not None and tr.name == "deepl":
            info["deepl"] = await tr.usage()
        return info

    async def search_online(self, v: Video, langs: list[str] | None = None) -> dict:
        """Candidates from every configured provider, per language, best first."""
        if not self.providers.configured():
            raise RuntimeError(_("add an OpenSubtitles or SubDL API key in Settings → Media"))
        await self.prepare(v)
        release = v.release or Path(v.path).stem
        out, hidden = [], 0
        for lang in langs or [self.lang, "en"]:
            if lang != self.lang and lang != "en":
                continue
            ranked, others = await self.candidates(v, lang)
            hidden += others
            for c in ranked[:15]:
                out.append({"provider": c.provider, "id": c.id, "lang": lang, "release": c.release,
                            "name": c.name, "downloads": c.downloads, "hi": c.hi, "forced": c.forced,
                            "fps": c.fps, "hash_match": c.hash_match,
                            "match": 100 if c.hash_match else round(100 * release_sim(c.release, release))})
        return {"candidates": out, "hidden": hidden, "providers": self.providers.configured()}

    # jobs: a manual action that runs in the background and leaves its outcome in the video's state

    def job_state(self, v: Video) -> dict:
        return (self.state(v.path) or {}).get("job") or {}

    def _job(self, v: Video, **kw) -> dict:
        job = {**self.job_state(v), **kw, "at": time.time()}
        self._set(v, job=job)
        return job

    def start_job(self, v: Video, kind: str, fn) -> None:
        """Run ``fn(progress) -> result dict`` for this video, one job at a time across the library."""
        if v.path in self._running:
            raise RuntimeError(_("this video is busy, try again in a minute"))
        self._running.add(v.path)
        self._begin(v, kind)
        self._set(v, job={"kind": kind, "phase": "running", "message": "", "done": 0, "total": 0,
                          "at": time.time()})
        self.hub.spawn(self._job_guard(v, kind, fn), "subtitle job")

    async def _job_guard(self, v: Video, kind: str, fn):
        def progress(done, total):
            self._stage(v, "translate", n=done, of=total)
        try:
            async with self._slot(v, MANUAL):
                res = await fn(progress)
            self._job(v, kind=kind, phase="done", **{"ok": True, **(res or {})})
        except T.TranslateError as err:
            self._job(v, kind=kind, phase="done", ok=False, message=str(err))
        except Exception as err:
            log.warning("subtitle %s job for %s failed: %s", kind, v.path, err)
            self._job(v, kind=kind, phase="done", ok=False, message=str(err) or type(err).__name__)
        finally:
            self._end(v)

    async def do_pick(self, v: Video, c: Cand, lang: str | None = None, force=False) -> dict:
        """Download one candidate, validate / re-time it and write it as <stem>.<lang>.srt."""
        lang = lang or c.lang or self.lang
        self._stage(v, "download")
        cache: dict = {}
        if force:
            raw = await self.raw(c)
        else:
            await self.prepare(v)
            if not await self._affordable(c, MANUAL):
                return {"ok": False, "outcome": "failed", "message": self._quota_text()}
            ahead = asyncio.ensure_future(self._reference(v, c, cache))
            try:
                raw = await self.raw(c)
            except BaseException:
                ahead.cancel()
                raise
            finally:
                await asyncio.wait([ahead])
        srt = extract_srt(raw, v.season, v.episode)
        if not srt:
            return {"ok": False, "outcome": "rejected", "message": _("download had no usable .srt")}
        res = await self._check(v, c, decode_text(srt), cache, lang=lang, force=force)
        if res.get("reject"):
            return {"ok": False, "outcome": "rejected", "can_force": True, "release": c.release,
                    "pick": {"provider": c.provider, "id": c.id, "lang": lang, "release": c.release},
                    "message": _("rejected: {why}", why=res["reject"])}
        self._stage(v, "write")
        target = self.target_path(v, lang)
        digest = await self._commit(v, lang, res["text"], backup=True)
        if lang == self.lang:
            self._saved(v, c, res, digest)
        return {"outcome": res["status"], "file": Path(target).name, "offset": round(res.get("offset", 0.0), 2),
                "scale": round(res.get("scale", 1.0), 5), "message": res.get("note", "")}

    async def do_adapt_auto(self, v: Video, name: str) -> dict:
        """Run the sync against a reference again on an existing subtitle."""
        path = self.sidecar_path(v, name)
        lang = self.sidecar_lang(v, name) or None
        text = decode_text(await asyncio.to_thread(Path(path).read_bytes))
        await self.prepare(v)
        res = await self._check(v, Cand("local", name, lang=lang or ""), text, {"exclude": path}, lang=lang)
        if res.get("reject"):
            return {"ok": False, "outcome": "rejected", "message": res["reject"]}
        if res["status"] == "unverified":
            return {"ok": False, "outcome": "unverified",
                    "message": _("nothing to compare the timing with (no other subtitle, no audio)")}
        if res["status"] == "adapted":
            digest = await self._commit(v, lang or self.lang, res["text"], backup=True, overwrite_backup=False,
                                        target=path)
            self._after_edit(v, path, digest, _("timing adjusted again"), res)
        return {"outcome": res["status"], "offset": round(res.get("offset", 0.0), 2),
                "scale": round(res.get("scale", 1.0), 5), "score": res.get("score")}

    def _after_edit(self, v: Video, path: str, digest: str, note: str, res: dict | None = None):
        if Path(path).name == Path(self.target_path(v)).name:
            st = self.state(v.path) or {}
            kw = dict(sha=digest, written=True, message=note, checked_at=time.time())
            if not st.get("translated"):
                kw["status"] = "adapted"
            if res:
                kw.update(offset=round(res.get("offset", 0.0), 2), scale=round(res.get("scale", 1.0), 5))
            self._set(v, **kw)

    async def adjust(self, v: Video, name: str, offset: float = 0.0, scale: float = 1.0, save=False) -> dict:
        """Preview (and with ``save`` apply) t' = scale * t + offset on one .srt next to the video."""
        if not (-3600 <= offset <= 3600 and 0.5 <= scale <= 2.0):
            raise ValueError(_("offset or scale out of range"))
        path = self.sidecar_path(v, name)
        text = decode_text(await asyncio.to_thread(Path(path).read_bytes))
        cues = await asyncio.to_thread(parse_srt, text)
        if not cues:
            raise ValueError(_("no cues in this file"))
        out = {"cues": len(cues), "rows": T.preview_rows(cues, offset, scale), "saved": False}
        if save:
            new = T.shift_cues(cues, offset, scale)
            digest = await self._commit(v, "", format_srt(new), backup=True, overwrite_backup=False, target=path)
            self._after_edit(v, path, digest, _("timing set by hand"), {"offset": offset, "scale": scale})
            out.update(saved=True, cues=len(new), has_backup=True)
        return out

    async def restore(self, v: Video, name: str) -> dict:
        path = self.sidecar_path(v, name)
        src = self.orig_dir / sha(v.path) / name if self.orig_dir else None
        if not src or not src.exists():
            raise FileNotFoundError(_("no original copy of this subtitle"))
        text = decode_text(await asyncio.to_thread(src.read_bytes))
        digest = await self._commit(v, "", text, target=path)
        self._after_edit(v, path, digest, _("original timing restored"))
        return {"restored": True}

    # translation

    async def _translation_source(self, v: Video, source: dict | None, prio: int = MANUAL) -> tuple[list, str, str]:
        """(cues, language, label) of the subtitle to translate: a sidecar, an embedded stream, or an
        English subtitle fetched online (validated and synced to the video like any other)."""
        src = source or {}
        kind = src.get("kind") or "auto"
        if kind in ("auto", "sidecar"):
            if kind == "sidecar":
                paths = [self.sidecar_path(v, src.get("name", ""), editable=False)]
            else:
                paths = await asyncio.to_thread(self.other_sidecars, v)
            for path in paths:
                try:
                    cues = parse_srt(decode_text(await asyncio.to_thread(Path(path).read_bytes)))
                except OSError:
                    continue
                if len(cues) >= 20:
                    return cues, self.sidecar_lang(v, Path(path).name) or "en", Path(path).name
        if kind in ("auto", "embedded") and have_ffmpeg():
            subs = [s for s in (await self.probe(v.path)).get("subs", []) if s[2] != self.lang]
            if kind == "embedded" and src.get("index") is not None:
                subs = [s for s in subs if s[0] == int(src["index"])]
            for idx, _codec, lang in sorted(subs, key=lambda s: s[2] != "en"):
                try:
                    cues = parse_srt(await extract_embedded(v.path, idx))
                except Exception as err:
                    log.debug("embedded extraction failed: %s", err)
                    continue
                if len(cues) >= 20:
                    return cues, lang or "en", f"#{idx}"
        if kind in ("auto", "online") and self.providers.configured():
            self._stage(v, "search")
            await self.prepare(v)
            cands, _others = await self.candidates(v, "en")
            cache: dict = {}
            for c in cands[:MAX_TRIES]:
                if not await self._affordable(c, prio):
                    continue
                try:
                    srt = extract_srt(await self.raw(c), v.season, v.episode)
                    res = await self._check(v, c, decode_text(srt), cache, lang="en") if srt else {"reject": "x"}
                except Exception as err:
                    log.info("subtitles: English source %s failed: %s", c.id, err)
                    continue
                if res.get("reject"):
                    continue
                en = self.target_path(v, "en")
                if not await asyncio.to_thread(os.path.exists, en):  # keep it: handy in Infuse, a future reference
                    await self._commit(v, "en", res["text"])
                return parse_srt(res["text"]), "en", f"{c.provider} {c.release}"
        raise T.TranslateError(_("no subtitle to translate from (no sidecar, no embedded text, none online)"))

    async def estimate(self, v: Video, source: dict | None = None) -> dict:
        if (source or {}).get("kind") == "online":
            return {"cues": None, "chars": None}
        cues, lang, label = await self._translation_source(v, source)
        chars = T.source_chars(cues)
        out = {"cues": len(cues), "chars": chars, "lang": lang, "label": label}
        for n in self.translator_names():
            tr = self.translator(n)
            if n == "deepl":
                u = await tr.usage()
                out["deepl"] = {**u, "enough": u["remaining"] >= chars}
            else:
                out["claude"] = {**tr.estimate(chars, len(cues)), "model": tr.model}
        return out

    async def do_translate(self, v: Video, provider: str | None = None, source: dict | None = None,
                           progress=None, replace_real=False, prio: int = MANUAL) -> dict:
        tr = self.translator(provider)
        if tr is None:
            raise T.TranslateError(_("no translation service is set up (DeepL or Claude key in Settings → Media)"))
        target = self.target_path(v)
        old = await asyncio.to_thread(self.existing_sub, v)
        prev = self.state(v.path) or {}
        if old:
            ours = await asyncio.to_thread(self._ours, prev, old, target)
            if not (ours and prev.get("translated")) and not replace_real:
                raise T.TranslateError(_("an Italian subtitle already exists"))
        cues, src_lang, label = await self._translation_source(v, source, prio)
        chars = T.source_chars(cues)
        if tr.name == "deepl":
            u = await tr.usage()
            if u["remaining"] < chars:
                raise T.TranslateError(_("DeepL has {left} characters left this month, {need} needed",
                                         left=u["remaining"], need=chars))
        t_in = getattr(tr, "tokens_in", 0), getattr(tr, "tokens_out", 0)
        self._stage(v, "translate")
        out = await T.translate_cues(cues, tr, title=v.title or Path(v.path).stem, src=src_lang, progress=progress)
        text = format_srt(out)
        if not language_ok(" ".join(t for _a, _b, t in out), self.lang):
            raise T.TranslateError(_("the translation doesn't look like {lang}", lang=self.lang))
        digest = await self._commit(v, self.lang, text, backup=bool(old))
        usd = round(tr.cost(tr.tokens_in - t_in[0], tr.tokens_out - t_in[1]), 4) if tr.name == "claude" else 0
        meta = {"provider": tr.name, "model": getattr(tr, "model", ""), "from": src_lang, "source": label,
                "cues": len(out), "chars": chars, "usd": usd, "at": time.time()}
        self._set(v, status="translated", provider=tr.name, release="", translated=meta, written=True,
                  sha=digest, checked_at=time.time(), message=_("translated from {lang}", lang=src_lang),
                  blocked_until=None, search_message="")
        self._drop_pending(v)
        return {"outcome": "translated", "provider": tr.name, "usd": usd, "chars": chars,
                "message": _("translated with {name}", name=tr.label)}

    async def scan_one(self, v: Video, translate=True) -> str:
        """One step of the library scan on one video: a real Italian subtitle first, else (if a translator
        is set up) a translation of an English one. Returns the resulting status."""
        if v.path in self._running:
            return "busy"
        self._running.add(v.path)
        self._begin(v, "auto")
        before = self.state(v.path)
        try:
            async with self._slot(v, SCAN) as job:
                st = await self.fetch(v, check_audio=True, prio=SCAN, job=job)
                if (st.get("status") == "not_found" and not st.get("blocked_until")
                        and translate and self.translator_names()):
                    try:
                        with job.uncut():       # a translation half done is money lost
                            await self.do_translate(v, prio=SCAN)
                        st = self.state(v.path) or st
                    except T.TranslateError as err:
                        log.info("scan: no translation for %s: %s", Path(v.path).name, err)
                        st = self._set(v, status="not_found", message=f"{st.get('message', '')} · {err}".strip(" ·"),
                                       checked_at=time.time())
                return "blocked" if st.get("blocked_until") else st.get("status", "")
        except Preempted:
            self._restore_state(v, before)
            return "preempted"
        except asyncio.CancelledError:
            self._restore_state(v, before)
            raise
        except Exception as err:
            log.warning("scan: %s failed: %s", v.path, err)
            self._set(v, status="error", message=str(err) or type(err).__name__, checked_at=time.time())
            return "error"
        finally:
            self._end(v)
