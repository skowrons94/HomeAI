"""Scan the games folder on the NAS into a list of installable games. Read-only.

    <library>/pc/<Title>[ vX.Y]/            a Windows or Linux game (one folder = one game)
    <library>/pc/<Title>/<version>/         …or one sub-folder per version (newest is used)
    <library>/emu/<system>/<rom or folder>  a ROM (folders for cue/bin and multi-disc)
    optional  game.json  {"title", "version", "kind", "exe", "system"}  next to the files
    optional  cover.jpg|png|webp            shown in the app
    GOG       goggame-*.info (JSON) next to the extracted game: title and the primary exe + working dir

kind: ``portable`` (an .exe that runs as is), ``installer`` (setup.exe), ``native`` (Linux
AppImage / .sh), ``rom``. Anything else is reported in ``problems`` instead of guessed.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

KINDS = ("portable", "installer", "native", "rom")
COVERS = ("cover.jpg", "cover.jpeg", "cover.png", "cover.webp", "folder.jpg", "poster.jpg")
ROM_SKIP = {".txt", ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".xml", ".json", ".md", ".sav", ".srm",
            ".state", ".db", ".ini", ".url", ".pdf"}
EXE_SKIP = re.compile(r"unins|crash|redist|vcredist|dxsetup|dxwebsetup|dotnet|vc_?redist|helper|updater|launcherhelper|"
                      r"^kupdate|^update|delsaves|killhelp|^spacer|^vdfs|^ar\.exe$|physx|oalinst|directx|benchmark|"
                      r"^config|settings|editor|modkit|server\.exe$", re.I)
INSTALLER = re.compile(r"^(setup|install|installer)(?![a-z0-9])|[_\- .](setup|installer)(?![a-z0-9])", re.I)
VERSION_DIR = re.compile(r"^v?\d+(\.\d+)*[\w.+-]*$", re.I)
NAME_VERSION = re.compile(r"^(?P<t>.*?)[\s_]*[\(\[]?\bv(?P<v>\d[\w.+-]*)[\)\]]?$", re.I)
SYSTEM = re.compile(r"^[a-z0-9_-]{1,32}$")
MAX_FILES = 50000  # file lists are kept in memory (Pi 3, 1 GB)


class TooManyFiles(OSError):
    """A game folder bigger than MAX_FILES: listed as a problem, never installed half."""


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "game"


def vkey(v: str) -> list:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", v) if p]


def split_name(name: str) -> tuple[str, str]:
    """'Celeste v1.4.0' → ('Celeste', '1.4.0'); no version marker → (name, '')."""
    m = NAME_VERSION.match(name.strip())
    if m and m["t"].strip():
        return m["t"].strip(), m["v"]
    return name.strip(), ""


def _manifest(d: Path) -> dict:
    try:
        data = json.loads((d / "game.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _walk(d: Path) -> tuple[list[dict], int]:
    """Files under d as [{'p': relative posix path, 's': bytes}], skipping manifest/cover."""
    out, total = [], 0
    for root, dirs, names in os.walk(d, followlinks=False):
        dirs.sort()
        for n in sorted(names):
            full = Path(root) / n
            rel = full.relative_to(d).as_posix()
            if rel == "game.json" or rel.lower() in COVERS or full.is_symlink():
                continue
            try:
                size = full.stat().st_size
            except OSError:
                continue
            out.append({"p": rel, "s": size})
            total += size
            if len(out) > MAX_FILES:
                # a silently cut list made the Deck install an incomplete game
                raise TooManyFiles(f"more than {MAX_FILES} files: too big to install from the hub")
    return out, total


def _gog_exe(files: list[dict], prefix: str, task: dict) -> str:
    """Path (relative to the game folder) of a GOG playTask's executable, matched case-insensitively."""
    raw = str(task.get("path") or "").replace("\\", "/").strip().lstrip("./").lstrip("/")
    if not raw or ".." in raw.split("/"):
        return ""
    want = (prefix + raw).lower()
    for f in files:
        if f["p"].lower() == want:
            return f["p"]
    return ""


