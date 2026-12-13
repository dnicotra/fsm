"""Integration tests on the example lab.

The same tests run on the in-memory transport (one process) and on NATS with the lab
split across several OS processes (see ``lab_env`` in conftest.py): user code and test
code are identical.
"""

from __future__ import annotations

import pytest

from statemachine_dist import MachineDead, SettingRejected, TransitionNotAllowed

from .conftest import LabEnv
from .helpers import eventually

CHANNELS = [f"HV::ch{i:02d}" for i in range(4)]
CHILDREN = ["PSU::PowerSupply", "TEMP::Chiller", "DAQ::Digitizer", *CHANNELS]


async def test_lab_comes_up_idle(lab_env: LabEnv) -> None:
    tree = lab_env.tree
    for name in ["LAB::Measurement", *CHILDREN]:
        handle = await tree.get(name)
        await handle.wait_for("idle", "off", timeout=5)
    m = await tree.get("LAB::Measurement")
    assert m.allowed_events == ["configure"]
    assert m.meta is not None and set(m.meta.children) == set(CHILDREN)


async def test_full_measurement_run(lab_env: LabEnv) -> None:
    tree = lab_env.tree
    m = await tree.get("LAB::Measurement")
    assert await m.send("configure") == "ready"
    psu = await tree.get("PSU::PowerSupply")
    chiller = await tree.get("TEMP::Chiller")
    daq = await tree.get("DAQ::Digitizer")
    assert psu.state == "on" and chiller.state in ("cooling", "stable")
    for ch in CHANNELS:
        assert (await tree.get(ch)).state == "on"
    await psu.wait_param("current", lambda v: abs(v - 1.2) < 1e-6)
    await chiller.wait_for("stable", timeout=10)
    assert await m.send("start") == "running"
    assert daq.state == "acquiring"
    first = await daq.wait_param("count", lambda v: v > 0)
    await daq.wait_param("count", lambda v: v > first + 50)
    assert await m.send("stop") == "ready"
    await eventually(lambda: m.params.runs.value == 1)
    assert daq.state == "idle"
    assert await m.send("shutdown") == "idle"
    assert psu.state == "off" and chiller.state == "idle"


async def test_start_rejected_until_chiller_stable(lab_env: LabEnv) -> None:
    tree = lab_env.tree
    m = await tree.get("LAB::Measurement")
    await m.send("configure")
    with pytest.raises(TransitionNotAllowed):
        await m.send("start")  # the chiller is still cooling
    assert m.state == "ready"
    await (await tree.get("TEMP::Chiller")).wait_for("stable", timeout=10)
    await m.send("start")


async def test_psu_overcurrent_trips_and_puts_lab_in_error(lab_env: LabEnv) -> None:
    tree = lab_env.tree
    m = await tree.get("LAB::Measurement")
    psu = await tree.get("PSU::PowerSupply")
    await m.send("configure")
    await psu.params.sim_load.set(5.0)  # 12 V / 5 Ω = 2.4 A > 2 A
    await psu.wait_for("fault", timeout=5)
    await m.wait_for("error", timeout=5)
    with pytest.raises(TransitionNotAllowed):
        await m.send("start")
    await psu.params.sim_load.set(10.0)
    assert await m.send("recover") == "idle"
    assert psu.state == "off"
    for name in CHILDREN:
        assert (await tree.get(name)).state in ("off", "idle")


async def test_hv_channel_trip_puts_lab_in_error(lab_env: LabEnv) -> None:
    tree = lab_env.tree
    m = await tree.get("LAB::Measurement")
    await m.send("configure")
    ch = await tree.get("HV::ch02")
    await ch.params.sim_leak.set(20.0)
    await ch.wait_for("tripped", timeout=5)
    await m.wait_for("error", timeout=5)
    await ch.params.sim_leak.set(0.0)
    await m.send("recover")
    assert ch.state == "off"


async def test_setting_validation_through_the_tree(lab_env: LabEnv) -> None:
    tree = lab_env.tree
    psu = await tree.get("PSU::PowerSupply")
    with pytest.raises(SettingRejected, match="range"):
        await psu.params.v_set.set(100)
    await psu.params.sim_load.set(5.0)
    await psu.params.v_set.set(12)
    await psu.send("switch_on")
    await psu.wait_for("fault", timeout=5)
    with pytest.raises(SettingRejected, match="cannot be set in state fault"):
        await psu.params.v_set.set(1)
    daq = await tree.get("DAQ::Digitizer")
    with pytest.raises(TransitionNotAllowed):
        await daq.send("stop_acq")


async def test_dead_chiller_puts_lab_in_error(lab_env: LabEnv) -> None:
    tree = lab_env.tree
    m = await tree.get("LAB::Measurement")
    chiller = await tree.get("TEMP::Chiller")
    await m.send("configure")
    await lab_env.kill("TEMP")
    await chiller.wait_for("DEAD", timeout=lab_env.dead_after + 1)
    await m.wait_for("error", timeout=2)
    with pytest.raises(MachineDead):
        await chiller.send("cool_down")
    await lab_env.revive("TEMP")
    await chiller.wait_for("idle", timeout=10)  # a restarted process starts afresh
    await m.send("recover")
    assert m.state == "idle"
