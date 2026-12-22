"""The boiler's weekly program: shared with the Ariston app, edited safely. Fake cloud, temp dir."""

import asyncio
import copy
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiohttp import web  # noqa: E402
from hub.core import Hub  # noqa: E402
from hub.plugins.ariston import AristonPlugin  # noqa: E402

DAY = [{"from": 0, "temp": 0}, {"from": 360, "temp": 1}, {"from": 540, "temp": 0}]
PROG = {"plans": [{"days": [d], "slices": DAY} for d in (1, 2, 3, 4, 5, 6, 0)], "allowedTemp": [0, 1],
        "defaultTemp": 0, "maxSwitches": 0, "ext": False, "pilot": {"progType": "PilotGenerated"}}


class Cloud:
    _AristonAPI__api_url = "https://x/api/v2/"

    def __init__(self):
        self.prog, self.posts, self.keep = copy.deepcopy(PROG), [], True

    async def async_get_thermostat_time_progs(self, gw, z, umsys):
        return {f"ChZn{z}": copy.deepcopy(self.prog)}

    async def _async_post(self, url, body):
        self.posts.append((url, copy.deepcopy(body)))
        if self.keep:
            self.prog = copy.deepcopy(body)


class Req:
    def __init__(self, body=None, **q):
        self.body, self.query = body, q

    async def json(self):
        return self.body


def setup(tmp):
    hub = Hub({"homekit": {"enabled": False}}, Path(tmp))
    p = AristonPlugin(hub, {})
    p.layout = {"gateway": "gw", "zones": [{"zone": 1, "min": 10, "max": 30, "step": 0.5}], "dhw": None, "galevo": True}
    p.READBACK = 0
    cloud = Cloud()
    p.device = type("Dev", (), {"api": cloud, "gateway": "gw", "umsys": "si"})()
    return p, cloud


async def fails(coro, kind):
    try:
        await coro
    except kind as err:
        return err
    raise AssertionError(f"no {kind.__name__}")


def days(**kw):
    return {str(d): kw.get(f"d{d}", [[360, 540]]) for d in range(7)}


async def program():
    with tempfile.TemporaryDirectory() as tmp:
        p, cloud = setup(tmp)
        get = lambda **q: p.r_program(Req(**q))  # noqa: E731
        z = json.loads((await get()).text)["zones"][0]
        assert z["editable"] and z["pilot"] and not z["undo"] and z["changed"]["ts"] is None

        # one day changed: everything else is sent back as it was
        put = lambda d, rev: p.r_program_put(Req({"zone": 1, "rev": rev, "days": d}))  # noqa: E731
        z2 = json.loads((await put(days(d2=[[0, 60], [960, 1440]]), z["rev"])).text)["zones"][0]
        url, body = cloud.posts[0]
        assert url == "https://x/api/v2/remote/timeProgs/gw/ChZn1?umsys=si"
        assert {k: body[k] for k in body if k != "plans"} == {k: PROG[k] for k in PROG if k != "plans"}
        by = {d: pl["slices"] for pl in body["plans"] for d in pl["days"]}
        assert sorted(by) == list(range(7)) and by[1] == by[0] == DAY
        assert by[2] == [{"from": 0, "temp": 1}, {"from": 60, "temp": 0}, {"from": 960, "temp": 1}]
        assert z2["undo"] and z2["changed"]["by"] == "casa" and z2["rev"] != z["rev"]

        # the same program again: nothing is written
        await put(days(d2=[[0, 60], [960, 1440]]), z2["rev"])
        assert len(cloud.posts) == 1

        # undo puts the old one back, once
        z3 = json.loads((await p.r_program_undo(Req({"zone": 1}))).text)["zones"][0]
        assert z3["rev"] == z["rev"] and not z3["undo"] and cloud.prog["plans"] == PROG["plans"]
        await fails(p.r_program_undo(Req({"zone": 1})), ValueError)

        # changed in the Ariston app meanwhile: not overwritten, and noticed
        cloud.prog["plans"][0]["slices"] = [{"from": 0, "temp": 1}]
        n = len(cloud.posts)
        await fails(put(days(), z3["rev"]), web.HTTPConflict)
        assert len(cloud.posts) == n
        z4 = json.loads((await get()).text)["zones"][0]
        assert z4["changed"]["by"] == "ariston" and z4["changed"]["ts"] and z4["rev"] != z3["rev"]

        # the cloud says ok but keeps the old program: reported, not believed
        cloud.keep = False
        await fails(put(days(), z4["rev"]), web.HTTPBadGateway)

        # bad input never reaches the boiler
        n = len(cloud.posts)
        for bad in ({}, {**days(), "7": []}, days(d1=[[540, 360]]), days(d1=[[0, 60], [60, 120]]), days(d1=[[7, 60]]),
                    days(d1=[[0, 1455]]), days(d1=[[i * 120, i * 120 + 60] for i in range(5)]), days(d1=[["0", 60]])):
            await fails(put(bad, z4["rev"]), ValueError)
        await fails(p.r_program_put(Req({"zone": 9, "rev": "", "days": days()})), ValueError)
        cloud.prog["ext"] = True
        await fails(put(days(), z4["rev"]), ValueError)
        assert len(cloud.posts) == n


asyncio.run(program())
print("ok weekly program")