def gog_info(d: Path, files: list[dict]) -> dict:
    """Read ``goggame-*.info`` files next to an extracted GOG game → {title, exe, workdir, id} (or {}).

    innoextract puts the game in ``app/`` (or the root), so the info file is searched at depth 0 and 1.
    The primary FileTask of the main game (``rootGameId == gameId``) gives the executable and its
    working directory; DLC infos only fill in what is missing."""
    infos = sorted((f["p"] for f in files if f["p"].count("/") <= 1 and re.fullmatch(r"goggame-\d+\.info", Path(f["p"]).name, re.I)),
                   key=lambda p: (p.count("/"), p))
    best: dict = {}
    for rel in infos[:8]:
        try:
            raw = (d / rel).read_bytes()
            if len(raw) > 1 << 20:
                continue
            data = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        prefix = rel.rsplit("/", 1)[0] + "/" if "/" in rel else ""
        main = str(data.get("rootGameId") or data.get("gameId") or "") == str(data.get("gameId") or "")
        tasks = [t for t in data.get("playTasks") or [] if isinstance(t, dict) and t.get("type", "FileTask") == "FileTask"
                 and str(t.get("category", "game")) == "game"]
        tasks.sort(key=lambda t: not t.get("isPrimary"))
        exe, work = "", ""
        for t in tasks:
            exe = _gog_exe(files, prefix, t)
            if exe:
                wd = str(t.get("workingDir") or "").replace("\\", "/").strip().strip("/")
                if wd and ".." not in wd.split("/"):
                    low = (prefix + wd).lower() + "/"
                    hit = next((f["p"] for f in files if f["p"].lower().startswith(low)), None)
                    if hit:
                        work = hit[:len(low) - 1]
                break
        cand = {"title": " ".join(str(data.get("name") or "").split())[:150], "exe": exe, "workdir": work,
                "id": str(data.get("gameId") or ""), "_main": main}
        if not best or (cand["_main"] and not best["_main"]):
            best = cand
        elif not best["exe"] and cand["exe"]:
            best = {**best, "exe": cand["exe"], "workdir": cand["workdir"]}
    best.pop("_main", None)
    return best


def _cover(d: Path) -> str | None:
    for c in COVERS:
        if (d / c).is_file():
            return str(d / c)
    return None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _pick_exe(files: list[dict], hint: str = "", title: str = "") -> tuple[str, str]:
    """→ (kind, exe path) for a game folder, or ('', ''). Without a hint: an exe named like the game wins
    (Gothic3.exe over a bigger kupdate.exe), then the largest one that isn't a known helper."""
    paths = [f["p"] for f in files]
    if hint and hint in paths:
        kind = "native" if not hint.lower().endswith(".exe") else (
            "installer" if INSTALLER.search(Path(hint).name) else "portable")
        return kind, hint
    size = {f["p"]: f["s"] for f in files}
    exes = [p for p in paths if p.lower().endswith(".exe") and p.count("/") <= 2
            and not any(part.startswith(".") for part in p.split("/"))]      # .casa-extract and other scratch
    games = [p for p in exes if not EXE_SKIP.search(Path(p).name) and not INSTALLER.search(Path(p).name)]
    if games:
        t = _norm(title)
        named = lambda p: bool(t) and len(_norm(Path(p).stem)) >= 3 and _norm(Path(p).stem) in t
        return "portable", max(games, key=lambda p: (named(p), size[p]))
    setups = [p for p in exes if INSTALLER.search(Path(p).name)]
    if setups:
        return "installer", sorted(setups, key=lambda p: (p.count("/"), p))[0]
    nat = [p for p in paths if p.count("/") <= 1 and (p.lower().endswith((".appimage", ".x86_64"))
                                                      or (p.lower().endswith(".sh") and not INSTALLER.search(Path(p).name)))]
    if nat:
        return "native", sorted(nat, key=lambda p: (not p.lower().endswith(".appimage"), p))[0]
    return "", ""


def _game_dir(entry: Path) -> tuple[Path, str]:
    """Versioned layout: <Title>/<v1.0>/ → newest version folder; else the folder itself."""
    subs = [p for p in entry.iterdir() if p.is_dir()]
    loose = [p for p in entry.iterdir() if p.is_file() and p.name != "game.json" and p.name.lower() not in COVERS]
    if subs and not loose and all(VERSION_DIR.match(p.name) for p in subs):
        best = max(subs, key=lambda p: vkey(p.name.lstrip("vV")))
        return best, best.name.lstrip("vV")
    return entry, ""


def _finish(games: list[dict]) -> None:
    for g in games:
        g["platform"] = platform(g)


