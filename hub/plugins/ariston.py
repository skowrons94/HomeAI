"""Ariston NET boilers (cloud API through the ``ariston`` library).

Entities: one ``climate`` per heating zone (off / heat / auto = time program)
and one ``water_heater`` for domestic hot water. Both are exposed to HomeKit as
thermostats, exactly like the original standalone bridge.

    [plugins.ariston]
    username = "..."
    password = "..."
    gateway = ""              # empty = first boiler on the account
    poll_interval = 120       # seconds, >= 60 (Ariston rate-limits)
    expose_hot_water = true
    zone_names = { "1" = "Heating" }
    room = "Casa"
    gas_price = 1.10          # EUR per standard m3 of gas: put your own tariff
    gas_kwh_per_m3 = 10.69    # energy of 1 Smc (used to convert kWh <-> m3)
    energy_interval = 45      # minutes between reads of the boiler's consumption data
    latitude = 45.4           # for outdoor temperature (Open-Meteo); both empty = boiler probe only
    longitude = 11.9
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import time

import aiohttp
from aiohttp import web

from pyhap.accessory import Accessory
from pyhap.const import CATEGORY_THERMOSTAT

from ..core import Entity, Plugin
from ..heating import GAS_KWH_PER_M3, Heating
from ..homekit import call_entity
from ..i18n import _

HK_OFF, HK_HEAT, HK_COOL, HK_AUTO = 0, 1, 2, 3
MODE_TO_HK = {"off": HK_OFF, "heat": HK_HEAT, "auto": HK_AUTO}
HK_TO_MODE = {v: k for k, v in MODE_TO_HK.items()}


def _num(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class AristonPlugin(Plugin):
    name = "ariston"
    title = "Ariston"
    description = "Ariston NET boiler: heating zones and domestic hot water"
    icon = "flame"
    schema = [
        {"key": "username", "label": "Ariston NET email", "type": "text", "required": True, "help": "Account e-mail for ariston.net"},
        {"key": "password", "label": "Ariston NET password", "type": "password", "required": True, "link": {"url": "https://www.ariston-net.remotethermo.com", "label": "Ariston NET"}},
        {"key": "gateway", "label": "Gateway ID", "type": "text", "placeholder": "empty = first boiler on the account", "advanced": True},
        {"key": "poll_interval", "label": "Poll interval", "type": "number", "default": 120, "min": 60, "unit": "s", "advanced": True},
        {"key": "expose_hot_water", "label": "Expose hot water", "type": "bool", "default": True, "help": "Show domestic hot water as a thermostat"},
        {"key": "hot_water_name", "label": "Hot water name", "type": "text", "default": "Hot Water", "advanced": True},
        {"key": "expose_program_levels", "label": "Program temperatures in Apple Home", "type": "bool", "default": True,
         "help": "Adds a Comfort and an Economy thermostat per zone, to set the two temperatures of the time program from the Home app"},
        {"key": "room", "label": "Room", "type": "text"},
        {"key": "gas_price", "label": "Gas price", "type": "number", "default": 1.10, "min": 0, "step": 0.01,
         "unit": "€/Smc", "help": "Your tariff per standard cubic metre of gas, used for the cost estimates in Heating"},
        {"key": "gas_kwh_per_m3", "label": "Gas energy content", "type": "number", "default": 10.69, "min": 5,
         "max": 15, "step": 0.01, "unit": "kWh/Smc", "advanced": True,
         "help": "Converts the boiler's kWh into cubic metres; see your gas bill (PCS)"},
        {"key": "energy_interval", "label": "Consumption read interval", "type": "number", "default": 45,
         "min": 30, "unit": "min", "advanced": True, "help": "How often the gas use is read from the Ariston cloud"},
        {"key": "latitude", "label": "Latitude", "type": "number", "step": 0.01, "advanced": True,
         "help": "Home location for the outdoor temperature and degree-days (Open-Meteo, no key). Empty = use the boiler's outdoor probe"},
        {"key": "longitude", "label": "Longitude", "type": "number", "step": 0.01, "advanced": True},
    ]

    # the cloud needs time to push a change to the boiler and back; ignore
    # polls for a while after a write so the UI doesn't flip back
    WRITE_GRACE = 60

    def __init__(self, hub, config):
        super().__init__(hub, config)
        self.device = None
        self.lock = asyncio.Lock()
        self._last_write = 0.0
        self._failures = 0  # polls failed in a row
        self.poll_interval = max(60, int(config.get("poll_interval", 120)))
        self.layout: dict = hub.store.get("ariston.layout") or {}
        self.heat = Heating(hub.store, _num(config.get("gas_price"), 1.10),
                            _num(config.get("gas_kwh_per_m3"), GAS_KWH_PER_M3) or GAS_KWH_PER_M3)
        self.energy_interval = max(30, int(_num(config.get("energy_interval"), 45)))
        self._program: dict | None = None
        self._program_ts = 0.0

    # -- lifecycle -------------------------------------------------------------

    async def start(self):
        if not self.config.get("username") or not self.config.get("password"):
            raise ValueError("username/password missing in [plugins.ariston]")
        try:
            await self._connect()
        except Exception as err:
            if not self.layout:
                raise
            # use the cached layout so HomeKit keeps the accessories
            self.log.warning("Ariston offline (%s); using cached layout, will retry", err)
            self.error = _("Offline: {err}", err=err)
        self._create_entities()
        self.hub.every(self.poll_interval, self.refresh, "ariston poll")
        self.hub.every(self.energy_interval * 60, self.refresh_energy, "ariston energy", initial_delay=45)
        self.hub.every(900, self._watch_program, "ariston program", initial_delay=90)
        self.hub.every(3 * 3600, self.refresh_weather, "ariston weather", initial_delay=20)

    async def _connect(self):
        from ariston import Ariston, AristonGalevoDevice, AristonVelisBaseDevice

        api = Ariston()
        if not await api.async_connect(self.config["username"], self.config["password"]):
            raise PermissionError(_("Ariston login failed - check username/password"))
        devices = await api.async_discover()
        if not devices:
            raise LookupError(_("No devices on this Ariston NET account"))
        gw = self.config.get("gateway") or devices[0]["gw"]
        device = await api.async_hello(gw, is_metric=True)
        if device is None:
            raise LookupError(f"device {gw} is not supported by the ariston library")
        await device.async_get_features()
        await device.async_update_state()
        self.device = device
        self.error = None

        layout = {"gateway": device.gateway, "zones": [], "dhw": None,
                  "galevo": isinstance(device, AristonGalevoDevice)}
        if layout["galevo"]:
            for z in device.zone_numbers:
                layout["zones"].append({
                    "zone": z,
                    "min": _num(device.get_comfort_temp_min(z), 10),
                    "max": _num(device.get_comfort_temp_max(z), 30),
                    "step": _num(device.get_comfort_temp_step(z), 0.5) or 0.5,
                })
        else:
            self.log.warning("device type %s: heating zones not supported, hot water only",
                             type(device).__name__)
        velis = isinstance(device, AristonVelisBaseDevice)
        if device.has_dhw or velis:
            layout["dhw"] = {
                "min": _num(device.water_heater_minimum_temperature, 35),
                "max": _num(device.water_heater_maximum_temperature, 65),
                "step": _num(device.water_heater_temperature_step, 1) or 1,
                "velis": velis,
            }
        if layout != self.layout:
            self.layout = layout
            self.hub.store.set("ariston.layout", layout)
        self.log.info("connected to gateway %s (%d zones, hot water: %s)", gw,
                      len(layout["zones"]), bool(layout["dhw"]))

    def _create_entities(self):
        room = self.config.get("room", "")
        zones = self.layout.get("zones", [])
        names = self.config.get("zone_names", {})
        for zl in zones:
            z = zl["zone"]
            eid = f"ariston.zone{z}"
            name = names.get(str(z)) or (_("Heating") if len(zones) == 1 else _("Heating Zone {z}", z=z))
            self.hub.add_entity(Entity(
                id=eid, name=name, kind="climate", plugin=self.name, room=room,
                attrs={"min": zl["min"], "max": zl["max"], "step": zl["step"],
                       "modes": ["off", "heat", "auto"], "manufacturer": "Ariston",
                       "model": "Ariston NET zone"},
                actions={
                    "set_temperature": lambda value, z=z: self.set_zone_temp(z, value),
                    "set_mode": lambda mode, z=z: self.set_zone_mode(z, mode),
                    # the two levels of the time program
                    "set_comfort": lambda value, z=z: self.set_zone_level(z, "comfort", value),
                    "set_economy": lambda value, z=z: self.set_zone_level(z, "economy", value),
                },
            ))
            self.hub.homekit.add(eid, lambda d, eid=eid: AristonThermostat(d, self.hub, eid))
            if self.config.get("expose_program_levels", True):
                for level in ("comfort", "economy"):
                    self.hub.homekit.add(f"{eid}.{level}", lambda d, eid=eid, level=level:
                                         AristonLevelThermostat(d, self.hub, eid, level))

        dhw = self.layout.get("dhw")
        if dhw and self.config.get("expose_hot_water", True):
            self.hub.add_entity(Entity(
                id="ariston.dhw", name=self.config.get("hot_water_name") or _("Hot Water"),
                kind="water_heater", plugin=self.name, room=room,
                attrs={"min": dhw["min"], "max": dhw["max"], "step": dhw["step"],
                       "modes": ["off", "heat"] if dhw["velis"] else ["heat"],
                       "manufacturer": "Ariston", "model": "Ariston NET hot water"},
                actions={"set_temperature": self.set_dhw_temp, "set_mode": self.set_dhw_mode},
            ))
            self.hub.homekit.add("ariston.dhw",
                                 lambda d: AristonThermostat(d, self.hub, "ariston.dhw"))
        self.hub.add_entity(Entity(
            id="ariston.energy", name=_("Heating use"), kind="sensor", plugin=self.name, room=room,
            attrs={"hidden": True, "group": _("Heating"), "icon": "flame",
                   "units": {"heating_kwh_today": "kWh", "dhw_kwh_today": "kWh", "heating_hours_today": "h",
                             "burner_hours_today": "h", "outdoor_temp": "°C"}},
        ))
        self._push_state()

    def status(self):
        return {"gateway": self.layout.get("gateway"), "poll_interval": self.poll_interval,
                "online": self.device is not None}

    # -- polling ----------------------------------------------------------------

    FAILS_BEFORE_UNAVAILABLE = 3   # the cloud answers 500 now and then, mostly at night

    async def refresh(self):
        if self.device is None:
            await self._connect()  # raises -> logged by hub.every, retried next time
        if time.monotonic() - self._last_write < self.WRITE_GRACE:
            return
        async with self.lock:
            try:
                await self.device.async_update_state()
            except Exception as err:
                self._failures += 1
                msg = str(err) or type(err).__name__
                self.heat.error, self.heat.error_ts = msg, time.time()
                if self._failures >= self.FAILS_BEFORE_UNAVAILABLE:
                    for eid in self._entity_ids():
                        self.hub.update(eid, available=False)
                # one line when it starts and one when it counts as offline, not one per poll
                level = (logging.WARNING if self._failures in (1, self.FAILS_BEFORE_UNAVAILABLE)
                         else logging.DEBUG)
                self.log.log(level, "poll failed (%d in a row): %s", self._failures, msg)
                return
        if self._failures:
            self.log.info("poll ok again after %d failures", self._failures)
            self._failures = 0
        self.heat.error = None
        self._push_state()
        self._observe()

    # -- heating log and consumption ---------------------------------------------------------

    def _observe(self):
        """Feed the heating log with what the boiler just reported."""
        dev = self.device
        if dev is None or not self.layout.get("zones"):
            return
        try:
            zones = [self.hub.entities.get(f"ariston.zone{z['zone']}") for z in self.layout["zones"]]
            zones = [e for e in zones if e is not None]
            if not zones:
                return
            st = zones[0].state

            def prop(name):
                try:
                    v = getattr(dev, name)
                except Exception:
                    return None
                return None if v is None else bool(v)

            outdoor = None
            try:
                outdoor = _num(dev.outside_temp_value, None)
            except Exception:
                pass
            now = time.time()
            self.heat.observe(
                now, heat_req=any(e.state.get("heating") for e in zones), flame=prop("is_flame_on_value"),
                pump=prop("is_heating_pump_on_value"), temp=st.get("current_temperature"),
                target=st.get("target_temperature"), mode=st.get("mode"), outdoor=outdoor)
            if outdoor is not None:
                self.heat.add_boiler_outdoor(now, outdoor)
            self._push_energy()
        except Exception as err:
            self.log.warning("heating log failed: %s", err)

    def _push_energy(self):
        if "ariston.energy" not in self.hub.entities:
            return
        t = self.heat.today()
        h = t["hours"]
        state = {"heating_hours_today": round(h["heat"], 2),
                 "burner_hours_today": round(h["heat"] + h["dhw"] + h["other"], 2)}
        if t["heat_kwh"] is not None:
            state["heating_kwh_today"] = t["heat_kwh"]
        if t["dhw_kwh"] is not None:
            state["dhw_kwh_today"] = t["dhw_kwh"]
        if t["out_c"] is not None:
            state["outdoor_temp"] = t["out_c"]
        self.hub.update("ariston.energy", available=True, **state)

    async def refresh_energy(self):
        """Gas use per day / month from the cloud (rate-limited: one read per energy_interval)."""
        dev = self.device
        if dev is None or not hasattr(dev, "async_update_energy"):
            return
        if time.time() - (self.heat.energy_ts or 0) < self.energy_interval * 60 * 0.9:
            return  # restarted recently: the stored figures are fresh enough
        async with self.lock:
            try:
                await dev.async_update_energy()
            except Exception as err:
                self.heat.error, self.heat.error_ts = str(err), time.time()
                raise
        seqs = list(getattr(dev, "consumptions_sequences", None) or [])
        if not seqs:
            self.heat.error, self.heat.error_ts = _("The boiler returned no consumption data yet"), time.time()
            return
        try:
            unit = dev.gas_energy_unit
            self.heat.gas_type = dev.gas_type
        except Exception:
            unit = None
        self.hub.store.set("ariston.heat.raw", [{"k": q.get("k"), "p": q.get("p"), "v": q.get("v")} for q in seqs])
        # The sequences are kWh whatever display unit the account has: on the user's boiler (unit "SMC")
        # one hour held 17.2 and a morning 37.6 — as m³ that would be ~180 kW from a home boiler.
        self.heat.ingest_energy(seqs, "KWH")
        self.heat.error = None
        self._push_energy()

    async def refresh_weather(self):
        """Hourly outdoor temperature from Open-Meteo (free, no key)."""
        lat, lon = _num(self.config.get("latitude"), None), _num(self.config.get("longitude"), None)
        if lat is None or lon is None:
            return
        first = not self.hub.store.get("ariston.heat.weather_ok")
        url = ("https://api.open-meteo.com/v1/forecast?latitude=%.4f&longitude=%.4f&hourly=temperature_2m"
               "&past_days=%d&forecast_days=1&timezone=UTC&timeformat=unixtime" % (lat, lon, 60 if first else 3))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.get(url) as r:
                r.raise_for_status()
                data = await r.json()
        hourly = data.get("hourly") or {}
        pts = list(zip(hourly.get("time") or [], hourly.get("temperature_2m") or []))
        self.heat.add_outdoor([(t, v) for t, v in pts if t <= time.time() + 3600], "om")
        self.hub.store.set("ariston.heat.weather_ok", True)

    # -- routes ---------------------------------------------------------------------------------

    def routes(self):
        return [web.get("/today", self.r_today), web.get("/summary", self.r_summary),
                web.get("/usage", self.r_usage), web.get("/sessions", self.r_sessions),
                web.get("/tariffs", self.r_tariffs), web.put("/tariffs", self.r_tariffs_put),
                web.get("/program", self.r_program), web.put("/program", self.r_program_put),
                web.post("/program/undo", self.r_program_undo)]

    # The weekly program lives in the Ariston cloud and the boiler: the Ariston app, the thermostat and
    # Casa all edit that one copy (the last change wins), so Casa never keeps its own version of it.
    PROGRAM_TTL = 300         # read again when the page is opened, at most every 5 min (?refresh=1: now)
    PROGRAM_STEP = 15         # minutes
    PROGRAM_MAX_PERIODS = 4   # comfort periods a day

    async def r_program(self, request):
        """The zones' weekly time program: per group of days, slices from minute ``from`` at
        level 0 (economy) or 1 (comfort). Days are numbered 0 = Sunday ... 6 = Saturday
        (checked on the user's boiler against its recorded heat requests)."""
        dev = self.device
        if dev is None:
            raise web.HTTPServiceUnavailable(text=_("Ariston is offline"))
        fresh = request.query.get("refresh") == "1" and time.time() - self._program_ts > 15
        if self._program is None or fresh or time.time() - self._program_ts > self.PROGRAM_TTL:
            async with self.lock:
                await self._read_program()
        return web.json_response(self._program_view())

    async def _watch_program(self):
        """Notice changes made in the Ariston app."""
        if self.device and self._failures == 0 and time.time() - self._program_ts > self.PROGRAM_TTL:
            async with self.lock:
                await self._read_program()

    async def _read_program(self) -> None:
        zones = []
        for zl in self.layout.get("zones", []):
            z = zl["zone"]
            zones.append(self._zone_program(z, await self._get_raw(z)))
        seen = self.hub.store.get("ariston.program_seen") or {}
        for zp in zones:
            if not zp["plans"]:   # an empty answer of the cloud, not a change
                continue
            old = seen.get(str(zp["zone"])) or {}
            if old.get("rev") != zp["rev"]:       # changed since we last looked, and not by Casa
                seen[str(zp["zone"])] = {"rev": zp["rev"], "ts": time.time() if old else None, "by": "ariston"}
                self.hub.store.set("ariston.program_seen", seen)
                if old:
                    self.log.info("zone %s: the weekly program was changed outside Casa", zp["zone"])
        self._program, self._program_ts = {"zones": zones}, time.time()

    async def _get_raw(self, z: int) -> dict:
        dev = self.device
        raw = await dev.api.async_get_thermostat_time_progs(dev.gateway, z, dev.umsys) or {}
        return raw.get(f"ChZn{z}") or {}

    @classmethod
    def _zone_program(cls, z: int, prog: dict) -> dict:
        plans = [{"days": sorted(p.get("days") or []),
                  "slices": sorted(({"from": int(sl.get("from", 0)), "level": int(sl.get("temp", 0))}
                                    for sl in p.get("slices") or []), key=lambda sl: sl["from"])}
                 for p in prog.get("plans") or []]
        # only two-level programs can be edited: others (more levels, cooling) are shown as they are
        editable = bool(plans) and not prog.get("ext") and sorted(prog.get("allowedTemp") or [0, 1]) == [0, 1]
        return {"zone": z, "plans": plans, "rev": cls._rev(plans), "editable": editable,
                "pilot": (prog.get("pilot") or {}).get("progType") == "PilotGenerated"}

    @staticmethod
    def _by_day(plans: list) -> dict:
        """{day: [[minute, level], ...]} without steps that change nothing."""
        out = {}
        for p in plans:
            steps = []
            for sl in p["slices"]:
                if not steps or steps[-1][1] != sl["level"]:
                    steps.append([sl["from"], sl["level"]])
            for d in p["days"]:
                out[d] = steps
        return out

    @classmethod
    def _rev(cls, plans: list) -> str:
        return hashlib.sha1(json.dumps(sorted(cls._by_day(plans).items())).encode()).hexdigest()[:12]

    @classmethod
    def _comfort(cls, slices: list) -> list:
        """[[from, to], ...] comfort periods of a raw day."""
        out = []
        steps = sorted((int(s.get("from", 0)), int(s.get("temp", 0))) for s in slices)
        for i, (start, level) in enumerate(steps):
            if level != 1:
                continue
            end = steps[i + 1][0] if i + 1 < len(steps) else 1440
            if out and out[-1][1] == start:
                out[-1][1] = end
            else:
                out.append([start, end])
        return out

    def _check_plans(self, days, current: list = ()) -> list[dict]:
        """{"0": [[from, to], ...] comfort periods, ... "6"} -> the boiler's plans, equal days together.
        A day left as it is goes back untouched, whatever hours the Ariston app gave it."""
        was = {d: p.get("slices") or [] for p in current for d in p.get("days") or []}
        if not isinstance(days, dict) or sorted(days) != [str(d) for d in range(7)]:
            raise ValueError(_("The program needs all seven days"))
        groups: dict[str, dict] = {}
        for d in (1, 2, 3, 4, 5, 6, 0):
            spans, end = days[str(d)], -1
            if was.get(d) and spans == self._comfort(was[d]):
                groups.setdefault(json.dumps(was[d]), {"days": [], "slices": was[d]})["days"].append(d)
                continue
            if not isinstance(spans, list) or len(spans) > self.PROGRAM_MAX_PERIODS:
                raise ValueError(_("At most {n} comfort periods a day", n=self.PROGRAM_MAX_PERIODS))
            slices = []
            for sp in spans:
                if not (isinstance(sp, list) and len(sp) == 2 and all(type(x) is int and x % self.PROGRAM_STEP == 0 for x in sp)
                        and end < sp[0] < sp[1] <= 1440):
                    raise ValueError(_("The comfort periods of a day must be in order and not touch each other"))
                if sp[0] > 0 and not slices:
                    slices.append({"from": 0, "temp": 0})
                slices.append({"from": sp[0], "temp": 1})
                if sp[1] < 1440:
                    slices.append({"from": sp[1], "temp": 0})
                end = sp[1]
            slices = slices or [{"from": 0, "temp": 0}]
            groups.setdefault(json.dumps(slices), {"days": [], "slices": slices})["days"].append(d)
        return list(groups.values())

    async def r_program_put(self, request):
        """{zone, rev, days}: ``rev`` is the program the editor started from; 409 if it changed since."""
        b = await request.json()
        z = b.get("zone")
        if z not in [zl["zone"] for zl in self.layout.get("zones", [])]:
            raise ValueError(_("Unknown zone"))
        return await self._change_program(
            z, b.get("rev"), lambda cur: {**cur, "plans": self._check_plans(b.get("days"), cur["plans"])}, backup=True)

    async def r_program_undo(self, request):
        """Put back the program that was there before Casa's last change. Never over a later change
        made in the Ariston app."""
        z = (await request.json()).get("zone")
        old = (self.hub.store.get("ariston.program_backup") or {}).get(str(z))
        seen = (self.hub.store.get("ariston.program_seen") or {}).get(str(z)) or {}
        if not old or seen.get("by") != "casa":
            raise ValueError(_("Nothing to undo"))
        return await self._change_program(z, old.get("after") or seen.get("rev"),
                                          lambda cur: {**cur, "plans": old["plans"]}, backup=False)

    async def _change_program(self, z: int, rev, make, backup: bool):
        dev = self.device
        if dev is None:
            raise web.HTTPServiceUnavailable(text=_("Ariston is offline"))
        async with self.lock:
            cur = await self._get_raw(z)
            now = self._zone_program(z, cur)
            if not now["editable"]:
                raise ValueError(_("This program can only be changed in the Ariston app"))
            if now["rev"] != rev:
                await self._read_program()
                raise web.HTTPConflict(text=_("The program was changed in the Ariston app in the meantime: check it and try again"))
            body = make(copy.deepcopy(cur))
            want = self._zone_program(z, body)["rev"]
            backups = self.hub.store.get("ariston.program_backup") or {}
            previous = backups.get(str(z))
            if want != rev:
                # kept before writing: whatever happens next, the old program can be put back
                if backup:
                    backups[str(z)] = {"ts": time.time(), "plans": cur["plans"], "after": want}
                    self.hub.store.set("ariston.program_backup", backups)
                base = getattr(dev.api, "_AristonAPI__api_url")
                try:
                    await dev.api._async_post(f"{base}remote/timeProgs/{dev.gateway}/ChZn{z}?umsys={dev.umsys}", body)
                except Exception as err:   # it may have arrived all the same: the read below tells
                    self.log.warning("zone %s: writing the weekly program failed: %s", z, err)
                got = None
                for wait in (1, 4, 8):                # believe the cloud, not the answer to the write
                    await asyncio.sleep(wait * self.READBACK)
                    try:
                        read = self._zone_program(z, await self._get_raw(z))
                    except Exception as err:
                        self.log.warning("zone %s: reading the weekly program back failed: %s", z, err)
                        continue
                    if not read["plans"]:
                        continue
                    got = read
                    if got["rev"] == want:
                        break
                if got is None or got["rev"] != want:
                    self._program_ts = 0
                    if got is None:
                        raise web.HTTPBadGateway(text=_("Ariston didn't confirm the change: check the program before trying again"))
                    if got["rev"] == rev:   # nothing changed: Undo keeps what it had before
                        if backup:
                            if previous:
                                backups[str(z)] = previous
                            else:
                                backups.pop(str(z), None)
                            self.hub.store.set("ariston.program_backup", backups)
                        raise web.HTTPBadGateway(text=_("Ariston didn't keep the change: the program is as it was"))
                    if backup:              # something else was saved: Undo can still put the old one back
                        backups[str(z)]["after"] = got["rev"]
                        self.hub.store.set("ariston.program_backup", backups)
                        self._seen_casa(z, got["rev"])
                    raise web.HTTPBadGateway(text=_("Ariston saved a different program: check it in the Ariston app"))
                self._seen_casa(z, want)
                if not backup:
                    backups.pop(str(z), None)
                    self.hub.store.set("ariston.program_backup", backups)
                self._last_write = time.monotonic()
                self.log.info("zone %s: weekly program changed", z)
                now = got
            try:
                await self._read_program()
            except Exception as err:       # saved all the same: show what was just read
                self.log.warning("reading the weekly program failed: %s", err)
                others = [p for p in (self._program or {}).get("zones", []) if p["zone"] != z]
                self._program = {"zones": sorted([*others, now], key=lambda p: p["zone"])}
                self._program_ts = 0
        return web.json_response(self._program_view())

    def _seen_casa(self, z: int, rev: str) -> None:
        seen = self.hub.store.get("ariston.program_seen") or {}
        seen[str(z)] = {"rev": rev, "ts": time.time(), "by": "casa"}
        self.hub.store.set("ariston.program_seen", seen)

    READBACK = 1.0   # tests: 0

    def _program_view(self) -> dict:
        seen = self.hub.store.get("ariston.program_seen") or {}
        backups = self.hub.store.get("ariston.program_backup") or {}
        out = {"zones": []}
        for zp in self._program["zones"]:
            e = self.hub.entities.get(f"ariston.zone{zp['zone']}")
            st = e.state if e else {}
            out["zones"].append({**zp, "changed": seen.get(str(zp["zone"])), "undo": str(zp["zone"]) in backups and (seen.get(str(zp["zone"])) or {}).get("by") == "casa",
                                 "entity": e.id if e else None, "name": e.name if e else "",
                                 "mode": st.get("mode"), "level_now": st.get("program_level"),
                                 "levels": [st.get("economy_temperature"), st.get("comfort_temperature")],
                                 "min": e.attrs.get("min") if e else None, "max": e.attrs.get("max") if e else None,
                                 "step": e.attrs.get("step") if e else None})
        out["updated"] = self._program_ts
        return out

    async def r_tariffs(self, request):
        return web.json_response({"tariffs": self.heat.tariffs, "default": self.heat.tariff_on("1900-01-01")})

    async def r_tariffs_put(self, request):
        b = await request.json()
        return web.json_response({"tariffs": self.heat.set_tariffs((b or {}).get("tariffs"))})

    @staticmethod
    def _days(request, default):
        try:
            return max(1, min(int(request.query.get("days", default)), 800))
        except ValueError:
            return default

    async def r_today(self, request):
        return web.json_response(self.heat.today())

    async def r_summary(self, request):
        return web.json_response(self.heat.summary())

    async def r_usage(self, request):
        return web.json_response(self.heat.usage(self._days(request, 30)))

    async def r_sessions(self, request):
        return web.json_response(self.heat.sessions(self._days(request, 3)))

    def _entity_ids(self):
        return [f"ariston.zone{z['zone']}" for z in self.layout.get("zones", [])] + ["ariston.dhw"]

    def _push_state(self):
        dev = self.device
        if dev is None:
            for eid in self._entity_ids():
                self.hub.update(eid, available=False)
            return
        from ariston.const import ZoneMode

        for zl in self.layout.get("zones", []):
            z = zl["zone"]
            if not dev.is_plant_in_heat_mode or dev.get_zone_mode(z) == ZoneMode.OFF:
                mode = "off"
            elif dev.is_zone_in_time_program_mode(z):
                mode = "auto"
            else:
                mode = "heat"
            comfort = _num(dev.get_comfort_temp_value(z), None)
            economy = _num(dev.get_zone_economy_temp_value(z), None)
            # ZoneDesiredTemp is the setpoint the zone works to now: the program's comfort or
            # economy level, or a change made on the thermostat itself. ZoneComfortTemp is
            # only the comfort level, so showing it hid both of those.
            desired = _num(dev.get_target_temp_value(z), None)
            target = desired if desired is not None and mode != "off" else comfort
            level = None
            if mode == "auto" and desired is not None:
                level = ("comfort" if desired == comfort else "economy" if desired == economy
                         else "override")
            self.hub.update(
                f"ariston.zone{z}", available=True,
                current_temperature=_num(dev.get_measured_temp_value(z), None),
                target_temperature=target, comfort_temperature=comfort, economy_temperature=economy,
                program_level=level,
                mode=mode,
                heating=mode != "off" and bool(dev.get_zone_heat_request_value(z)),
            )

        dhw = self.layout.get("dhw")
        if dhw:
            on = bool(dev.water_heater_power_value) if dhw["velis"] else True
            heating = getattr(dev, "is_heating", None)
            if heating is None or self.layout.get("galevo"):
                heating = False  # flame flag can't tell DHW from heating; stay quiet
            self.hub.update(
                "ariston.dhw", available=True,
                current_temperature=_num(dev.water_heater_current_temperature, None),
                target_temperature=_num(dev.water_heater_target_temperature, None),
                mode="heat" if on else "off",
                heating=on and bool(heating),
            )

    # -- writes -----------------------------------------------------------------

    async def _write(self, coro_fn, *args):
        if self.device is None:
            raise ConnectionError(_("Ariston is offline"))
        async with self.lock:
            await coro_fn(*args)
            self._last_write = time.monotonic()
            self.log.info("%s%s ok", coro_fn.__name__, args)

    async def set_zone_temp(self, zone: int, value):
        """The setpoint now. Manual mode: the comfort temperature. Time program: the level
        (comfort or economy) the program is in right now, as on the boiler's own display."""
        e = self.hub.entities.get(f"ariston.zone{zone}")
        st = e.state if e else {}
        level = "economy" if st.get("mode") == "auto" and st.get("program_level") == "economy" else "comfort"
        await self.set_zone_level(zone, level, value)

    async def set_zone_level(self, zone: int, level: str, value):
        from ariston.const import ThermostatProperties

        if self.device is None:
            raise ConnectionError(_("Ariston is offline"))

        value = float(value)
        zl = next((z for z in self.layout.get("zones", []) if z["zone"] == zone), None)
        if zl and not zl["min"] <= value <= zl["max"]:
            raise ValueError(_("Temperature must be between {min} and {max} °C", min=zl["min"], max=zl["max"]))
        if level == "comfort":
            await self._write(self.device.async_set_comfort_temp, value, zone)
        elif level == "economy":
            await self._write(self.device.async_set_item_by_id,
                              ThermostatProperties.ZONE_ECONOMY_TEMP, value, zone)
        else:
            raise ValueError(f"unknown level {level}")
        self._program_ts = 0  # the program's levels changed
        st = self.hub.entities[f"ariston.zone{zone}"].state
        upd = {f"{level}_temperature": value}
        if (st.get("mode") == "heat" and level == "comfort") or st.get("program_level") == level:
            upd["target_temperature"] = value
            self.heat.note_change("target", value)
        self.hub.update(f"ariston.zone{zone}", **upd)

    async def set_zone_mode(self, zone: int, mode: str):
        from ariston.const import PlantMode, ZoneMode

        dev = self.device
        if dev is None:
            raise ConnectionError(_("Ariston is offline"))
        if mode not in MODE_TO_HK:
            raise ValueError(f"unknown mode {mode}")   # else it would switch to manual
        plant_opts = dev.plant_mode_options or []
        zone_opts = dev.get_zone_mode_options(zone) or []

        if mode == "off":
            if ZoneMode.OFF.value in zone_opts and len(dev.zone_numbers) > 1:
                # several zones: switch only this one off
                await self._write(dev.async_set_zone_mode, ZoneMode.OFF, zone)
            elif PlantMode.SUMMER.value in plant_opts:
                # heating off, hot water stays on
                await self._write(dev.async_set_plant_mode, PlantMode.SUMMER)
            elif PlantMode.OFF.value in plant_opts:
                await self._write(dev.async_set_plant_mode, PlantMode.OFF)
            elif ZoneMode.OFF.value in zone_opts:
                await self._write(dev.async_set_zone_mode, ZoneMode.OFF, zone)
        else:
            if not dev.is_plant_in_heat_mode:
                for pm in (PlantMode.WINTER, PlantMode.HEATING_ONLY):
                    if pm.value in plant_opts:
                        await self._write(dev.async_set_plant_mode, pm)
                        break
            want = ZoneMode.TIME_PROGRAM if mode == "auto" else ZoneMode.MANUAL
            if want.value in zone_opts and dev.get_zone_mode(zone) != want:
                await self._write(dev.async_set_zone_mode, want, zone)
        self.heat.note_change("mode", mode)
        self.hub.update(f"ariston.zone{zone}", mode=mode)

    async def set_dhw_temp(self, value):
        if self.device is None:
            raise ConnectionError(_("Ariston is offline"))
        value = float(value)
        dhw = self.layout.get("dhw") or {}
        lo, hi = dhw.get("min", 35), dhw.get("max", 65)
        if not lo <= value <= hi:
            raise ValueError(_("Temperature must be between {min} and {max} °C", min=lo, max=hi))
        await self._write(self.device.async_set_water_heater_temperature, value)
        self.hub.update("ariston.dhw", target_temperature=value)

    async def set_dhw_mode(self, mode: str):
        if not (self.layout.get("dhw") or {}).get("velis"):
            return  # combi boilers: hot water can't be switched off on its own
        if self.device is None:
            raise ConnectionError(_("Ariston is offline"))
        await self._write(self.device.async_set_power, mode != "off")
        self.hub.update("ariston.dhw", mode=mode)


class AristonThermostat(Accessory):
    """HomeKit thermostat mirroring an Ariston climate / water_heater entity."""

    category = CATEGORY_THERMOSTAT

    def __init__(self, driver, hub, entity_id: str):
        self.hub, self.entity_id = hub, entity_id
        e = hub.entities[entity_id]
        super().__init__(driver, e.name)
        suffix = entity_id.split(".")[1].replace("zone", "z")  # same serials as the old bridge
        self.set_info_service(manufacturer="Ariston", model=e.attrs["model"],
                              serial_number=f"{hub.plugins['ariston'].layout.get('gateway')}-{suffix}")
        hot_water = e.kind == "water_heater"
        valid = {m.title(): MODE_TO_HK[m] for m in e.attrs["modes"]}
        svc = self.add_preload_service("Thermostat", chars=["Name"])
        svc.configure_char("Name", value=e.name)
        self.c_cur_state = svc.configure_char(
            "CurrentHeatingCoolingState", valid_values={"Off": 0, "Heat": 1})
        if "off" not in e.attrs["modes"]:
            # default is Off, which isn't valid for heat-only; set it first
            svc.get_characteristic("TargetHeatingCoolingState").value = HK_HEAT
        self.c_tgt_state = svc.configure_char(
            "TargetHeatingCoolingState", valid_values=valid, setter_callback=self._set_mode)
        self.c_cur_temp = svc.configure_char(
            "CurrentTemperature",
            properties={"minValue": 0 if hot_water else -20, "maxValue": 100 if hot_water else 60})
        self.c_tgt_temp = svc.configure_char(
            "TargetTemperature",
            properties={"minValue": e.attrs["min"], "maxValue": e.attrs["max"],
                        "minStep": e.attrs["step"]},
            setter_callback=self._set_temp)
        svc.configure_char("TemperatureDisplayUnits", value=0)
        hub.listeners.append(self._on_entity)  # bound method: removed when the accessory is detached
        self.sync(e)

    def _on_entity(self, ent):
        if ent.id == self.entity_id:
            self.sync(ent)

    def sync(self, e):
        st = e.state
        if st.get("current_temperature") is not None:
            self.c_cur_temp.set_value(st["current_temperature"])
        if st.get("target_temperature") is not None:
            p = self.c_tgt_temp.properties
            self.c_tgt_temp.set_value(min(max(st["target_temperature"], p["minValue"]),
                                          p["maxValue"]))
        if st.get("mode") in e.attrs["modes"]:
            self.c_tgt_state.set_value(MODE_TO_HK[st["mode"]])
        self.c_cur_state.set_value(HK_HEAT if st.get("heating") else HK_OFF)

    def _set_temp(self, value):
        call_entity(self.driver, self.hub, self.entity_id, "set_temperature", value=float(value))

    def _set_mode(self, value):
        call_entity(self.driver, self.hub, self.entity_id, "set_mode", mode=HK_TO_MODE[value])



class AristonLevelThermostat(Accessory):
    """One level (comfort / economy) of a zone's time program as a heat-only HomeKit
    thermostat: its target is that level's temperature, its current temperature the
    room's. Lets the Home app (and its automations) change the program's temperatures."""

    category = CATEGORY_THERMOSTAT
    LABELS = {"comfort": "Comfort", "economy": "Economy"}

    def __init__(self, driver, hub, entity_id: str, level: str):
        self.hub, self.entity_id, self.level = hub, entity_id, level
        e = hub.entities[entity_id]
        name = f"{e.name} {_(self.LABELS[level])}"
        super().__init__(driver, name)
        suffix = entity_id.split(".")[1].replace("zone", "z")
        self.set_info_service(manufacturer="Ariston", model="Ariston NET program level",
                              serial_number=f"{hub.plugins['ariston'].layout.get('gateway')}-{suffix}-{level}")
        svc = self.add_preload_service("Thermostat", chars=["Name"])
        svc.configure_char("Name", value=name)
        self.c_cur_state = svc.configure_char("CurrentHeatingCoolingState", valid_values={"Off": 0, "Heat": 1})
        svc.get_characteristic("TargetHeatingCoolingState").value = HK_HEAT
        svc.configure_char("TargetHeatingCoolingState", valid_values={"Heat": HK_HEAT})
        self.c_cur_temp = svc.configure_char("CurrentTemperature", properties={"minValue": -20, "maxValue": 60})
        self.c_tgt_temp = svc.configure_char(
            "TargetTemperature", properties={"minValue": e.attrs["min"], "maxValue": e.attrs["max"],
                                             "minStep": e.attrs["step"]},
            setter_callback=self._set_temp)
        svc.configure_char("TemperatureDisplayUnits", value=0)
        hub.listeners.append(self._on_entity)  # bound method: removed when the accessory is detached
        self.sync(e)

    def _on_entity(self, ent):
        if ent.id == self.entity_id:
            self.sync(ent)

    def sync(self, e):
        st = e.state
        if st.get("current_temperature") is not None:
            self.c_cur_temp.set_value(st["current_temperature"])
        v = st.get(f"{self.level}_temperature")
        if v is not None:
            p = self.c_tgt_temp.properties
            self.c_tgt_temp.set_value(min(max(v, p["minValue"]), p["maxValue"]))
        # "heating" while this level is the one the program is in and the zone asks for heat
        active = st.get("mode") == "auto" and st.get("program_level") == self.level
        self.c_cur_state.set_value(HK_HEAT if active and st.get("heating") else HK_OFF)

    def _set_temp(self, value):
        call_entity(self.driver, self.hub, self.entity_id, f"set_{self.level}", value=float(value))


PLUGIN = AristonPlugin
