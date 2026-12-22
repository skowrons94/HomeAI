"""Post-processing (import into the library) with a fake Transmission torrent.
Run: python tests/test_media_import.py"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub.plugins.media.downloads import Downloads  # noqa: E402
from hub.store import Store  # noqa: E402


class FakeLibrary:
    def __init__(self, shows):
        self.shows = shows

    def find_show(self, titles, year=None):
        return self.shows.get(titles[0])


class FakeMeta:
    async def episodes(self, type_, id_, season):
        return [{"episode": 1, "title": "Groundhogs"}, {"episode": 2, "title": "Soubise"}]


def make(tmp, mode, shows=None):
    hub = SimpleNamespace(store=Store(Path(tmp) / "t.db"), publish=lambda *a: None)
    plugin = SimpleNamespace(hub=hub, transmission=None, library=FakeLibrary(shows or {}),
                             metadata=FakeMeta())
    cfg = {"download_dir": f"{tmp}/dl", "movies_dir": f"{tmp}/movies",
           "series_dir": f"{tmp}/series", "post_process": mode}
    for k in ("movies_dir", "series_dir"):  # the library roots exist (a NAS share is mounted)
        os.makedirs(cfg[k], exist_ok=True)
    d = Downloads(plugin, cfg)

    async def no_remove(h, delete_data):
        pass
    d._remove_torrent = no_remove
    return d


def touch(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)


def test_series_pack_move():
    with tempfile.TemporaryDirectory() as tmp:
        pack = "The.Bear.S04.ITA.ENG.1080p.WEB-DL-MeM"
        files = [f"{pack}/The.Bear.S04E01.ITA.ENG.1080p.WEB-DL-MeM.mkv",
                 f"{pack}/The.Bear.S04E02.ITA.ENG.1080p.WEB-DL-MeM.mkv",
                 f"{pack}/The.Bear.S04E02.ITA.ENG.1080p.WEB-DL-MeM.ita.srt",
                 f"{pack}/Sample/sample.mkv", f"{pack}/info.nfo"]
        for f in files:
            touch(f"{tmp}/dl/{f}", 30_000_000 if f.endswith(".mkv") and "ample" not in f else 100)
        existing = f"{tmp}/series/The Bear"
        os.makedirs(existing)
        d = make(tmp, "move", {"The Bear": {"path": existing}})
        row = {"hash": "x", "type": "series", "title": "The Bear", "year": 2022, "season": 4,
               "episode": None, "file_idx": None, "quality": "1080p",
               "data": {"titles": ["The Bear"], "id": "tt14452776"}}
        t = {"downloadDir": f"{tmp}/dl",
             "files": [{"name": f, "length": os.path.getsize(f"{tmp}/dl/{f}")} for f in files]}
        out = asyncio.run(d._do_import(row, t))
        got = sorted(os.listdir(f"{existing}/Season 4"))
        assert got == ["The Bear - S04E01 - Groundhogs WEB-DL 1080p.mkv",
                       "The Bear - S04E02 - Soubise WEB-DL 1080p.it.srt",
                       "The Bear - S04E02 - Soubise WEB-DL 1080p.mkv"], got
        assert len(out) == 2
        assert not os.path.exists(f"{tmp}/dl/{pack}")      # cleaned up inside download_dir
        assert os.path.isdir(f"{tmp}/dl")                  # but never the download dir itself


def test_movie_copy_single_file_from_pack():
    with tempfile.TemporaryDirectory() as tmp:
        files = ["Conclave (2024) 1080p ITA ENG.mkv", "Conclave (2024) 1080p ITA ENG.it.srt"]
        for f in files:
            touch(f"{tmp}/dl/{f}", 40_000_000 if f.endswith("mkv") else 50)
        d = make(tmp, "copy")
        row = {"hash": "y", "type": "movie", "title": "Conclave", "year": 2024, "season": None,
               "episode": None, "file_idx": None, "quality": "1080p bluray", "data": {}}
        t = {"downloadDir": f"{tmp}/dl",
             "files": [{"name": f, "length": os.path.getsize(f"{tmp}/dl/{f}")} for f in files]}
        asyncio.run(d._do_import(row, t))
        got = sorted(os.listdir(f"{tmp}/movies/Conclave (2024)"))
        assert got == ["Conclave (2024) 1080p bluray.it.srt", "Conclave (2024) 1080p bluray.mkv"], got
        assert os.path.exists(f"{tmp}/dl/{files[0]}")      # copy keeps the seed


class AnimeMeta:
    """TMDB-style: seasons of 2 and 3 episodes, numbered absolutely (season 2 = 3-5)."""
    async def details(self, type_, id_):
        return {"seasons": [{"season": 1}, {"season": 2}]}

    async def episodes(self, type_, id_, season):
        return [{"episode": n, "title": f"Ep {n}"} for n in ([1, 2] if season == 1 else [3, 4, 5])]


def test_anime_absolute_numbers():
    from hub.plugins.media.ranking import absolute_episode
    assert absolute_episode("[Anime Time] Naruto Shippuden - 033 - The Rasengan.mkv") == 33
    assert absolute_episode("Naruto Shippuden Episode 414 On the Brink of Death.mkv") == 414
    assert absolute_episode("[Anime Time] The Last - Naruto The Movie 07 (2014).mkv") is None
    assert absolute_episode("Show - 2014 - Special.mkv") is None
    with tempfile.TemporaryDirectory() as tmp:
        pack = "[Anime Time] Show Complete (001-005 + Movies) [1080p]"
        files = [f"{pack}/Season 01/[Anime Time] Show - 002 - Two.mkv",
                 f"{pack}/Season 02/[Anime Time] Show - 004 - Four.mkv",
                 f"{pack}/Movies/[Anime Time] Show The Movie (2010).mkv"]
        for f in files:
            touch(f"{tmp}/dl/{f}", 30_000_000)
        d = make(tmp, "copy")
        d.plugin.metadata = AnimeMeta()
        row = {"hash": "z", "type": "series", "title": "Show", "year": 2007, "season": None,
               "episode": None, "file_idx": None, "quality": "1080p",
               "data": {"titles": ["Show"], "id": "tmdb:1"}}
        t = {"downloadDir": f"{tmp}/dl",
             "files": [{"name": f, "length": 30_000_000} for f in files]}
        out = asyncio.run(d._do_import(row, t))
        assert sorted(os.path.relpath(p, f"{tmp}/series") for p in out) == [
            "Show/Season 1/Show - S01E02 - Ep 2.mkv",
            "Show/Season 2/Show - S02E04 - Ep 4.mkv"], out


def test_dropped_share_waits_and_keeps_torrent():
    """2026-11-26 on the Pi: the NAS share dropped, /mnt/media was an empty root-owned
    directory, and imports removed the torrent and then failed with "Permission denied"."""
    from hub.plugins.media.downloads import LibraryUnavailable
    from hub.plugins.media.files import root_problem
    with tempfile.TemporaryDirectory() as tmp:
        files = ["Film (2024) 1080p.mkv"]
        touch(f"{tmp}/dl/{files[0]}", 40_000_000)
        d = make(tmp, "move")
        removed = []

        async def remove(h, delete_data):
            removed.append(h)
        d._remove_torrent = remove
        row = {"hash": "z", "type": "movie", "title": "Film", "year": 2024, "season": None,
               "episode": None, "file_idx": None, "quality": "1080p", "data": {}}
        t = {"downloadDir": f"{tmp}/dl", "files": [{"name": files[0], "length": 40_000_000}]}
        # while the library had content, its device is remembered
        touch(f"{tmp}/movies/Old (2000)/Old (2000).mkv", 10)
        assert root_problem(f"{tmp}/movies", d.store) is None
        # now it is empty and on "another device": the mount point left behind by a dropped share
        import shutil
        shutil.rmtree(f"{tmp}/movies/Old (2000)")
        key = next(k for k in [r["key"] for r in d.store.query("SELECT key FROM kv")] if k.startswith("media.root_dev."))
        d.store.set(key, -1)
        try:
            asyncio.run(d._do_import(row, t))
            raise AssertionError("import should wait")
        except LibraryUnavailable as err:
            assert "NAS" in str(err), err
        assert removed == [] and os.path.exists(f"{tmp}/dl/{files[0]}")  # torrent and data untouched
        # an unwritable or missing root is refused too
        assert root_problem(f"{tmp}/nowhere", d.store)
        os.chmod(f"{tmp}/series", 0o500)
        try:
            assert root_problem(f"{tmp}/series", d.store) and root_problem(f"{tmp}/series", d.store, write=False) is None
        finally:
            os.chmod(f"{tmp}/series", 0o700)


def job(tmp, files, **kw):
    for f in files:
        touch(f"{tmp}/dl/{f}", 30_000_000)
    return {"downloadDir": f"{tmp}/dl", "files": [{"name": f, "length": 30_000_000} for f in files]}


def show_row(**kw):
    return {"hash": "h", "type": "series", "title": "Show", "year": 2024, "season": 1, "episode": None,
            "file_idx": None, "quality": "1080p", "data": {"titles": ["Show"], "id": "1"}, **kw}


def test_unimported_videos_survive_the_cleanup():
    for mode in ("move", "copy"):
        with tempfile.TemporaryDirectory() as tmp:
            d = make(tmp, mode)
            t = job(tmp, ["P/Show S01E01.mkv", "P/Show the other one.mkv", "P/sample.mkv"])
            row = show_row()
            asyncio.run(d._do_import(row, t))
            assert row["data"]["left"] == 1, row["data"]
            assert os.path.exists(f"{tmp}/dl/P/Show the other one.mkv")
        with tempfile.TemporaryDirectory() as tmp:  # a two-film collection added as one film
            d = make(tmp, mode)
            row = show_row(type="movie", title="One", season=None)
            asyncio.run(d._do_import(row, job(tmp, ["C/One.mkv", "C/Two.mkv"])))
            assert row["data"]["left"] == 1 and len(os.listdir(f"{tmp}/dl/C")) >= 1


def test_episode_numbers_inside_a_season():
    class Restarting(AnimeMeta):
        async def episodes(self, type_, id_, season):
            return [{"episode": n, "title": f"Ep {n}"} for n in (1, 2, 3)]
    with tempfile.TemporaryDirectory() as tmp:
        d = make(tmp, "copy")
        d.plugin.metadata = Restarting()
        out = asyncio.run(d._do_import(show_row(season=2), job(tmp, ["P/Show - 01.mkv"])))
        assert out[0].endswith("Show/Season 2/Show - S02E01 - Ep 1.mkv"), out
        out = asyncio.run(d._do_import(show_row(season=None), job(tmp, ["P/Season 2/Show - 02.mkv"])))
        assert out[0].endswith("Season 2/Show - S02E02 - Ep 2.mkv"), out


def test_unwanted_files_are_not_looked_for():
    with tempfile.TemporaryDirectory() as tmp:
        d = make(tmp, "move")
        t = job(tmp, ["P/Show.S01E01.mkv"])
        t["files"] += [{"name": "P/Show.S01E02.mkv", "length": 30_000_000, "bytesCompleted": 0},
                       {"name": "P/Show.S01E02.srt", "length": 10, "bytesCompleted": 0}]
        t["wanted"] = [1, 0, 0]
        out = asyncio.run(d._do_import(show_row(file_idx=0), t))
        assert len(out) == 1 and not os.path.exists(f"{tmp}/dl/P"), out


def test_interrupted_move_retries_with_the_same_names():
    import errno
    from hub.plugins.media import downloads as mod
    with tempfile.TemporaryDirectory() as tmp:
        d = make(tmp, "move")
        t = job(tmp, ["P/Show S01E01.mkv", "P/Show S01E02.mkv"])
        real, calls = mod.os.replace, []

        def flaky(a, b):
            calls.append(a)
            if len(calls) == 2:
                raise OSError(errno.EIO, "I/O error")
            real(a, b)
        mod.os.replace = flaky
        try:
            asyncio.run(d._do_import(show_row(), t))
            raise AssertionError("should wait")
        except mod.LibraryUnavailable:
            pass
        finally:
            mod.os.replace = real

        async def no_titles(row):
            return {}
        d._episode_titles = no_titles  # metadata unreachable on the retry
        out = asyncio.run(d._do_import(show_row(), d.store.get("media.import.h")))
        assert all(os.path.exists(p) for p in out) and len(out) == 2, out


def test_remake_gets_its_own_folder():
    from hub.plugins.media.library import Library
    with tempfile.TemporaryDirectory() as tmp:
        d = make(tmp, "move")
        touch(f"{tmp}/series/Show (1980)/Season 1/Show S01E01.mkv", 5)
        d.plugin.library = lib = Library(SimpleNamespace(hub=SimpleNamespace(store=d.store)),
                                         {"series_dir": f"{tmp}/series"})
        asyncio.run(lib.scan())
        assert lib.find_show(["Show"], 1980) and lib.find_show(["Show"]) and not lib.find_show(["Show"], 2024)
        assert d._show_dir(show_row()) == f"{tmp}/series/Show (2024)"


def test_second_episode_of_a_pack_joins_the_first():
    with tempfile.TemporaryDirectory() as tmp:
        d = make(tmp, "move")

        async def add(*a, **k):
            return {"hash": "p"}
        d.tr = SimpleNamespace(add=add)
        item = {"type": "series", "id": "1", "title": "Show"}
        for ep, idx in ((1, 0), (2, 1)):
            asyncio.run(d.add(item, {"hash": "p", "name": "pack", "file_idx": idx}, 1, ep))
        row = d.row("p")
        assert row["data"]["idxs"] == [0, 1] and row["episode"] is None and row["season"] == 1, row


def test_transmission_timeout_says_so():
    from hub.plugins.media.transmission import Transmission, TransmissionError

    class Slow:
        def post(self, *a, **k):
            raise asyncio.TimeoutError()
    with tempfile.TemporaryDirectory() as tmp:
        d = make(tmp, "move")
        d.tr = Transmission({})
        d.tr.http = Slow()
        try:
            asyncio.run(d.tr.call("torrent-get"))
            raise AssertionError("no error")
        except TransmissionError as err:
            assert "torrent-get" in str(err), err
        d.ok = True
        asyncio.run(d.poll())
        assert d.ok is True  # one slow answer is not an outage
        asyncio.run(d.poll())
        asyncio.run(d.poll())
        assert d.ok is False and d.error


def test_scans_see_new_files_and_survive_a_dropping_share():
    import errno
    from hub.plugins.media import library as mod
    with tempfile.TemporaryDirectory() as tmp:
        d = make(tmp, "move")
        lib = mod.Library(SimpleNamespace(hub=SimpleNamespace(store=d.store)), {"movies_dir": f"{tmp}/movies"})

        async def two():
            first = asyncio.create_task(lib.scan())
            await asyncio.sleep(0)  # the first one is running
            touch(f"{tmp}/movies/Free Samples (2012)/Free Samples (2012).mkv", 5)
            await lib.scan()
            await first
        asyncio.run(two())
        assert lib.find_movie(["Free Samples"], 2012)
        real = mod.os.scandir

        def dropping(p):
            if str(p).endswith("(2012)"):
                raise OSError(errno.EHOSTDOWN, "Host is down")
            return real(p)
        mod.os.scandir = dropping
        try:
            asyncio.run(lib.scan())
        finally:
            mod.os.scandir = real
        assert lib.stats()["movies"] == 1  # the index is kept


if __name__ == "__main__":
    ran = [fn() for name, fn in list(globals().items()) if name.startswith("test_")]
    print(f"{len(ran)} tests passed")
