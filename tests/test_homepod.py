"""HomePods: found over mDNS, state pushed by the speaker, commands, access refused, stereo pairs, music plugin."""

import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hub.core import Entity, Hub  # noqa: E402
from hub.plugins import homepod, network  # noqa: E402
from hub.plugins.music.outputs import AirPlayOutput  # noqa: E402
from hub.plugins.music.player import Output, Player  # noqa: E402

PROPS = {"deviceid": "AA:00:00:00:00:FF", "features": "0x4A7FCA00,0x3C356BD0", "flags": "0x80404", "acl": "0",
         "model": "AudioAccessory5,1", "igl": "1"}
ID = "AA00000000FF"
EID = "homepod.aa00000000ff"


def playing(state="Playing", title="Song", **kw):
    return NS(device_state=NS(name=state), title=title, artist="Band", album="Disc", position=10, total_time=200, **kw)


class FakeATV:
    def __init__(self, log, now=None):
        self.log, self.now, self.closed = log, now or playing("Idle", None), False
        self.available = {"Volume"}
        self.push_updater = NS(start=lambda: None, stop=lambda: None, listener=None)
        self.audio = NS(volume=28.5, set_volume=self._vol, listener=None)
        self.metadata = NS(playing=self._playing, artwork_id=None, artwork=self._art, app=NS(name="Music"))
        self.remote_control = NS(**{k: self._press(k) for k in ("play_pause", "next", "previous")})
        self.features = NS(in_state=lambda st, f: f.name in self.available)
        self.listener = None

    async def _playing(self):
        return self.now

    async def _art(self, width, height):
        return NS(bytes=b"\xff\xd8img", mimetype="image/jpeg")

    async def _vol(self, v):
        self.log.append(("volume", v))

    def _press(self, k):
        async def press():
            self.log.append(k)
        return press

    def close(self):
        self.closed = True
        return set()


class Env:
    """A hub with the plugin and a fake pyatv; no sockets."""

    def __init__(self, tmp, connect=None):
        self.hub = Hub({"homekit": {"enabled": False}, "rooms": ["Cucina", "Studio"]}, Path(tmp))
        self.log, self.atvs, self.targets = [], [], []

        async def fake(rec, session):
            self.targets.append(rec["address"])
            if connect:
                connect(rec)
            self.atvs.append(FakeATV(self.log))
            return self.atvs[-1]
        homepod.open_remote = fake
        self.p = homepod.HomePodPlugin(self.hub, {})
        self.hub.plugins["homepod"] = self.p

    @property
    def e(self):
        return self.hub.entities[EID]

    async def close(self):
        await self.p.stop()
        self.hub.store.close()


def case(connect=None, **kw):
    def deco(fn):
        def run():
            async def go():
                with tempfile.TemporaryDirectory() as d:
                    env = Env(d, connect)
                    try:
                        await fn(env)
                    finally:
                        await env.close()
            old = homepod.BACKOFF, homepod.open_remote
            homepod.BACKOFF = kw.get("backoff", (0.02, 0.02))
            try:
                asyncio.run(go())
            finally:
                homepod.BACKOFF, homepod.open_remote = old
        return run
    return deco


tick = lambda s=0.05: asyncio.sleep(s)  # noqa: E731


async def until(cond, limit=5.0):
    """Wait for something to happen, however busy the computer is."""
    end = asyncio.get_running_loop().time() + limit
    while not cond() and asyncio.get_running_loop().time() < end:
        await asyncio.sleep(0.01)


@case()
async def test_found_named_and_placed_in_its_room(env):
    env.p.seen("Cucina", "192.168.0.70", 7000, PROPS)
    assert (env.e.name, env.e.room, env.e.available) == ("HomePod Cucina", "Cucina", False)
    await tick()
    assert env.e.available and env.e.state["volume"] == 28 and env.e.state["state"] == "idle"
    assert env.e.attrs["model"] == "HomePod mini" and env.e.attrs["output"] == ID
    assert env.e.state["controls"] == []            # idle: nothing to pause
    assert env.p.attention() == []
    assert "turn_off" not in env.e.actions
    assert homepod.is_homepod("AudioAccessory6,1") and not homepod.is_homepod("AppleTV6,2")