def scan(root: str) -> tuple[list[dict], list[dict]]:
    """→ (games, problems). Public fields only; internal ones start with ``_``."""
    games: list[dict] = []
    problems: list[dict] = []
    base = Path(root).expanduser()
    if not base.is_dir():
        return games, [{"path": str(base), "reason": "library folder not found"}]
    seen: set[str] = set()

    def add(g: dict):
        gid, n = g["id"], 2
        while gid in seen:
            gid, n = f"{g['id']}-{n}", n + 1
        g["id"] = gid
        seen.add(gid)
        games.append(g)

    def top(name: str) -> Path | None:
        for p in base.iterdir():
            if p.is_dir() and p.name.lower() == name:
                return p
        return None

    pc = top("pc")
    for entry in sorted(pc.iterdir()) if pc else []:
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        try:
            gdir, dir_version = _game_dir(entry)
            man = {**_manifest(entry), **_manifest(gdir)}
            title, name_version = split_name(entry.name)
            files, size = _walk(gdir)
            gog = gog_info(gdir, files)
            kind, exe = _pick_exe(files, str(man.get("exe") or gog.get("exe") or ""), title)
            if man.get("kind") in ("portable", "installer", "native"):
                kind = man["kind"]
            workdir = str(man.get("workdir") or (gog.get("workdir") if exe == gog.get("exe") else "") or "")
            title = gog.get("title") or title
            if not kind or (kind != "installer" and not exe):
                problems.append({"path": entry.name, "reason": "no .exe, AppImage or .sh found: add a game.json with \"exe\""})
                continue
            add({"id": "pc-" + slug(str(man.get("title") or title)), "title": str(man.get("title") or title),
                 "version": str(man.get("version") or dir_version or name_version), "kind": kind, "system": "",
                 "size": size, "files": len(files), "exe": exe, "folder": "", "workdir": workdir,
                 "gog": bool(gog), "cover": bool(_cover(gdir) or _cover(entry)), "added": _mtime(entry, gdir),
                 "_dir": str(gdir), "_entry": str(entry), "entry": str(entry.relative_to(base)), "_cover": _cover(gdir) or _cover(entry), "_list": files,
                 "path": str(gdir.relative_to(base))})
        except OSError as err:
            problems.append({"path": entry.name, "reason": str(err)})

    emu = top("emu")
    for sysdir in sorted(emu.iterdir()) if emu else []:
        if not sysdir.is_dir() or not SYSTEM.match(sysdir.name.lower()):
            continue
        system = sysdir.name.lower()
        try:
            entries = sorted(sysdir.iterdir())
        except OSError as err:      # one unreadable folder must not empty the whole library
            problems.append({"path": f"emu/{sysdir.name}", "reason": str(err)})
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_file():
                    if entry.suffix.lower() in ROM_SKIP:
                        continue
                    files, size, gdir, folder = [{"p": entry.name, "s": entry.stat().st_size}], entry.stat().st_size, sysdir, ""
                    title, version = split_name(entry.stem)
                elif entry.is_dir():
                    files, size = _walk(entry)
                    if not files:
                        continue
                    gdir, folder = entry, entry.name
                    title, version = split_name(entry.name)
                else:
                    continue
                cov = None
                for ext in (".jpg", ".png", ".webp"):
                    c = sysdir / (entry.stem + ext) if entry.is_file() else entry / ("cover" + ext)
                    if c.is_file():
                        cov = str(c)
                        break
                add({"id": f"{system}-" + slug(title), "title": title, "version": version, "kind": "rom",
                     "system": system, "size": size, "files": len(files), "exe": "", "folder": folder,
                     "workdir": "", "gog": False, "cover": bool(cov), "added": _mtime(entry), "_dir": str(gdir),
                     "_entry": str(entry), "entry": str(entry.relative_to(base)), "_cover": cov, "_list": files,
                     "path": str(entry.relative_to(base))})
            except OSError as err:
                problems.append({"path": f"{sysdir.name}/{entry.name}", "reason": str(err)})
    _finish(games)
    return games, problems


def platform(g: dict) -> str:
    """Filter key in the app: ``pc`` (Windows), ``linux`` or the emulator system (``snes``, ``psx``…)."""
    return g["system"] if g["kind"] == "rom" else ("linux" if g["kind"] == "native" else "pc")


def _mtime(*paths: Path) -> float:
    best = 0.0
    for p in paths:
        try:
            best = max(best, p.stat().st_mtime)
        except OSError:
            pass
    return best


def public(g: dict) -> dict:
    return {k: v for k, v in g.items() if not k.startswith("_")}


def safe_file(g: dict, rel: str) -> Path | None:
    """The file a download asks for, only if it is one of the game's own files."""
    if any(f["p"] == rel for f in g["_list"]):
        p = Path(g["_dir"]) / rel
        if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(Path(g["_dir"]).resolve()):
            return p
    return None
