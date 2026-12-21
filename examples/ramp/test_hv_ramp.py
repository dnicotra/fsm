"""Tests for the HV ramp: run them with `pytest examples/ramp`.

They show how to test interruptions: start the long command as a task, act while it runs,
then check both the interrupting command and the interrupted one.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from hv_ramp import HVSupply

from labfsm import CommandInterrupted
from labfsm.testing import TreeFactory


# --8<-- [start:ramp_down]
@pytest.mark.machines(HVSupply, hb_interval=0.1)
async def test_ramp_down_does_not_wait_for_the_ramp(tree) -> None:  # type: ignore[no-untyped-def]
    hv = await tree.get("HV::supply")
    ramp = asyncio.create_task(hv.send("ramp_up"))
    await hv.wait_param("voltage", lambda v: v is not None and v >= 200, timeout=5)
    t0 = time.monotonic()
    assert await hv.send("ramp_down") == "off"
    assert time.monotonic() - t0 < 0.5  # the ramp takes 2 s
    with pytest.raises(CommandInterrupted):
        await ramp


# --8<-- [end:ramp_down]
@pytest.mark.machines(HVSupply, hb_interval=0.1)
async def test_a_spark_stops_the_ramp(tree) -> None:  # type: ignore[no-untyped-def]
    hv = await tree.get("HV::supply")
    await hv.params.sim_spark_at.set(400)
    assert await hv.send("ramp_up") == "ramping"  # the trip takes over: not a failure
    await hv.wait_for("tripped", timeout=2)
    hw = tree.machine("HV::supply").hw
    assert hw.peak < 500 and hw.voltage == 0


async def test_abort_keeps_the_state(tree_factory: TreeFactory) -> None:
    """abort stops the ramp but not the state: `ramp_down` is the way out."""
    tree = await tree_factory(HVSupply, hb_interval=0.1)
    hv = await tree.get("HV::supply")
    ramp = asyncio.create_task(hv.send("ramp_up"))
    await hv.wait_for("ramping", timeout=2)
    assert await hv.abort() is True
    with pytest.raises(CommandInterrupted, match="abort"):
        await ramp
    assert hv.state == "ramping"
    assert await hv.send("ramp_down") == "off"
