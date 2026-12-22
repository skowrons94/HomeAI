"""HomePod speakers: what they play, play/pause/next and volume. Found on their own, nothing to configure.

    [plugins.homepod]

A HomePod announces itself over mDNS (``_airplay._tcp``, model ``AudioAccessory…``). When the Home app lets
"Anyone On the Same Network" use the speakers, pyatv opens the AirPlay 2 remote-control channel without pairing
(transient credentials). One such channel per HomePod stays open: the speaker pushes changes, nothing is polled.

The music plugin sends sound over its own, separate connection. While it plays on a HomePod this plugin shows the
music plugin's queue and hands it play/pause/next, because that stream does not listen to the HomePod's commands.

HomePods are already in Apple Home, so nothing is added to the HomeKit bridge.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import re
import time

from aiohttp import web

from ..core import Entity, Plugin, current_plugin
from ..i18n import _

SERVICE = "_airplay._tcp.local."
STORE = "homepod.devices"
BACKOFF = (5, 15, 60, 300)         # seconds between attempts; an mDNS change retries at once
STABLE = 60                        # a connection that lasted this long restarts the backoff
CONNECT_TIMEOUT = 15
COMMAND_TIMEOUT = 6
FORGET = 30 * 86400
MAX_ART = 3 * 1024 * 1024
KEEP_PROPS = ("deviceid", "features", "flags", "sf", "model", "osvers", "acl", "act", "pw", "pi", "psi", "tsid", "igl")
MODELS = (("AudioAccessory1,", "HomePod"), ("AudioAccessory5,", "HomePod mini"),
          ("AudioAccessorySingle5,", "HomePod mini"), ("AudioAccessory6,", "HomePod (2nd generation)"))
CONTROLS = {"play_pause": "PlayPause", "next": "Next", "previous": "Previous"}


def is_homepod(model) -> bool:
    return str(model or "").startswith("AudioAccessory")


def model_name(model: str) -> str:
    return next((name for prefix, name in MODELS if model.startswith(prefix)), "HomePod")


def denied(props: dict) -> str:
    """Why the speaker says it won't let us in: "" | "password" | "access" (same flags pyatv reads)."""
    try:
        flags = int(props.get("sf") or props.get("flags") or "0x0", 16)
    except ValueError:
        flags = 0
    if str(props.get("pw", "")).lower() == "true" or flags & 0x80:
        return "password"
    if props.get("acl", "0") == "1" or props.get("act", "0") == "2" or flags & 0x208:
        return "access"
    return ""


def refused(err: BaseException | None) -> bool:
    """The speaker answered and refused us (as opposed to: not reachable). pyatv wraps the real reason."""
    while err is not None:
        if type(err).__name__ in ("AuthenticationError", "InvalidCredentialsError"):
            return True
        if getattr(err, "status_code", None) in (401, 403, 470):
            return True
        err = err.__cause__
    return False


async def open_remote(rec: dict, session):
    """The remote-control channel of one HomePod (replaced by a fake in the tests)."""
    import pyatv
    from pyatv.conf import AppleTV, ManualService
    from pyatv.const import Protocol

    conf = AppleTV(rec["address"], rec["name"])
    conf.add_service(ManualService(rec["props"].get("deviceid") or rec["id"], Protocol.AirPlay, rec["port"], rec["props"]))
    return await pyatv.connect(conf, asyncio.get_running_loop(), session=session)


