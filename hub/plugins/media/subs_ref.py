"""When somebody speaks in a video: the reference that subtitle timings are checked against, kept.

Two kinds, cheapest first:

* the timings of a subtitle inside the video, any language: read from the Matroska index in about a
  second (``mkv_index``), however large the film;
* speech found in the audio: a few windows spread over the film, decoded side by side, a batch at a
  time, so that a clear answer stops the work early.

``RefStore`` keeps what was found in the hub's data dir, one small JSON per video, valid while the
file has the same size and date. A retry, a manual pick or a second look then costs no decoding. The
same class keeps downloaded subtitles, so "use it anyway" doesn't spend a second download.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path

VERSION = 1
KEEP_REFS = 300
KEEP_DOWNLOADS = 80
MIN_CUES = 30


class RefStore:
    """Blocking file I/O: call it in a thread."""

    def __init__(self, data_dir):
        self.refs = Path(data_dir) / "subs-ref" if data_dir else None
        self.files = Path(data_dir) / "subs-dl" if data_dir else None

    @staticmethod
    def _name(key: str) -> str:
        return hashlib.sha1(key.encode()).hexdigest()

    @staticmethod
    def _stamp(path: str) -> list:
        st = os.stat(path)
        return [VERSION, st.st_size, int(st.st_mtime)]

    @staticmethod
    def _write(path: Path, data: bytes, keep: int) -> None:
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
            old = sorted(path.parent.iterdir(), key=lambda p: p.stat().st_mtime)
            for p in old[:max(0, len(old) - keep)]:
                p.unlink()

    def load(self, video: str) -> dict:
        """{"sub": [[start, end]…]} and / or {"audio": {"0": [[start, end]…]}}; {} when nothing is known."""
        if not self.refs:
            return {}
        try:
            d = json.loads((self.refs / f"{self._name(video)}.json").read_bytes())
            return d if d.get("stamp") == self._stamp(video) else {}
        except (OSError, ValueError, AttributeError):
            return {}

    def save(self, video: str, **parts) -> None:
        if not self.refs:
            return
        try:
            d = {**self.load(video), **parts, "stamp": self._stamp(video)}
        except OSError:
            return
        self._write(self.refs / f"{self._name(video)}.json", json.dumps(d, separators=(",", ":")).encode(), KEEP_REFS)

    def download(self, provider: str, ident: str) -> bytes | None:
        if not self.files:
            return None
        try:
            return (self.files / self._name(f"{provider}:{ident}")).read_bytes()
        except OSError:
            return None

    def keep_download(self, provider: str, ident: str, data: bytes) -> None:
        if self.files and data:
            self._write(self.files / self._name(f"{provider}:{ident}"), data, KEEP_DOWNLOADS)


# --------------------------------------------------------------------------- subtitles inside the video

def _density(iv: list, duration: float) -> float:
    return sum(b - a for a, b in iv) / duration if duration else 0.0


def intervals(track: dict, duration: float) -> list[tuple[float, float]]:
    """On-screen times of an indexed track. Text tracks carry their durations. Picture tracks (PGS)
    alternate "show" and "clear" events without one; a "show" that would stay up for more than 8 s was
    really a "clear", and the pairing starts again after it."""
    cues = track["cues"]
    if cues and all(c[1] for c in cues):
        iv = [(a, b) for a, b in cues if 0 < b - a < 20]
        if _density(iv, duration) < 0.85:
            return iv
    starts = [c[0] for c in cues]
    if "PGS" not in track["codec"].upper():
        nxt = starts[1:] + [float("inf")]
        return [(a, min(b, a + 3.0)) for a, b in zip(starts, nxt) if b - a > 0.1]
    out, i = [], 0
    while i < len(starts) - 1:
        if starts[i + 1] - starts[i] <= 8.0:
            out.append((starts[i], starts[i + 1]))
            i += 2
        else:
            i += 1
    return out


def from_index(tracks: list[dict], duration: float) -> list[tuple[float, float]]:
    """The timings of the fullest dialogue track, English preferred; [] when no track covers the film."""
    best = None
    full = max((len(t["cues"]) / (2 if "PGS" in t["codec"].upper() else 1) for t in tracks), default=0)
    for t in tracks:
        if t["forced"] or not t["cues"]:
            continue
        iv = intervals(t, duration)
        if len(iv) < MIN_CUES or len(iv) < 0.5 * full:
            continue
        if duration and iv[-1][1] - iv[0][0] < 0.5 * duration:
            continue
        text = "PGS" not in t["codec"].upper()
        key = (text, t["lang"] in ("en", "eng"), len(iv))
        if best is None or key > best[0]:
            best = (key, iv)
    return best[1] if best else []
