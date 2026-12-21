"""``param.unreliable()``: rules that fail safe when a reading is lost."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from statemachine import State

from labfsm import Child, DistributedStateMachine, Monitored
from labfsm.machine import binding
from labfsm.messages import ParamValue
from labfsm.proxies import UNKNOWN, ChildProxy
from labfsm.testing import TreeFactory

from .helpers import eventually


def make_supply(name: str, fail_safe: bool) -> type[DistributedStateMachine]:
    """A supply with a trip on its current: on the value only, or failing safe."""

    class Supply(DistributedStateMachine, domain="REL", name=name):
        on = State(initial=True)
        fault = State()
        reset = fault.to(on)

        current = Monitored(float, every=0.02)
        too_high = current.above(2.0)
        # unknown on a failed read: alone, the comparison does not trip
        trip = on.to(fault).when(too_high | current.unreliable() if fail_safe else too_high)

        def __init__(self) -> None:
            self.amps = 0.5
            self.broken = False
            super().__init__()

        def read_current(self) -> float:
            if self.broken:
                raise OSError("sensor not answering")
            return self.amps

    return Supply


async def test_a_failed_reading_trips_only_the_fail_safe_rule(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(
        make_supply("Supply", True), make_supply("NaiveSupply", False), hb_interval=0.1
    )
    safe, naive = await tree.get("REL::Supply"), await tree.get("REL::NaiveSupply")
    await safe.wait_param("current", lambda v: v == 0.5)
    await naive.wait_param("current", lambda v: v == 0.5)
    assert safe.state == naive.state == "on"  # a good reading: neither trips
    for name in ("REL::Supply", "REL::NaiveSupply"):
        tree.machine(name).broken = True
    await safe.wait_for("fault", timeout=2)
    await tree.settle()
    assert naive.state == "on"  # the comparison alone never saw the failure
    log = [r.message for r in tree.host("REL::Supply").local_log]
    assert any("current.unreliable()" in line for line in log)


async def test_too_high_still_trips(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(make_supply("Supply", True), hb_interval=0.1)
    safe = await tree.get("REL::Supply")
    tree.machine("REL::Supply").amps = 5.0
    await safe.wait_for("fault", timeout=2)


async def test_not_read_yet_is_not_unreliable(tree_factory: TreeFactory) -> None:
    class NeverRead(DistributedStateMachine, domain="REL"):
        watching = State(initial=True)
        alarm = State()
        clear = alarm.to(watching)
        level = Monitored(float, every=None)  # never polled: no value, quality ok
        lost = watching.to(alarm).when(level.unreliable())

    tree = await tree_factory(NeverRead, hb_interval=0.1)
    await tree.settle()
    assert (await tree.get("REL::NeverRead")).state == "watching"


class Sensor(DistributedStateMachine, domain="SENS"):
    idle = State(initial=True)
    busy = State()
    go = idle.to(busy)
    back = busy.to(idle)
    temp = Monitored(float, every=0.02)

    def __init__(self) -> None:
        self.broken = False
        super().__init__()

    def read_temp(self) -> float:
        if self.broken:
            raise OSError("thermocouple open")
        return 4.2


class Watcher(DistributedStateMachine, domain="WATCH"):
    ok = State(initial=True)
    alarm = State()
    clear = alarm.to(ok)
    sensor = Child("SENS::Sensor")
    lost = ok.to(alarm).when(sensor.params.temp.unreliable())


async def test_a_related_reading_that_fails_or_dies(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Sensor, Watcher, hb_interval=0.1)
    watcher, sensor = await tree.get("WATCH::Watcher"), await tree.get("SENS::Sensor")
    await sensor.wait_param("temp", lambda v: v == 4.2)
    await tree.settle()
    assert watcher.state == "ok"  # start-up (UNKNOWN, then synced) does not trip

    tree.machine("SENS::Sensor").broken = True  # the child's reader fails
    await watcher.wait_for("alarm", timeout=2)
    tree.machine("SENS::Sensor").broken = False
    await sensor.wait_param("temp", lambda v: v == 4.2)
    await watcher.send("clear")
    await tree.settle()
    assert watcher.state == "ok"

    await tree.kill("SENS")  # the child's process dies: DEAD after 3 heartbeats
    await watcher.wait_for("alarm", timeout=3)


async def test_an_excluded_child_is_not_unreliable(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Sensor, Watcher, hb_interval=0.1)
    watcher = await tree.get("WATCH::Watcher")
    await tree.settle()
    await tree.exclude("WATCH::Watcher", "SENS::Sensor")
    await tree.kill("SENS")
    await eventually(lambda: tree.directory.get("SENS::Sensor").state == "DEAD", timeout=3)
    await tree.settle()
    assert watcher.state == "ok"


def test_unknown_while_resynchronising_and_true_for_a_missing_parameter() -> None:
    pred = Watcher.fsm_relationships["sensor"].params.temp.unreliable()
    other = Watcher.fsm_relationships["sensor"].params.nonexistent.unreliable()
    machine = Watcher()

    def world(state: str, quality: str = "ok") -> None:
        remote: Any = SimpleNamespace(
            state=state,
            alive=state not in ("DEAD", UNKNOWN),
            synced=state not in ("DEAD", UNKNOWN),
            params={"temp": ParamValue.of(4.2, quality=quality)},
            meta=None,
        )
        child = ChildProxy(remote, "SENS::Sensor", "WATCH::Watcher", lambda: None, lambda n: False)
        binding(machine)._proxies = {"sensor": child}

    world(UNKNOWN)
    assert pred.evaluate(machine) is None
    world("idle")
    assert pred.evaluate(machine) is False
    assert other.evaluate(machine) is True
    world("idle", quality="error")
    assert pred.evaluate(machine) is True
    world("DEAD", quality="stale")
    assert pred.evaluate(machine) is True
    assert pred.describe() == "sensor.params.temp.unreliable()"