class Speaker:
    """One HomePod, or a stereo pair: ``members`` are mDNS records, the leader is the one we talk to."""

    def __init__(self, plugin: "HomePodPlugin", key: str):
        self.p, self.key = plugin, key
        self.eid = f"homepod.{key.lower()}"
        self.members: list[dict] = []
        self.atv = None
        self.problem = ""           # "" | access | password | offline
        self.playing = None         # last pyatv Playing
        self.volume: int | None = None
        self.artwork = ""
        self.art: tuple[str, bytes, str] | None = None     # key, bytes, mime type
        self._art_id = None
        self._art_task: asyncio.Task | None = None
        self.wake = asyncio.Event()
        self.lost = asyncio.Event()
        self.task: asyncio.Task | None = None

    @property
    def leader(self) -> dict:
        return next((m for m in self.members if m["props"].get("igl") == "1"), self.members[0])

    @property
    def ids(self) -> set[str]:
        return {m["id"] for m in self.members}

    @property
    def paired(self) -> bool:
        return len(self.members) > 1

    @property
    def name(self) -> str:
        name = self.members[0]["name"]
        if self.paired:             # the second speaker of a room is announced as "Kitchen (2)"
            name = re.sub(r"\s*\(\d+\)$", "", name)
        return name if "homepod" in name.lower() else f"HomePod {name}"

    # -- connection -------------------------------------------------------------------------------
    async def run(self) -> None:
        tries = 0
        while True:
            self.wake.clear()
            self.lost.clear()
            since = time.monotonic()
            try:
                await self._connect()
                await self.lost.wait()
                self.p.log.info("%s: connection lost", self.name)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self.problem = denied(self.leader["props"]) or ("access" if refused(err) else "offline")
                if tries == 0:
                    self.p.log.info("%s: %s (%s)", self.name, self.problem, str(err) or type(err).__name__)
            finally:
                await self.disconnect()
            if time.monotonic() - since > STABLE:
                tries = 0
            self.p.publish(self)
            delay = BACKOFF[min(tries, len(BACKOFF) - 1)]
            tries += 1
            try:
                await asyncio.wait_for(self.wake.wait(), delay)
                tries = 0
            except asyncio.TimeoutError:
                pass

    async def _connect(self) -> None:
        atv = await asyncio.wait_for(open_remote(self.leader, self.p.hub.http), CONNECT_TIMEOUT)
        self.atv = atv
        self.problem = ""
        self._listener = _Listener(self, atv)     # pyatv keeps only a weak reference: hold it here
        atv.listener = atv.push_updater.listener = atv.audio.listener = self._listener
        atv.push_updater.start()
        self.playing = await asyncio.wait_for(atv.metadata.playing(), COMMAND_TIMEOUT)
        self.read_volume()
        self.p.log.info("connected to %s (%s)", self.name, self.leader["address"])
        self.p.publish(self)
        self._fetch_art()

    async def disconnect(self) -> None:
        atv, self.atv = self.atv, None
        self.playing, self.artwork, self._art_id = None, "", None
        if self._art_task:
            self._art_task.cancel()
            self._art_task = None
        if atv is not None:
            try:
                atv.push_updater.stop()
                tasks = atv.close()
                if tasks:
                    await asyncio.wait(tasks, timeout=5)
            except Exception as err:
                self.p.log.debug("%s close: %s", self.name, err)

    def feature(self, name: str) -> bool:
        from pyatv.const import FeatureName, FeatureState

        try:
            return self.atv is not None and self.atv.features.in_state(FeatureState.Available, FeatureName[name])
        except Exception:
            return False

    def read_volume(self) -> None:
        if self.feature("Volume"):
            self.volume = round(self.atv.audio.volume)

    # -- pushed by the speaker --------------------------------------------------------------------
    def on_playing(self, playing) -> None:
        self.playing = playing
        self.p.publish(self)
        self._fetch_art()

    def on_volume(self, level: float) -> None:
        self.volume = round(level)
        self.p.sync_music_volume(self)
        self.p.publish(self)

    def _fetch_art(self) -> None:
        """One small picture per track, fetched aside so that a slow one never delays the title."""
        try:
            art_id = self.atv.metadata.artwork_id if self.atv and self.playing and self.playing.title else None
        except Exception:
            art_id = None
        if art_id == self._art_id:
            return
        self._art_id, self.artwork = art_id, ""
        if self._art_task:
            self._art_task.cancel()
        self._art_task = self.p.spawn(self._load_art(self.atv, art_id), "homepod artwork") if art_id else None
        if not art_id:
            self.p.publish(self)

    async def _load_art(self, atv, art_id) -> None:
        try:
            art = await asyncio.wait_for(atv.metadata.artwork(width=300, height=None), 15)
        except Exception as err:
            self.p.log.debug("%s artwork: %s", self.name, err)
            return
        mime = (art.mimetype or "image/jpeg").split(";")[0] if art else ""
        if art_id != self._art_id or not art or not art.bytes or len(art.bytes) > MAX_ART or not mime.startswith("image/"):
            return
        key = hashlib.sha1(art.bytes).hexdigest()[:16]
        self.art = (key, art.bytes, mime)
        self.artwork = f"/api/p/homepod/artwork/{key}"
        self.p.publish(self)


