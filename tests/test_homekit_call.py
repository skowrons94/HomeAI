"""HomeKit setters must reach the entity action with its keyword arguments.

pyhap's ``AccessoryDriver.async_add_job(target, *args)`` takes no keyword arguments: the
old ``async_add_job(hub.call, eid, "set_temperature", value=...)`` raised TypeError, so
from 2026-11 every HomeKit change of the Ariston setpoint/mode (and light dimming) failed."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pyhap.accessory_driver import AccessoryDriver  # noqa: E402

from hub.homekit import call_entity  # noqa: E402


def test_call_entity_passes_kwargs():
    calls = []

    async def call(eid, action, **params):
        calls.append((eid, action, params))

    async def main():
        driver = SimpleNamespace(loop=asyncio.get_running_loop())
        driver.async_add_job = AccessoryDriver.async_add_job.__get__(driver)  # the real method
        call_entity(driver, SimpleNamespace(call=call), "ariston.zone1", "set_temperature", value=19.5)

        async def boom(eid, action, **params):
            raise RuntimeError("cloud down")
        call_entity(driver, SimpleNamespace(call=boom), "ariston.zone1", "set_mode", mode="auto")  # logged
        await asyncio.sleep(0.01)

    asyncio.run(main())
    assert calls == [("ariston.zone1", "set_temperature", {"value": 19.5})], calls


if __name__ == "__main__":
    test_call_entity_passes_kwargs()
    print("1 test passed")
