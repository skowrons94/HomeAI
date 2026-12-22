"""Subtitle timings out of a Matroska index, without reading the film.

mkvmerge and ffmpeg index every subtitle block (time and duration) in the file's ``Cues`` element. So
the timing of an embedded subtitle in any language, picture subtitles (PGS, VobSub) included, is a few
hundred KB at a known place, while extracting the stream with ffmpeg reads the whole film: minutes over
a network share. The timings are all that is needed to check another subtitle against the video.

``subtitle_tracks(path)`` -> [{num, codec, lang, forced, cues: [(start, end | None)]}]; [] for anything
that is not a readable, indexed Matroska file. Blocking I/O: call it in a thread.
"""

from __future__ import annotations


SEGMENT, SEEKHEAD, INFO, TRACKS, CUES, CLUSTER = (0x18538067, 0x114D9B74, 0x1549A966, 0x1654AE6B,
                                                  0x1C53BB6B, 0x1F43B675)
MAX_ELEMENT = 24 * 1024 * 1024     # a Cues element is well under 1 MB on a normal film


def _vint(buf, pos: int, keep_marker: bool) -> tuple[int, int]:
    first = buf[pos]
    n = 9 - first.bit_length()
    if n > 8 or pos + n > len(buf):
        raise ValueError("bad EBML number")
    val = int.from_bytes(buf[pos:pos + n], "big")
    if not keep_marker:
        val &= (1 << (7 * n)) - 1
        if val == (1 << (7 * n)) - 1:
            val = -1                # unknown size
    return val, pos + n


def _children(buf, pos: int = 0, end: int | None = None):
    end = len(buf) if end is None else end
    while pos < end:
        ident, pos = _vint(buf, pos, True)
        size, pos = _vint(buf, pos, False)
        if size < 0 or pos + size > end:
            return
        yield ident, pos, pos + size
        pos += size


def _uint(buf, a: int, b: int) -> int:
    return int.from_bytes(buf[a:b], "big")


def _header(f, pos: int) -> tuple[int, int, int]:
    """(id, size, data position) of the element at ``pos``."""
    f.seek(pos)
    head = f.read(12)
    ident, p = _vint(head, 0, True)
    size, p = _vint(head, p, False)
    return ident, size, pos + p


def _element(f, pos: int, want: int) -> bytes:
    ident, size, data = _header(f, pos)
    if ident != want or not 0 <= size <= MAX_ELEMENT:
        return b""
    f.seek(data)
    buf = f.read(size)
    return buf if len(buf) == size else b""      # a file still being copied


def _find(f, seg: int) -> dict[int, int]:
    """Positions of Info, Tracks and Cues: from the seek head, else by stepping over the first elements."""
    where: dict[int, int] = {}
    heads, pos = [], seg
    for _ in range(12):
        ident, size, data = _header(f, pos)
        if ident == SEEKHEAD:
            heads.append(pos)
        elif ident in (INFO, TRACKS, CUES):
            where.setdefault(ident, pos)
        if ident == CLUSTER or size < 0:
            break
        pos = data + size
    seen = set()
    while heads:
        at = heads.pop()
        if at in seen or len(seen) > 4:
            continue
        seen.add(at)
        buf = _element(f, at, SEEKHEAD)
        for ident, a, b in _children(buf):
            if ident != 0x4DBB:
                continue
            target = off = None
            for i, x, y in _children(buf, a, b):
                if i == 0x53AB:
                    target = _uint(buf, x, y)
                elif i == 0x53AC:
                    off = _uint(buf, x, y)
            if off is None:
                continue
            if target == SEEKHEAD:
                heads.append(seg + off)
            elif target in (INFO, TRACKS, CUES):
                where.setdefault(target, seg + off)
    return where


def _tracks(buf) -> dict[int, dict]:
    out = {}
    for ident, a, b in _children(buf):
        if ident != 0xAE:
            continue
        t = {"num": 0, "type": 0, "codec": "", "lang": "eng", "forced": False, "name": ""}
        bcp = ""
        for i, x, y in _children(buf, a, b):
            if i == 0xD7:
                t["num"] = _uint(buf, x, y)
            elif i == 0x83:
                t["type"] = _uint(buf, x, y)
            elif i == 0x86:
                t["codec"] = bytes(buf[x:y]).decode("ascii", "replace").rstrip("\0")
            elif i == 0x22B59C:
                t["lang"] = bytes(buf[x:y]).decode("ascii", "replace").rstrip("\0").lower()
            elif i == 0x22B59D:
                bcp = bytes(buf[x:y]).decode("ascii", "replace").rstrip("\0").lower()
            elif i == 0x55AA:
                t["forced"] = bool(_uint(buf, x, y))
            elif i == 0x536E:
                t["name"] = bytes(buf[x:y]).decode("utf-8", "replace")
        t["lang"] = bcp.split("-")[0] or t["lang"]
        if t["type"] == 0x11:
            out[t["num"]] = t
    return out


def subtitle_tracks(path: str) -> list[dict]:
    try:
        with open(path, "rb") as f:
            ident, size, data = _header(f, 0)
            if ident != 0x1A45DFA3:
                return []
            ident, _size, seg = _header(f, data + size)
            if ident != SEGMENT:
                return []
            where = _find(f, seg)
            if TRACKS not in where or CUES not in where:
                return []
            tracks = _tracks(_element(f, where[TRACKS], TRACKS))
            if not tracks:
                return []
            scale = 1_000_000
            if INFO in where:
                buf = _element(f, where[INFO], INFO)
                for i, a, b in _children(buf):
                    if i == 0x2AD7B1:
                        scale = _uint(buf, a, b) or scale
            cues = _element(f, where[CUES], CUES)
    except (OSError, ValueError, IndexError):
        return []
    if not cues:
        return []
    unit = scale / 1e9
    found: dict[int, list] = {n: [] for n in tracks}
    try:
        for ident, a, b in _children(cues):
            if ident != 0xBB:
                continue
            when = None
            for i, x, y in _children(cues, a, b):
                if i == 0xB3:
                    when = _uint(cues, x, y)
                elif i == 0xB7 and when is not None:
                    num = dur = None
                    for j, p, q in _children(cues, x, y):
                        if j == 0xF7:
                            num = _uint(cues, p, q)
                        elif j == 0xB2:
                            dur = _uint(cues, p, q)
                    if num in found:
                        found[num].append((when * unit, (when + dur) * unit if dur else None))
    except (ValueError, IndexError):
        return []
    out = []
    for n, t in tracks.items():
        out.append({"num": n, "codec": t["codec"], "lang": t["lang"], "forced": t["forced"], "name": t["name"],
                    "cues": sorted(found[n], key=lambda c: c[0])})
    return out