@case()
async def test_pushed_state_artwork_and_commands(env):
    env.p.seen("Cucina", "192.168.0.70", 7000, PROPS)
    await tick()
    atv = env.atvs[0]
    atv.available |= {"PlayPause", "Next"}
    atv.metadata.artwork_id = "a1"
    atv.listener.playstatus_update(None, playing())
    await tick()
    st = env.e.state
    assert (st["state"], st["title"], st["artist"], st["app"]) == ("playing", "Song", "Band", "Music")
    assert st["controls"] == ["play_pause", "next"] and st["artwork"].startswith("/api/p/homepod/artwork/")
    r = await env.p.r_artwork(NS(match_info={"key": st["artwork"].rsplit("/", 1)[1]}))
    assert r.body == b"\xff\xd8img"
    atv.audio.listener.volume_update(28, 41.4)
    assert st["volume"] == 41
    await env.hub.call(EID, "play_pause")
    await env.hub.call(EID, "set_volume", value=130)
    assert env.log == ["play_pause", ("volume", 100.0)]
    atv.metadata.artwork_id = None
    atv.listener.playstatus_update(None, playing("Idle", None))
    assert st["state"] == "idle" and st["title"] == "" and st["artwork"] == ""


@case()
async def test_lost_connection_is_replaced_and_old_callbacks_ignored(env):
    env.p.seen("Cucina", "192.168.0.70", 7000, PROPS)
    await tick()
    first = env.atvs[0]
    old = first.listener
    old.connection_lost(None)
    await until(lambda: len(env.atvs) == 2 and env.e.available)
    assert first.closed and len(env.atvs) == 2 and env.e.available
    old.playstatus_update(None, playing(title="stale"))
    old.connection_closed()
    await tick()
    assert env.e.state["title"] == "" and len(env.atvs) == 2


@case()
async def test_new_address_reconnects(env):
    env.p.seen("Cucina", "192.168.0.70", 7000, PROPS)
    await tick()
    env.p.seen("Cucina", "192.168.0.70", 7000, PROPS)       # the same announcement again: nothing happens
    await tick()
    assert env.targets == ["192.168.0.70"]
    env.p.seen("Cucina", "192.168.0.71", 7000, PROPS)
    await tick(0.1)
    assert env.targets == ["192.168.0.70", "192.168.0.71"] and env.e.attrs["address"] == "192.168.0.71"


class HttpError(Exception):
    status_code = 470


ALLOWED = {"v": False}


def refuse(rec):
    if not ALLOWED["v"]:
        raise RuntimeError("Failed to set up remote control channel") from HttpError()


@case(refuse, backoff=(30,))
async def test_access_denied_names_the_setting_and_recovers_when_changed(env):
    ALLOWED["v"] = False
    env.p.seen("Cucina", "192.168.0.70", 7000, {**PROPS, "acl": "1"})
    await tick()
    assert not env.e.available and env.e.state["problem"] == "access"
    from hub import i18n
    i18n.set_language("en")
    hint = env.p.attention()[0]
    assert "Speakers & TV" in hint["detail"] and "Anyone On the Same Network" in hint["detail"]
    i18n.set_language("it")
    assert "Tutte le persone sulla stessa rete" in env.p.attention()[0]["detail"]
    try:
        await env.hub.call(EID, "play_pause")
        raise AssertionError("must fail")
    except ConnectionError:
        pass
    ALLOWED["v"] = True
    env.p.seen("Cucina", "192.168.0.70", 7000, PROPS)       # the HomePod announces the new setting: no 30 s wait
    await tick()
    assert env.e.available and env.e.state["problem"] == "" and env.p.attention() == []


def test_reasons():
    assert homepod.denied(PROPS) == ""
    assert homepod.denied({**PROPS, "pw": "true"}) == "password"
    assert homepod.denied({**PROPS, "act": "2"}) == "access"
    assert homepod.refused(HttpError()) and not homepod.refused(OSError("no route"))


@case()
async def test_two_homepods_and_a_stereo_pair(env):
    env.p.seen("Cucina", "10.0.0.1", 7000, PROPS)
    env.p.seen("Studio", "10.0.0.2", 7000, {**PROPS, "deviceid": "AA:00:00:00:00:01", "tsid": "pair", "igl": "0"})
    env.p.seen("Studio (2)", "10.0.0.3", 7000, {**PROPS, "deviceid": "AA:00:00:00:00:02", "tsid": "pair", "igl": "1"})
    await tick(0.15)
    ids = sorted(e.id for e in env.hub.entities.values())
    assert ids == ["homepod.aa0000000001", EID], ids
    pair = env.hub.entities["homepod.aa0000000001"]
    assert pair.name == "HomePod Studio" and pair.room == "Studio" and pair.attrs["stereo_pair"]
    assert pair.attrs["output"] == "AA0000000002" and env.targets[-1] == "10.0.0.3"      # talks to the leader
    # split again: two tiles
    env.p.seen("Studio (2)", "10.0.0.3", 7000, {**PROPS, "deviceid": "AA:00:00:00:00:02"})
    await tick()
    assert len(env.hub.entities) == 3


