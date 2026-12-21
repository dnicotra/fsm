"""Tests for the heater: run them with `pytest examples/hello`."""

from __future__ import annotations

import asyncio

import pytest
from heater import Heater
from statemachine.exceptions import TransitionNotAllowed

from labfsm import SettingRejected
from labfsm.testing import TreeFactory


def test_plain_state_machine() -> None:
    """Without a runtime, a machine is an ordinary python-statemachine object."""
    heater = Heater()
    heater.switch_on()
    assert heater.heating.is_active
    with pytest.raises(TransitionNotAllowed):
        heater.reset()


@pytest.mark.machines(Heater, hb_interval=0.1)
async def test_overheat_trips(tree) -> None:  # type: ignore[no-untyped-def]
    heater = await tree.get("LAB::Heater")
    await heater.send("switch_on")
    await heater.params.sim_runaway.set(True)  # drive the simulator through a Setting...
    await heater.wait_for("overheated", timeout=10)
    assert tree.machine("LAB::Heater").hw.power is False  # ...and inspect the object


@pytest.mark.machines(Heater, hb_interval=0.1)
async def test_target_is_validated(tree) -> None:  # type: ignore[no-untyped-def]
    heater = await tree.get("LAB::Heater")
    with pytest.raises(SettingRejected, match="outside range"):
        await heater.params.target.set(90)
    assert await heater.params.target.set(60) == 60.0


async def test_reader_failure_and_crash(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Heater, hb_interval=0.1)
    heater = await tree.get("LAB::Heater")
    machine = tree.machine("LAB::Heater")

    good = await heater.wait_param("temperature", lambda v: v > 0)  # a first reading
    machine.hw.temperature = lambda: 1 / 0  # then the driver starts failing
    for _ in range(100):
        if heater.params.temperature.quality == "error":
            break
        await asyncio.sleep(0.05)
    assert "ZeroDivisionError" in (heater.params.temperature.error or "")
    assert heater.params.temperature.value == good  # the last good value is kept

    await tree.kill("LAB")  # the process dies...
    await heater.wait_for("DEAD", timeout=2)
    await tree.revive("LAB")  # ...and restarts with a fresh machine
    await heater.wait_for("off", timeout=2)