class _Listener:
    def __init__(self, sp: Speaker, atv):
        self.sp, self.atv = sp, atv

    def _mine(self) -> bool:            # late callbacks of a replaced connection are ignored
        return self.sp.atv is self.atv

    def connection_lost(self, exception):
        if self._mine():
            self.sp.lost.set()

    def connection_closed(self):
        self.connection_lost(None)

    def playstatus_update(self, updater, playstatus):
        if self._mine():
            self.sp.on_playing(playstatus)

    def playstatus_error(self, updater, exception):
        self.sp.p.log.debug("%s push error: %s", self.sp.name, exception)

    def volume_update(self, old_level, new_level):
        if self._mine():
            self.sp.on_volume(new_level)

    def volume_device_update(self, output_device, old_level, new_level):
        pass

    def outputdevices_update(self, old_devices, new_devices):
        pass


class HomePodPlugin(Plugin):
    name = "homepod"
    title = "HomePod"
    description = "HomePod speakers: now playing, play/pause and volume. They are found on their own"
    icon = "speaker"
    ui = True

    def __init__(self, hub, config):
        super().__init__(hub, config)
        saved = hub.store.get(STORE, {})
        self.known: dict[str, dict] = saved if isinstance(saved, dict) else {}
        self.speakers: dict[str, Speaker] = {}
        self.browser = None

    async def start(self):
        from zeroconf.asyncio import AsyncServiceBrowser

        await asyncio.to_thread(importlib.import_module, "pyatv")     # takes seconds on a Pi 3; fails early if missing
        self.known = {k: r for k, r in self.known.items() if time.time() - r.get("seen", 0) < FORGET}
        self.regroup()                 # tiles are there at once after a restart, mDNS confirms them
        self.browser = AsyncServiceBrowser(self.hub.zeroconf.zeroconf, [SERVICE], handlers=[self._on_service])

    async def stop(self):
        if self.browser:
            await self.browser.async_cancel()
        await asyncio.gather(*(self._drop(k) for k in list(self.speakers)))

    def spawn(self, coro, name=""):
        """Tasks started from pyatv/mDNS callbacks still belong to this plugin (cancelled on reload/disable)."""
        tok = current_plugin.set(self.name)
        try:
            return self.hub.spawn(coro, name)
        finally:
            current_plugin.reset(tok)

    def status(self):
        return {"speakers": len(self.speakers), "connected": sum(1 for s in self.speakers.values() if s.atv is not None)}

    def attention(self):
        out = []
        for s in self.speakers.values():
            if s.problem not in ("access", "password"):
                continue
            detail = (_("In Apple's Home app: ⋯ → Home Settings → Speakers & TV → turn off Require Password.")
                      if s.problem == "password" else
                      _("In Apple's Home app: ⋯ → Home Settings → Speakers & TV → choose Anyone On the Same Network."))
            out.append({"id": f"denied-{s.key}", "level": "warning", "title": _("{name} doesn't let Casa in", name=s.name),
                        "detail": detail})
        return out

    def routes(self):
        return [web.get("/devices", self.r_devices), web.post("/retry", self.r_retry),
                web.get("/artwork/{key}", self.r_artwork)]

    # -- discovery ----------------------------------------------------------------------------------
    def _on_service(self, zeroconf, service_type, name, state_change):
        from zeroconf import ServiceStateChange

        if state_change is not ServiceStateChange.Removed:     # gone speakers show as lost connections
            self.spawn(self._resolve(service_type, name), "homepod resolve")

    async def _resolve(self, service_type: str, name: str):
        from zeroconf.asyncio import AsyncServiceInfo

        info = AsyncServiceInfo(service_type, name)
        if not await info.async_request(self.hub.zeroconf.zeroconf, 3000):
            return
        props = {}
        for k, v in (info.properties or {}).items():
            props[k.decode(errors="ignore")] = (v or b"").decode(errors="ignore")
        ips = [a for a in info.parsed_addresses() if ":" not in a and not a.startswith(("127.", "169.254."))]
        if ips and is_homepod(props.get("model")):
            self.seen(name[: -len(service_type) - 1], ips[0], info.port, props)

    def seen(self, name: str, address: str, port: int, props: dict) -> None:
        """A HomePod announced itself (first time, or with a new address / name / access setting)."""
        did = re.sub(r"[^0-9A-Fa-f]", "", props.get("deviceid", "")).upper()    # same id as the music plugin's output
        if not did:
            return
        rec = {"id": did, "name": name, "address": address, "port": port or 7000,
               "props": {k: props[k] for k in KEEP_PROPS if k in props}}
        old = self.known.get(did)
        same = old is not None and all(old.get(k) == rec[k] for k in rec)
        if same and time.time() - old.get("seen", 0) < 3600:
            changed = False
        else:
            self.known[did] = {**rec, "seen": time.time()}
            self.hub.store.set(STORE, self.known)
            changed = not same
        if changed:
            self.regroup()
        for s in self.speakers.values():       # announced = powered: no need to sit out the backoff
            if did in s.ids and s.atv is None and (changed or s.problem == "offline"):
                s.wake.set()

    def regroup(self) -> None:
        """One tile per HomePod; the two of a stereo pair share a "tight sync" id and become one."""
        groups: dict[str, list[dict]] = {}
        for did in sorted(self.known):
            rec = self.known[did]
            groups.setdefault(rec["props"].get("tsid") or did, []).append(rec)
        want = {members[0]["id"]: members for members in groups.values()}
        for key in [k for k in self.speakers if k not in want]:
            self.spawn(self._drop(key), "homepod drop")
        for key, members in want.items():
            s = self.speakers.get(key)
            if s is None:
                s = self.speakers[key] = Speaker(self, key)
            before = (s.leader["address"], s.leader["port"]) if s.members else None
            s.members = members
            self._entity(s)
            if s.task is None:
                s.task = self.spawn(s.run(), f"homepod {members[0]['name']}")
            elif before != (s.leader["address"], s.leader["port"]):
                s.lost.set()

    async def _drop(self, key: str) -> None:
        s = self.speakers.pop(key, None)
        if s is None:
            return
        self.hub.remove_entity(s.eid)
        if s.task:
            s.task.cancel()                    # run() closes the connection on its way out
            await asyncio.wait({s.task}, timeout=6)

    # -- entity -------------------------------------------------------------------------------------
    def room_for(self, name: str) -> str:
        """The Home app names a HomePod after its room: use Casa's room of that name when there is one."""
        rooms = [str(r) for r in self.hub.config.get("rooms") or []]
        rooms += [e.room for e in self.hub.entities.values() if e.room and e.plugin != self.name]
        plain = re.sub(r"homepod|mini|\(\d+\)", "", name, flags=re.I).strip().lower()
        return next((r for r in rooms if r.lower() == plain), "")

    def _entity(self, s: Speaker) -> None:
        model = model_name(s.leader["props"].get("model", ""))
        attrs = {"manufacturer": "Apple", "model": model, "icon": "speaker", "output": s.leader["id"],
                 "address": s.leader["address"], "stereo_pair": s.paired}
        e = self.hub.entities.get(s.eid)
        room = self.room_for(s.members[0]["name"])
        if e is None:
            self.hub.add_entity(Entity(
                id=s.eid, name=s.name, kind="media_player", plugin=self.name, room=room, available=False, attrs=attrs,
                state={"on": True, "state": "idle", "title": "", "artist": "", "album": "", "app": "", "artwork": "",
                       "volume": None, "controls": [], "problem": "", "via": ""},
                actions={"play_pause": lambda: self.control(s, "play_pause"), "next": lambda: self.control(s, "next"),
                         "previous": lambda: self.control(s, "previous"),
                         "set_volume": lambda value: self.set_volume(s, value)}))
            return
        ov = self.hub.store.get(f"entity:{s.eid}", {})
        before = (e.name, e.room, dict(e.attrs))
        e.attrs.update(attrs)
        e.name = ov.get("name") or s.name
        e.room = ov.get("room", room or e.room)
        if before != (e.name, e.room, e.attrs):
            self.hub.publish("entity", e.to_json())

    def publish(self, s: Speaker) -> None:
        if self.speakers.get(s.key) is not s:
            return
        e = self.hub.entities.get(s.eid)
        if e and not e.room and "room" not in self.hub.store.get(f"entity:{s.eid}", {}):
            e.room = self.room_for(s.members[0]["name"])      # the plugins that know the rooms start in parallel
            if e.room:
                self.hub.publish("entity", e.to_json())
        state = {"problem": s.problem, "volume": s.volume, "via": ""}
        mp = self.music_player(s)
        if mp is not None:
            state |= {**self.hub.plugins["music"].player_state(mp), "app": "Casa", "via": "music",
                      "controls": list(CONTROLS)}
            state["volume"] = s.volume if s.volume is not None else mp.volume
        else:
            state |= self._own_state(s)
        self.hub.update(s.eid, available=s.atv is not None or mp is not None, **state)

    def _own_state(self, s: Speaker) -> dict:
        pl = s.playing
        name = pl.device_state.name.lower() if pl is not None else "idle"
        state = ("playing" if name == "playing" else "paused" if name in ("paused", "loading", "seeking") else "idle")
        app = None
        try:
            app = s.atv.metadata.app if s.atv and state != "idle" else None
        except Exception:
            pass
        return {"state": state, "title": (pl and pl.title) or "", "artist": (pl and pl.artist) or "",
                "album": (pl and pl.album) or "", "app": (app and app.name) or "", "artwork": s.artwork,
                "position": pl.position if pl else None, "duration": pl.total_time if pl else None,
                "position_at": time.time() if state == "playing" else 0,
                "controls": [a for a, f in CONTROLS.items() if s.feature(f)]}

    # -- together with the music plugin ---------------------------------------------------------------
    def _speaker(self, output_id: str) -> Speaker | None:
        return next((s for s in self.speakers.values() if output_id in s.ids), None)

    def music_player(self, s: Speaker):
        """The music plugin's player when it is the one playing on this HomePod."""
        players = getattr(self.hub.plugins.get("music"), "players", None) or {}
        return next((p for i, p in players.items() if i in s.ids and p.state != "idle"), None)

    def music_changed(self, output_id: str) -> None:
        s = self._speaker(output_id)
        if s is not None:
            self.publish(s)

    def sync_music_volume(self, s: Speaker) -> None:
        """The volume was changed on the speaker or with Siri: the music page must not keep the old one."""
        players = getattr(self.hub.plugins.get("music"), "players", None) or {}
        for i, p in players.items():
            if i in s.ids:
                p.volume_reported(s.volume)

    def volume_of(self, output_id: str) -> int | None:
        s = self._speaker(output_id)
        return s.volume if s is not None and s.atv is not None else None

    async def set_output_volume(self, output_id: str, value: int) -> bool:
        """Volume for the music plugin when it has no stream open. False = this speaker isn't connected here."""
        s = self._speaker(output_id)
        if s is None or s.atv is None:
            return False
        await self._send(s, lambda atv: atv.audio.set_volume(float(value)))
        return True

    # -- actions --------------------------------------------------------------------------------------
    async def _send(self, s: Speaker, make):
        if s.atv is None:
            s.wake.set()
            raise ConnectionError(_("{name} is not connected", name=s.name))
        try:
            return await asyncio.wait_for(make(s.atv), COMMAND_TIMEOUT)
        except asyncio.TimeoutError:
            raise ConnectionError(_("{name} did not answer", name=s.name)) from None

    async def control(self, s: Speaker, key: str):
        mp = self.music_player(s)
        if mp is not None:
            return await {"play_pause": mp.toggle, "next": mp.next, "previous": mp.previous}[key]()
        await self._send(s, lambda atv: getattr(atv.remote_control, key)())

    async def set_volume(self, s: Speaker, value):
        value = max(0, min(100, int(value)))
        mp = self.music_player(s)
        if mp is not None:
            await mp.set_volume(value)
        else:
            await self._send(s, lambda atv: atv.audio.set_volume(float(value)))
        s.volume = value
        self.publish(s)

    # -- routes ---------------------------------------------------------------------------------------
    async def r_devices(self, request):
        return web.json_response([
            {"entity": s.eid, "output": s.leader["id"], "name": s.name, "model": model_name(s.leader["props"].get("model", "")),
             "address": s.leader["address"], "stereo_pair": s.paired, "connected": s.atv is not None, "problem": s.problem}
            for s in self.speakers.values()])

    async def r_retry(self, request):
        for s in self.speakers.values():
            if s.atv is None:
                s.wake.set()
        return web.json_response({"ok": True})

    async def r_artwork(self, request):
        key = request.match_info["key"]
        art = next((s.art for s in self.speakers.values() if s.art and s.art[0] == key), None)
        if art is None:
            raise web.HTTPNotFound()
        return web.Response(body=art[1], content_type=art[2], headers={"Cache-Control": "max-age=86400"})


PLUGIN = HomePodPlugin