class FakeOut(Output):
    id, name = ID, "Cucina"

    async def stream(self, path, offset=0.0, track=None):
        await asyncio.sleep(60)

    async def set_volume(self, v):
        self.vol = v


@case()
async def test_music_playing_on_the_homepod_is_one_player(env):
    from hub.plugins.music import MusicPlugin

    m = MusicPlugin(env.hub, {})
    m.players, m.active, m.eid, m.outs = {}, None, "music.player", {ID: {"id": ID, "name": "Cucina", "address": "x"}}
    env.hub.plugins["music"] = m
    env.hub.add_entity(Entity("music.player", "Music", "media_player", "music"))
    env.p.seen("Cucina", "192.168.0.70", 7000, PROPS)
    await tick()
    assert m.player_for(ID).volume == 28 and m.active is None
    m.players[ID] = pl = Player(FakeOut(), lambda t: asyncio.sleep(0, "/x"), m.spawn, m._player_changed)
    await pl.play([{"id": "1", "title": "One", "cover": "c1"}, {"id": "2", "title": "Two"}])
    await tick()
    st = env.e.state
    assert (st["state"], st["title"], st["via"], st["app"]) == ("playing", "One", "music", "Casa")
    env.atvs[0].listener.playstatus_update(None, playing(title="what AirPlay says"))
    assert st["title"] == "One"
    await env.hub.call(EID, "next")                       # goes to the queue, not to the HomePod
    await env.hub.call(EID, "set_volume", value=20)
    await tick()
    assert st["title"] == "Two" and pl.output.vol == 20 and env.log == []
    env.atvs[0].audio.listener.volume_update(20, 35)     # Siri
    assert pl.volume == 35 and st["volume"] == 35
    await env.hub.call(EID, "play_pause")
    assert pl.state == "paused" and st["state"] == "paused"
    await pl.stop()
    assert st["via"] == "" and st["title"] == "what AirPlay says"
    # volume from the music page with no stream open goes over the open channel
    out = AirPlayOutput(m, m.outs[ID])
    await out.set_volume(15)
    assert env.log == [("volume", 15.0)] and out.atv is None


@case()
async def test_known_speakers_are_there_after_a_restart(env):
    env.p.seen("Cucina", "192.168.0.70", 7000, PROPS)
    again = homepod.HomePodPlugin(env.hub, {})
    assert again.known[ID]["address"] == "192.168.0.70"


ARP = """IP address       HW type     Flags       HW address            Mask     Device
192.168.0.70     0x1         0x2         aa:00:00:00:00:f6     *        eth0
192.168.0.9      0x1         0x0         00:00:00:00:00:00     *        eth0
192.168.0.10     0x1         0x0         aa:00:00:00:00:f7     *        eth0
"""


def test_network_page():
    assert network.parse_proc_arp(ARP) == [("192.168.0.70", "aa:00:00:00:00:f6")]
    assert network.parse_arp_an("? (10.0.0.1) at 4:00:00:00:00:f6 on en0 ifscope [ethernet]\n"
                                "? (10.0.0.2) at (incomplete) on en0") == [("10.0.0.1", "4:00:00:00:00:f6")]

    async def run():
        with tempfile.TemporaryDirectory() as d:
            hub = Hub({"homekit": {"enabled": False}, "plugins": {}}, Path(d))
            p = network.NetworkPlugin(hub, {})
            table = Path(d) / "arp"
            table.write_text(ARP)
            old, network.ARP_TABLE = network.ARP_TABLE, table
            try:
                await p._read_arp()
            finally:
                network.ARP_TABLE = old
            dev = p.devices["192.168.0.70"]
            assert dev["mac"] == "aa:00:00:00:00:f6" and len(p.devices) == 1
            dev.update(name="Cucina", model="AudioAccessory5,1")
            assert network.classify(dev) == ("homepod", "homepod")
            assert "Cucina" in p.attention()[0]["title"]
            hub.config["plugins"]["homepod"] = {"enabled": False}      # turned off on purpose: no nagging
            assert p.attention() == []
            hub.store.close()
    asyncio.run(run())


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
