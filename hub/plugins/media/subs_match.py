"""Is this subtitle candidate for our film at all? Decided from what the search returned, before a
download is spent on it (OpenSubtitles gives a free account only a handful a day).

``mismatch(video, cand)`` -> "" (worth a download) or the reason why not:

    "title"    another film or show (ids differ, or "Lost Girl" for "Lost")
    "episode"  another episode, absolute numbers included ("302" for S03E55 = episode 55)
    "cam"      made for a cinema recording, while ours is not one
    "parts"    one half of a two-disc release
    "forced"   only the foreign-language lines

Doubtful cases pass: the timing check has the last word. A moviehash match is the file itself and is
never questioned.
"""

from __future__ import annotations

import re
import unicodedata

CAM = {"cam", "camrip", "hdcam", "ts", "hdts", "telesync", "tc", "hdtc", "telecine", "workprint", "predvd", "predvdrip"}
COUNTRY = {"us", "uk", "au", "nz", "ca"}
SMALL = {"the", "a", "an", "of", "and", "in", "il", "lo", "la", "le", "gli", "i", "un", "una", "di", "del", "della",
         "e", "movie", "film", "part", "parte", "vol", "ii", "iii"}
SXE = re.compile(r"(?<![a-z0-9])(?:s(\d{1,2})[ ._-]*e(\d{1,4})|(\d{1,2})x(\d{2,4}))(?!\d)", re.I)
MORE_E = re.compile(r"^(?:[ ._]*-?[ ._]*e(\d{1,4})|-(\d{1,4}))(?![\dp])", re.I)
NOISE = re.compile(r"\[[0-9a-f]{8}\]|(?<!\d)(?:19|20)\d\d(?!\d)|\b\d{3,4}[pi]\b|\b(?:480|576|720|1080|2160)\b|"
                   r"\b[xh][ .]?26[45]\b|\b\d+[ -]?bits?\b|\b[2578]\.[012]\b|\b\d+(?:\.\d+)?\s?fps\b|"
                   r"\b(?:season|stagione|series|s)[ .]?\d+\b|\b(?:ddp?|aac|e?ac3|dts|mp|cd|v|ver)[ .]?\d(?:[ .]\d)?\b|\b\d+(?:st|nd|rd|th)\b", re.I)


def words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", (text or "").lower().replace("&", " and "))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).replace("'", "").replace("’", "")
    return re.findall(r"[^\W_]+", text)


def _core(text: str) -> list[str]:
    return [w for w in words(text) if not re.fullmatch(r"(?:19|20)\d\d", w) and w not in COUNTRY]


def _num(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _id(value) -> int:
    return int(re.sub(r"\D", "", str(value or "")) or 0)


def episodes_in(name: str) -> tuple[int, set[int], str] | None:
    """(season, {episodes}, text before the number) of an explicit S01E02 / 1x02 / S01E01-E02."""
    m = SXE.search(name or "")
    if not m:
        return None
    season, first = int(m.group(1) or m.group(3)), int(m.group(2) or m.group(4))
    eps, rest = {first}, name[m.end():]
    while (n := MORE_E.match(rest)):
        last = int(n.group(1) or n.group(2))
        if not first < last <= first + 4:
            break
        eps |= set(range(first, last + 1))
        rest = rest[n.end():]
    return season, eps, name[:m.start()]


def bare_number(name: str, titles=()) -> tuple[int, int] | None:
    """The episode number (or range) of a name without SxxEyy ("Naruto Shippuuden - 302 [720p]");
    None unless exactly one number can be it."""
    text = re.sub(r"\.(?=\D)|(?<=\D)\.", " ", NOISE.sub(" ", (name or "").replace("_", " ")))
    in_title = {w for t in titles for w in words(t) if w.isdigit()}      # "Room 104"
    found = [m for m in re.findall(r"(?<![\w.])(?:ep?\.?\s?)?(\d{1,4})(?:\s?-\s?(\d{1,4}))?(?!\w)", text, re.I)
             if m[0] not in in_title]
    if len(found) != 1:
        return None
    a = int(found[0][0])
    b = int(found[0][1]) if found[0][1] else a
    return (a, b) if a <= b <= a + 5 else None


def _other_show(prefix: str, titles: list[str]) -> bool:
    """The release starts with our title but goes on: "lost.girl.s05e05" when the show is "Lost"."""
    got = _core(prefix)
    known = [k for k in map(_core, titles) if k]
    if not got or any(got == k for k in known):
        return False
    for k in known:
        extra = got[len(k):]
        if got[:len(k)] == k and any(w.isalpha() and len(w) > 2 and w not in SMALL for w in extra):
            return True
    return False


def is_cam(name: str) -> bool:
    toks = words(name)
    return any(t in CAM for t in toks[1:])      # a title may start with "Cam" or "TS"


def mismatch(v, c) -> str:
    if c.hash_match:
        return ""
    d = c.data or {}
    if c.forced:
        return "forced"
    name = c.release or c.name
    if (_num(d.get("parts")) or 1) > 1 or re.search(r"\bcd[ ._-]?[1-4]\b", f"{name} {c.name}".replace("_", " "), re.I):
        return "parts"
    if is_cam(name) and not is_cam(v.release or v.path.rsplit("/", 1)[-1]):
        return "cam"
    titles = [v.title, *(v.titles or [])]
    if v.season is not None and v.episode is not None:
        return _episode_mismatch(v, d, name, titles)
    same = None
    for key, mine in (("imdb_id", v.imdb_id), ("tmdb_id", v.tmdb_id)):
        if _id(mine) and _id(d.get(key)):
            same = _id(mine) == _id(d[key])
            if same:
                break
    if same is not None:
        return "" if same else "title"
    if d.get("type") == "episode":
        return "title"
    year = _num(d.get("year"))
    if v.year and year and abs(int(v.year) - year) > 1:
        return "title"
    if d.get("title"):  # found by name only: some word of the title has to be there
        mine = {w for t in titles for w in _core(t)} - SMALL
        theirs = set(_core(f"{d['title']} {name}")) - SMALL
        if mine and not mine & theirs:
            return "title"
    return ""


def _episode_mismatch(v, d: dict, name: str, titles: list[str]) -> str:
    for key, mine in (("parent_imdb_id", v.imdb_id), ("parent_tmdb_id", v.tmdb_id)):
        if _id(mine) and _id(d.get(key)):
            if _id(mine) == _id(d[key]):
                break
            return "title"
    s, e = _num(d.get("season")), _num(d.get("episode"))
    if s is not None and e is not None and e > 0 and (s, e) != (v.season, v.episode):
        return "episode"
    got = episodes_in(name)
    if got:
        season, eps, prefix = got
        if _other_show(prefix, titles):
            return "title"
        absolute = v.absolute and v.episode in eps       # "S01E055" of a show numbered straight through
        if (season != v.season or v.episode not in eps) and not absolute:
            return "episode"
        return ""
    num = None if d.get("pack") else bare_number(name, titles)
    if num:
        lo, hi = num
        if lo <= v.episode <= hi:
            return ""
        if lo == hi == v.season * 100 + v.episode and not v.absolute:   # "617" for S06E17
            return ""
        return "episode"
    return ""
