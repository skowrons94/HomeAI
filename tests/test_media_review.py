"""Regressions from the media backend review. Run: python tests/test_media_review.py"""

import asyncio
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub.plugins.media.downloads import Downloads  # noqa: E402
from hub.plugins.media.subs_scan import Scanner  # noqa: E402
from hub.plugins.media.subtitles import sha  # noqa: E402
from hub.plugins.media.watcher import Watcher  # noqa: E402
from hub.store import Store  # noqa: E402


def test_scanner_counts_with_one_query_off_the_loop():
    """refresh() did one store.get per library file on the event loop (>1 s on the Pi)."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "t.db")
        subs = SimpleNamespace(store=store, enabled=True, lang="it", _running=set(),
                               state=lambda p: store.get(f"media.subs.{sha(p)}"))
        sc = Scanner(subs, None, {})
        sc.items = [{"path": f"/m/{i}.mkv", "has_sub": False} for i in range(50)]
        store.set(f"media.subs.{sha('/m/0.mkv')}", {"status": "in_sync"})
        store.set(f"media.subs.{sha('/m/1.mkv')}", {"status": "not_found", "checked_at": 0})
        calls, thread = [], []
        orig_get, orig_q = store.get, store.query

        def get(k, d=None):
            calls.append(k)
            return orig_get(k, d)

        def query(sql, params=()):
            thread.append(threading.current_thread() is threading.main_thread())
            return orig_q(sql, params)
        store.get, store.query = get, query
        sc.surveyed_at = 1e18  # skip the survey
        asyncio.run(sc.refresh())
        assert not [k for k in calls if k.startswith("media.subs.") and k != "media.subs.scan"], calls[:3]
        assert thread == [False]  # one query, in a worker thread
        assert sc.counts["found"] == 1 and sc.counts["todo"] == 49, sc.counts


class Notifier:
    async def send(self, *a, **k):
        pass


def watcher(tmp):
    hub = SimpleNamespace(store=Store(Path(tmp) / "w.db"), publish=lambda *a: None, notify=Notifier())
    return Watcher(SimpleNamespace(hub=hub), {})


def test_notify_once_keeps_english_grace_timer():
    """_notify_once saved the stale row data and erased the en_seen timer _best had just written,
    so an English-only episode never left its Italian grace period while others were notified."""
    with tempfile.TemporaryDirectory() as tmp:
        w = watcher(tmp)
        w.store.execute("INSERT INTO media_watchlist (key,id,type,title,auto_download,added,data) "
                        "VALUES ('series:1','1','series','S',0,0,'{}')")
        row = w.get("series:1")                       # loaded at the start of the check
        w._save_data("series:1", {"en_seen:1:1": 123})  # _best records the timer meanwhile
        asyncio.run(w._notify_once(row, "found:1:2", "t", "b"))
        data = w.get("series:1")["data"]
        assert data.get("en_seen:1:1") == 123 and "found:1:2" in data["notified"], data


def test_check_is_not_reentrant():
    with tempfile.TemporaryDirectory() as tmp:
        w = watcher(tmp)
        w.store.execute("INSERT INTO media_watchlist (key,id,type,title,auto_download,added,data) "
                        "VALUES ('movie:1','1','movie','M',1,0,'{}')")
        runs = []

        async def slow(row):
            runs.append(1)
            await asyncio.sleep(0.05)
        w._check_movie = slow

        async def go():
            await asyncio.gather(w.check("movie:1"), w.check("movie:1"))
        asyncio.run(go())
        assert runs == [1]
        asyncio.run(w.check("movie:1"))  # and it can run again afterwards
        assert runs == [1, 1]


def test_seeding_torrent_removed_by_hand_is_finished():
    with tempfile.TemporaryDirectory() as tmp:
        hub = SimpleNamespace(store=Store(Path(tmp) / "t.db"), publish=lambda *a: None)

        class Tr:
            async def torrents(self, hashes, files=False):
                return []

            async def session(self):
                return {}
        d = Downloads(SimpleNamespace(hub=hub, transmission=Tr()), {})
        d.store.execute("INSERT INTO media_downloads (hash,name,key,type,title,added,state) "
                        "VALUES ('h1','n','movie:1','movie','T',0,'seeding')")
        asyncio.run(d.poll())
        assert d.rows()[0]["state"] == "imported"
        assert d.rows(True) == []


def test_subtitles_of_longer_episode_number_are_not_siblings():
    """Deleting "S01E10" also deleted the subtitles of "S01E100" (prefix match)."""
    import os
    from hub.plugins.media.files import siblings_of
    with tempfile.TemporaryDirectory() as tmp:
        for n in ("Show - S01E10.mkv", "Show - S01E10.it.srt", "Show - S01E10.srt",
                  "Show - S01E100.mkv", "Show - S01E100.it.srt"):
            open(os.path.join(tmp, n), "w").close()
        got = sorted(Path(p).name for p in siblings_of(os.path.join(tmp, "Show - S01E10.mkv")))
        assert got == ["Show - S01E10.it.srt", "Show - S01E10.srt"], got


def test_watcher_skips_failed_release():
    """A release whose download failed was re-added on every check (every 3 h)."""
    with tempfile.TemporaryDirectory() as tmp:
        w = watcher(tmp)
        rel = [{"hash": "ABC", "rejected": False, "language": "it"},
               {"hash": "def", "rejected": False, "language": "it"}]

        async def find_releases(item, season, episode):
            return {"releases": rel}
        w.plugin.find_releases = find_releases
        w.plugin.downloads = SimpleNamespace(failed_hashes=lambda: {"abc"})
        best, _en = asyncio.run(w._best({"type": "movie", "id": 1}))
        assert best["hash"] == "def"


if __name__ == "__main__":
    test_subtitles_of_longer_episode_number_are_not_siblings()
    test_watcher_skips_failed_release()
    test_scanner_counts_with_one_query_off_the_loop()
    test_notify_once_keeps_english_grace_timer()
    test_check_is_not_reentrant()
    test_seeding_torrent_removed_by_hand_is_finished()
    print("media review OK")
