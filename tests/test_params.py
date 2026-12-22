"""Monitored and Setting parameters."""

from __future__ import annotations

import enum
from typing import Literal

import pytest
from statemachine import State
from statemachine.exceptions import InvalidDefinition

from labfsm import DistributedStateMachine, Monitored, Setting, SettingRejected
from labfsm.testing import FakeInstrument, TreeFactory

from .helpers import eventually


class Mode(enum.Enum):
    SLOW = "slow"
    FAST = "fast"


class Supply(DistributedStateMachine, domain="PSU"):
    off = State(initial=True)
    on = State()
    locked = State()

    switch_on = off.to(on)
    switch_off = on.to(off)
    lock = off.to(locked) | on.to(locked)
    unlock = locked.to(off)

    voltage = Monitored(float, unit="V", every=0.02, deadband=0.05)
    v_set = Setting(float, unit="V", range=(0, 30), allowed_in=["off", "on"], default=0.0)
    mode = Setting(Mode, default="slow")
    polarity = Setting(Literal["pos", "neg"], default="pos")
    enabled = Setting(bool, default=False)
    computed = Monitored(float, every=None)

    def __init__(self) -> None:
        self.dev = FakeInstrument(volt=0.0)
        self.writes: list[float] = []
        super().__init__()

    def read_voltage(self) -> float:
        return float(self.dev.query("VOLT?"))

    def write_v_set(self, value: float) -> None:
        self.writes.append(value)
        self.dev.write(f"VOLT {value}")


def test_allowed_in_names_states_of_the_class() -> None:
    with pytest.raises(InvalidDefinition, match=r"Typo.level: allowed_in names 'of'"):

        class Typo(Supply, domain="BAD"):
            level = Setting(float, allowed_in=["on", "of"])

    for bad in ("off", []):
        with pytest.raises(TypeError, match="allowed_in= takes a list of state ids"):
            Setting(float, allowed_in=bad)  # type: ignore[arg-type]


async def test_setting_validation(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Supply, hb_interval=0.1)
    psu = await tree.get("PSU::Supply")
    assert psu.params.v_set.value == 0.0
    assert await psu.params.v_set.set(12) == 12.0
    await eventually(lambda: psu.params.v_set.value == 12.0)
    with pytest.raises(SettingRejected, match="outside range"):
        await psu.params.v_set.set(31)
    with pytest.raises(SettingRejected, match="outside range"):
        await psu.params.v_set.set(-1)
    with pytest.raises(SettingRejected, match="not a valid float"):
        await psu.params.v_set.set("abc")
    await psu.send("lock")
    with pytest.raises(SettingRejected, match="cannot be set in state locked"):
        await psu.params.v_set.set(5)
    await psu.send("unlock")
    assert tree.machine("PSU::Supply").writes == [12.0]  # type: ignore[attr-defined]

    assert await psu.params.mode.set("fast") == "fast"
    with pytest.raises(SettingRejected):
        await psu.params.mode.set("warp")
    assert await psu.params.polarity.set("neg") == "neg"
    with pytest.raises(SettingRejected):
        await psu.params.polarity.set("both")
    assert await psu.params.enabled.set(True) is True
    with pytest.raises(SettingRejected, match="no setting"):
        await psu.params.voltage.set(3)
    with pytest.raises(SettingRejected, match="no setting"):
        await psu.params.nope.set(3)


async def test_metadata(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Supply, hb_interval=0.1)
    psu = await tree.get("PSU::Supply")
    assert psu.meta is not None
    params = {p.name: p for p in psu.meta.params}
    assert params["v_set"].range == (0, 30)
    assert params["v_set"].allowed_in == ["off", "on"]
    assert params["mode"].type == "enum" and params["mode"].choices == ["slow", "fast"]
    assert params["polarity"].choices == ["pos", "neg"]
    assert params["voltage"].unit == "V" and params["voltage"].kind == "monitored"
    assert set(psu.meta.events) == {"switch_on", "switch_off", "lock", "unlock"}
    assert ("off", "switch_on", "on") in psu.meta.transitions
    assert psu.allowed_events == ["switch_on", "lock"]


async def test_monitored_polling_deadband_and_errors(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Supply, hb_interval=0.1)
    psu = await tree.get("PSU::Supply")
    machine = tree.machine("PSU::Supply")
    dev: FakeInstrument = machine.dev  # type: ignore[attr-defined]
    seen: list[float] = []
    psu.remote.add_listener(
        lambda r, kind: seen.append(r.params["voltage"].value) if kind == "param" else None
    )
    dev.set("VOLT", 1.0)
    await psu.wait_param("voltage", lambda v: v == 1.0)
    dev.set("VOLT", 1.02)  # inside the deadband: not published
    await tree.settle(quiet=0.15)
    assert psu.params.voltage.value == 1.0
    dev.fail("timeout on GPIB0::5")
    await eventually(lambda: psu.params.voltage.quality == "error")
    assert "timeout on GPIB0::5" in (psu.params.voltage.error or "")
    assert psu.params.voltage.value == 1.0  # last good value kept
    dev.heal()
    dev.set("VOLT", 2.0)
    await psu.wait_param("voltage", lambda v: v == 2.0)
    assert psu.params.voltage.quality == "ok"
    st = tree.host("PSU::Supply")
    assert any("read_voltage failed" in r.message for r in st.local_log)


async def test_computed_parameter_and_poll_interval(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Supply, hb_interval=0.1)
    psu = await tree.get("PSU::Supply")
    machine = tree.machine("PSU::Supply")
    machine.computed = 3.5  # type: ignore[attr-defined]
    await psu.wait_param("computed", lambda v: v == 3.5)
    assert machine.computed == 3.5  # type: ignore[attr-defined]
    host = tree.host("PSU::Supply")
    await psu.control("set_poll", param="voltage", every=None)
    polls = host.machine.__dict__["_fsm_readers"]["read_voltage"].polls  # type: ignore[union-attr]
    await tree.settle(quiet=0.1)
    assert host.machine.__dict__["_fsm_readers"]["read_voltage"].polls == polls  # type: ignore[union-attr]
    await psu.control("set_poll", param="voltage", every=0.01)
    await eventually(
        lambda: host.machine.__dict__["_fsm_readers"]["read_voltage"].polls > polls + 3  # type: ignore[union-attr]
    )


def test_unhosted_parameters_behave_like_attributes() -> None:
    psu = Supply()
    assert psu.v_set == 0.0
    psu.computed = 2.0
    assert psu.computed == 2.0
    psu.switch_on()
    assert psu.on.is_active
