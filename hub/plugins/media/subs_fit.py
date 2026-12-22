"""Line a subtitle up with a reference: t' = a*t + b, and does that hold for the whole film?

The reference is on-screen or speech activity: either one stretch covering the film (another subtitle)
or a few windows (speech sampled from the audio). Both sides become bit strings, one bit per 0.2 s, so
the overlap at one offset is a shift, an AND and a bit count on a Python integer; trying every offset
within three minutes at seven frame-rate ratios takes a fraction of a second even on a Pi 3.

A good average is not enough: a subtitle for a cut with 20 more seconds in the middle fits half of the
film perfectly. So the winning line is checked piece by piece, and a piece that would rather sit
elsewhere speaks against it.
"""

from __future__ import annotations

import bisect

SCALES = [1.0, 25 / 23.976, 23.976 / 25, 24 / 25, 25 / 24, 24 / 23.976, 23.976 / 24]
MAX_SHIFT = 180.0
STEP = 0.2
FINE = 0.05
PIECES = 8
NEAR = 0.6            # a piece agrees when its own best offset is this close (s)
LOCAL = 30.0          # how far a piece may look for a better place (s)


class Ref:
    """Reference activity: merged intervals with cumulative coverage, onsets, and the region it covers."""

    def __init__(self, intervals, lo=None, hi=None):
        iv = sorted((a, b) for a, b in intervals if b > a)
        self.onsets = sorted(a for a, _ in iv)
        merged: list[list[float]] = []
        for a, b in iv:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        self.starts = [m[0] for m in merged]
        self.ends = [m[1] for m in merged]
        self.cum, tot = [], 0.0
        for a, b in merged:
            self.cum.append(tot)
            tot += b - a
        self.lo = lo if lo is not None else (self.starts[0] if self.starts else 0.0)
        self.hi = hi if hi is not None else (self.ends[-1] if self.ends else 0.0)

    def cov(self, t: float) -> float:
        i = bisect.bisect_right(self.starts, t) - 1
        if i < 0:
            return 0.0
        return self.cum[i] + min(t, self.ends[i]) - self.starts[i]

    def density(self) -> float:
        span = self.hi - self.lo
        return (self.cov(self.hi) - self.cov(self.lo)) / span if span > 0 else 0.0

    def usable(self, exact: bool = False) -> bool:
        """Enough speech and enough silence to tell one offset from another. A loud score reads as
        wall-to-wall "speech" (0.9+ on a real film): no timing information. ``exact``: subtitle
        timings, where even the short gaps of a talkative cartoon mean something."""
        return len(self.onsets) >= 8 and self.density() < (0.98 if exact else 0.85)

    def cut(self, lo: float, hi: float) -> "Ref":
        return Ref([(max(a, lo), min(b, hi)) for a, b in zip(self.starts, self.ends) if b > lo and a < hi], lo, hi)


def overlap_score(cues, a: float, b: float, ref: Ref, min_dur: float = 20.0) -> tuple[float, int]:
    """Cue-duration fraction on reference activity, normalised against chance (0 = random)."""
    tot = ov = 0.0
    n = 0
    for s, e, *_ in cues:
        s2, e2 = a * s + b, a * e + b
        if s2 < ref.lo or e2 > ref.hi or e2 <= s2:
            continue
        tot += e2 - s2
        ov += ref.cov(e2) - ref.cov(s2)
        n += 1
    d = ref.density()
    if tot < min_dur or d >= 0.99:
        return 0.0, n
    return max(0.0, (ov / tot - d) / (1 - d)), n


# --------------------------------------------------------------------------- bit strings

def _bits(intervals, a: float = 1.0, step: float = STEP) -> int:
    top = max((int(a * e / step) + 2 for _s, e, *_ in intervals), default=1)
    buf = bytearray(b"0" * top)
    for s, e, *_ in intervals:
        i, j = max(0, int(a * s / step + 0.5)), int(a * e / step + 0.5)
        if j > i:
            buf[i:j] = b"1" * (j - i)
    return int(bytes(buf[::-1]), 2)      # bit n = the n-th step


class _Region:
    """One or more references as bits, shifted up so that negative offsets need no right shift."""

    def __init__(self, refs: list[Ref], shift: float, step: float = STEP):
        self.shift = int(shift / step)
        self.parts = []
        for r in refs:
            act = _bits([(max(s, r.lo), min(e, r.hi)) for s, e in zip(r.starts, r.ends) if e > r.lo and s < r.hi],
                        step=step)
            mask = _bits([(r.lo, r.hi)], step=step)
            self.parts.append((act, mask, r.density()))
        # one density per window: a loud window must not attract every cue
        self.act = 0
        for act, _m, _d in self.parts:
            self.act |= act << self.shift
        self.masks = [(m << self.shift, d) for _a, m, d in self.parts]

    def scan(self, bits: int, lo: int, hi: int):
        """[(excess over chance, step)] for every offset lo..hi (in steps)."""
        act, masks, out = self.act, self.masks, []
        for k in range(lo, hi + 1):
            x = bits << (k + self.shift)
            ov = (x & act).bit_count()
            out.append((ov - sum(d * (x & m).bit_count() for m, d in masks), k))
        return out


def _spread(values: list) -> tuple[float, float]:
    m = sum(values) / len(values)
    return m, (sum((x - m) ** 2 for x in values) / len(values)) ** 0.5 or 1.0


def _mean(cues, a: float, b: float, refs: list[Ref], min_dur: float) -> float:
    return sum(overlap_score(cues, a, b, r, min_dur)[0] for r in refs) / len(refs)


def _pieces(cues, refs: list[Ref], a: float, b: float, min_dur: float, exact: bool) -> list[tuple[float, float, float]]:
    """(score here, best score nearby, how far that is) for every piece with something to compare."""
    out = []
    for r in refs:
        n = len([1 for s, e, *_ in cues if r.lo <= a * s + b and a * e + b <= r.hi])
        if n < 6 or not r.usable(exact):
            continue
        here = overlap_score(cues, a, b, r, min_dur)[0]
        near = [(s + b / a, e + b / a) for s, e, *_ in cues if r.lo - LOCAL <= a * s + b <= r.hi + LOCAL]
        reg = _Region([r], LOCAL + 1)
        ex, k = max(reg.scan(_bits([(max(0.0, s), e) for s, e in near if e > 0], a), int(-LOCAL / STEP), int(LOCAL / STEP)))
        there = overlap_score(cues, a, b + k * STEP, r, min_dur)[0]
        out.append((here, max(here, there), k * STEP if there > here else 0.0))
    return out


def fit(cues, refs: list[Ref], thresh: float, whole: bool) -> dict:
    """``whole``: one reference covering the film; else sampled windows. ->
    {status: in_sync | adapted | rejected, scale, offset, score, identity, agree, pieces, why}"""
    refs = [r for r in refs if r.onsets and (whole or r.usable())]
    res = {"status": "rejected", "scale": 1.0, "offset": 0.0, "score": 0.0, "identity": 0.0,
           "agree": 0, "pieces": 0, "why": "score"}
    if not refs or not cues:
        return {**res, "why": "blind"}
    min_dur = 20.0 if whole else 8.0
    region = _Region(refs, MAX_SHIFT)
    lim = int(MAX_SHIFT / STEP)
    tops, spread = [], {}
    for a in SCALES:
        scan = sorted(region.scan(_bits(cues, a), -lim, lim), reverse=True)
        first = scan[0]
        spread[a] = _spread([x[0] for x in scan])
        tops.append((*first, a))
        second = next((x for x in scan if abs(x[1] - first[1]) > 5), None)
        if second and second[0] > 0.8 * first[0]:
            tops.append((*second, a))
    tops.sort(reverse=True)
    best, peak = (1.0, 0.0, -1.0), 0.0
    fine = _Region(refs, MAX_SHIFT + 1, FINE)
    for ex, k, a in tops[:4]:
        mid = round(k * STEP / FINE)
        b = max(fine.scan(_bits(cues, a, FINE), mid - 6, mid + 6))[1] * FINE
        sc = _mean(cues, a, b, refs, min_dur)
        if sc > best[2] + 1e-9:
            best, peak = (a, b, sc), (ex - spread[a][0]) / spread[a][1]
        if sc > 0.8:
            break
    ident = _mean(cues, 1.0, 0.0, refs, min_dur)
    a, b, sc = best
    if ident >= thresh and sc - ident < (0.05 if whole else 0.1) and abs(b) < 1.0:
        a, b, sc = 1.0, 0.0, ident
    parts = refs
    if whole:
        r = refs[0]
        w = (r.hi - r.lo) / PIECES
        parts = [r.cut(r.lo + i * w, r.lo + (i + 1) * w) for i in range(PIECES)]
    pcs = _pieces(cues, parts, a, b, 8.0, whole)
    agree = sum(1 for here, there, off in pcs if abs(off) <= NEAR or there - here < 0.1)
    res.update(scale=a, offset=b, score=round(sc, 3), identity=round(ident, 3), agree=agree, pieces=len(pcs),
               peak=round(peak, 1))
    res["detail"] = [(round(x, 2), round(y, 2), round(z, 1)) for x, y, z in pcs]
    return res
