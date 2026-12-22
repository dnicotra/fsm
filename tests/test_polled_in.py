"""``polled_in``: parameters read only in some states."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from statemachine import State
from statemachine.exceptions import InvalidDefinition

from labfsm import (
    Child,
    DistributedStateMachine,
    Monitored,
    Setting,
    predicate,
    reads,
)
from labfsm.messages import ParamMsg, decode
from labfsm.testing import TreeFactory

from .helpers import eventually

NEVER_AGAIN = 60.0
"""A period no test waits for: a second read can only come from entering a state."""


class Board(DistributedStateMachine, domain="BRD"):
    absent = State(initial=True)
    found = State()
    ready = State()

    find = absent.to(found)
    configure = found.to(ready)
    lose = found.to(absent) | ready.to(absent)

    temp = Monitored(float, every=0.02, polled_in=["found", "ready"])

    def __init__(self) -> None:
        self.reading: Any = 20.0
        self.read_in: list[str] = []
        super().__init__()

    async def read_temp(self) -> float:
        self.read_in.append(self.state_name)
        if isinstance(self.reading, Exception):
            raise self.reading
        return self.reading  # type: ignore[no-any-return]


async def test_polled_only_in_its_states(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Board, hb_interval=0.1)
    board = await tree.get("BRD::Board")
    machine: Any = tree.machine("BRD::Board")
    await tree.settle(quiet=0.1)
    assert machine.read_in == []
    assert (board.params.temp.value, board.params.temp.quality) == (None, "inactive")

    await board.send("find")
    await board.wait_param("temp", lambda v: v == 20.0)
    assert board.params.temp.error is None
    await board.send("configure")  # to another of its states: polling goes on
    machine.reading = 21.0
    await board.wait_param("temp", lambda v: v == 21.0)

    await board.send("lose")
    await eventually(lambda: board.params.temp.quality == "inactive")
    n = len(machine.read_in)
    machine.reading = 22.0
    await tree.settle(quiet=0.1)
    assert len(machine.read_in) == n
    assert set(machine.read_in) == {"found", "ready"}
    assert board.params.temp.value == 21.0  # the last one read
    assert board.params.temp.error is None  # nothing is wrong

    await board.send("find")
    await board.wait_param("temp", lambda v: v == 22.0)
    assert board.meta is not None
    assert board.meta.params[0].polled_in == ["found", "ready"]


async def test_read_at_once_on_entering(tree_factory: TreeFactory) -> None:
    class Rare(Board, domain="RARE"):
        temp = Monitored(float, every=NEVER_AGAIN, polled_in=["found"])

    tree = await tree_factory(Rare, hb_interval=0.1)
    rare = await tree.get("RARE::Rare")
    machine: Any = tree.machine("RARE::Rare")
    for value in (1.0, 2.0):  # the second time, the first period is far from over
        machine.reading = value
        await rare.send("find")
        await rare.wait_param("temp", lambda v, value=value: v == value)
        await rare.send("lose")
    assert machine.read_in == ["found", "found"]


async def test_rules_do_not_use_a_value_that_is_not_polled(tree_factory: TreeFactory) -> None:
    """The old value is above both thresholds all along. ``trip`` must wait for the first
    new reading, and ``alarm`` and ``blind`` must never fire."""

    class Oven(DistributedStateMachine, domain="OVN"):
        on = State(initial=True)
        off = State()
        starting = State()
        tripped = State()
        wrong = State()

        temp = Monitored(float, every=0.02, polled_in=["on", "starting"])
        custom = predicate(lambda m: m.temp > 50, uses=["temp"])

        switch_off = on.to(off)
        restart = off.to(starting)
        alarm = off.to(wrong).when(temp.above(50) | custom)
        blind = off.to(wrong).when(temp.unreliable())
        trip = starting.to(tripped).when(temp.above(50))
        reset = tripped.to(on) | wrong.to(on)

        def __init__(self) -> None:
            self.reading = 90.0
            self.gate = threading.Event()
            self.gate.set()
            super().__init__()

        def read_temp(self) -> float:
            self.gate.wait(5)
            return self.reading

    tree = await tree_factory(Oven, hb_interval=0.1)
    oven = await tree.get("OVN::Oven")
    machine: Any = tree.machine("OVN::Oven")
    await oven.wait_param("temp", lambda v: v == 90.0)
    assert await oven.send("switch_off") == "off"
    await tree.settle(quiet=0.1)
    assert oven.state == "off"
    machine.gate.clear()
    machine.reading = 20.0
    await oven.send("restart")
    await tree.settle(quiet=0.1)
    assert oven.state == "starting"  # not tripped by the 90 degrees read before
    assert oven.params.temp.quality == "inactive"
    machine.gate.set()
    await oven.wait_param("temp", lambda v: v == 20.0)
    assert oven.state == "starting"
    machine.reading = 95.0
    await oven.wait_for("tripped")


async def test_a_failing_reader_is_not_unreliable_elsewhere(tree_factory: TreeFactory) -> None:
    """Switching the hardware off makes its reader fail, just before or after the state
    changes: that is not a lost sensor, for the machine or for its parent."""

    class Parent(DistributedStateMachine, domain="PAR"):
        fine = State(initial=True)
        blind = State()
        board = Child("BRD::Board")
        lost = fine.to(blind).when(board.params.temp.unreliable())
        ack = blind.to(fine)

    tree = await tree_factory(Board, Parent, hb_interval=0.1)
    board = await tree.get("BRD::Board")
    parent = await tree.get("PAR::Parent")
    machine: Any = tree.machine("BRD::Board")
    await tree.settle(quiet=0.1)
    assert parent.state == "fine"  # not polled since the start
    await board.send("find")
    machine.reading = OSError("no answer")
    await parent.wait_for("blind")  # a failure in a polled state still counts
    assert Board.temp.unreliable().evaluate(machine) is True
    await board.send("lose")
    await eventually(lambda: board.params.temp.quality == "inactive")
    await parent.send("ack")
    await tree.settle(quiet=0.1)
    assert parent.state == "fine"
    assert Board.temp.unreliable().evaluate(machine) is False
    assert Board.temp.above(0).evaluate(machine) is None


@pytest.mark.parametrize("fails", [False, True])
async def test_a_read_that_spans_a_transition_is_discarded(
    tree_factory: TreeFactory, fails: bool
) -> None:
    class Slow(DistributedStateMachine, domain="SLW"):
        on = State(initial=True)
        off = State()
        switch_off = on.to(off)
        switch_on = off.to(on)
        temp = Monitored(float, every=0.02, polled_in=["on"])

        def __init__(self) -> None:
            self.reading: Any = 1.0
            self.gate = threading.Event()
            self.gate.set()
            self.blocked = False
            super().__init__()

        def read_temp(self) -> float:
            if not self.gate.is_set():
                self.blocked = True
                self.gate.wait(5)
            if isinstance(self.reading, Exception):
                raise self.reading
            return self.reading  # type: ignore[no-any-return]

    tree = await tree_factory(Slow, hb_interval=0.1)
    slow = await tree.get("SLW::Slow")
    machine: Any = tree.machine("SLW::Slow")
    await slow.wait_param("temp", lambda v: v == 1.0)
    machine.gate.clear()
    await eventually(lambda: machine.blocked)
    machine.reading = OSError("switched off") if fails else 2.0
    await slow.send("switch_off")
    machine.gate.set()
    await tree.settle(quiet=0.1)
    assert (slow.params.temp.value, slow.params.temp.quality) == (1.0, "inactive")
    assert machine.temp == 1.0
    log = [r.message for r in tree.host("SLW::Slow").local_log]
    assert not any("switched off" in line for line in log)


async def test_no_read_while_entering_another_state(tree_factory: TreeFactory) -> None:
    """The state has changed as soon as its entry callbacks run, however long they take."""

    class Long(DistributedStateMachine, domain="LNG"):
        on = State(initial=True)
        off = State()
        switch_off = on.to(off)
        switch_on = off.to(on)
        temp = Monitored(float, every=0.005, polled_in=["on"])

        def __init__(self) -> None:
            self.entering = False
            self.reads_while_entering = 0
            super().__init__()

        async def on_enter_off(self) -> None:
            self.entering = True
            await asyncio.sleep(0.2)
            self.entering = False

        async def read_temp(self) -> float:
            self.reads_while_entering += self.entering
            return 1.0

    tree = await tree_factory(Long, hb_interval=0.1)
    long = await tree.get("LNG::Long")
    await long.wait_param("temp", lambda v: v == 1.0)
    await long.send("switch_off")
    assert tree.machine("LNG::Long").reads_while_entering == 0  # type: ignore[attr-defined]


async def test_reads_outputs_and_settings(tree_factory: TreeFactory) -> None:
    """The values of one ``@reads`` go inactive together; a setting it reads back keeps its
    value, and what the reader's failure did to its quality is undone."""

    class Multi(DistributedStateMachine, domain="MUL"):
        off = State(initial=True)
        on = State()
        switch_on = off.to(on, cond="has_setpoint")
        switch_off = on.to(off)
        volts = Monitored(float)
        amps = Monitored(float)
        setpoint = Setting(float, default=5.0)

        def __init__(self) -> None:
            self.fail = False
            super().__init__()

        def has_setpoint(self) -> bool:
            return Multi.setpoint.above(0)(self)

        @reads(volts, amps, setpoint, every=0.02, polled_in=["on"])
        def read_all(self) -> Any:
            if self.fail:
                raise OSError("no answer")
            return 5.0, 0.1, 5.5

    tree = await tree_factory(Multi, hb_interval=0.1)
    multi = await tree.get("MUL::Multi")
    machine: Any = tree.machine("MUL::Multi")
    host = tree.host("MUL::Multi")
    p = multi.params
    assert (p.volts.quality, p.amps.quality, p.setpoint.quality) == ("inactive", "inactive", "ok")
    await multi.send("switch_on")  # the guard can use the setting although it is not polled
    await multi.wait_param("setpoint", lambda v: v == 5.5)
    machine.fail = True
    await eventually(lambda: p.setpoint.quality == "error")

    sent: list[ParamMsg] = []
    emit = host._emit
    host._emit = lambda subject, data: (  # type: ignore[method-assign]
        sent.append(decode(ParamMsg, data)) if ".param." in subject else None,
        emit(subject, data),
    )[1]
    await multi.send("switch_off")
    await eventually(lambda: p.setpoint.quality == "ok")
    assert (p.volts.value, p.volts.quality) == (5.0, "inactive")
    assert (p.amps.value, p.amps.quality) == (0.1, "inactive")
    assert p.setpoint.value == 5.5
    assert [(m.param, m.more) for m in sent] == [
        ("volts", True),
        ("amps", True),
        ("setpoint", False),
    ]
    assert await p.setpoint.set(6) == 6.0
    assert p.setpoint.quality == "ok"


async def test_a_value_assigned_on_entering_is_kept(tree_factory: TreeFactory) -> None:
    class Zeroed(Board, domain="ZER"):
        def on_enter_absent(self) -> None:
            self.temp = 0.0

    tree = await tree_factory(Zeroed, hb_interval=0.1)
    zeroed = await tree.get("ZER::Zeroed")
    await zeroed.send("find")
    await zeroed.wait_param("temp", lambda v: v == 20.0)
    await zeroed.send("lose")
    await zeroed.wait_param("temp", lambda v: v == 0.0)
    await tree.settle(quiet=0.1)
    assert (zeroed.params.temp.value, zeroed.params.temp.quality) == (0.0, "ok")


async def test_start_state_forced_state_and_interval(tree_factory: TreeFactory) -> None:
    class Resumed(Board, domain="RES"):
        temp = Monitored(float, every=None, polled_in=["found"], default=1.0)

        def fsm_resume(self) -> str:
            return "ready"

    tree = await tree_factory(Resumed, hb_interval=0.1)
    m = await tree.get("RES::Resumed")
    machine: Any = tree.machine("RES::Resumed")
    assert (m.params.temp.value, m.params.temp.quality) == (1.0, "ok")  # no interval: not polled
    await m.control("set_poll", param="temp", every=0.02)
    await eventually(lambda: m.params.temp.quality == "inactive")
    await m.control("force_state", state="found")
    await m.wait_param("temp", lambda v: v == 20.0)
    await m.control("force_state", state="absent")
    await eventually(lambda: m.params.temp.quality == "inactive")
    assert set(machine.read_in) == {"found"}


async def test_compound_states(tree_factory: TreeFactory) -> None:
    class Nested(DistributedStateMachine, domain="NST"):
        class powered(State.Compound):  # type: ignore[name-defined,misc]
            warm = State(initial=True)
            hot = State()
            heat = warm.to(hot)

        off = State(initial=True)
        power_on = off.to(powered)
        power_off = powered.to(off)
        n = Monitored(int, every=0.02, polled_in=["powered"])
        k = Monitored(int, every=0.02, polled_in=["hot"])

        def read_n(self) -> int:
            return 1

        def read_k(self) -> int:
            return 2

    tree = await tree_factory(Nested, hb_interval=0.1)
    m = await tree.get("NST::Nested")
    await m.send("power_on")
    await m.wait_param("n", lambda v: v == 1)
    assert m.params.k.quality == "inactive"
    await m.send("heat")
    await m.wait_param("k", lambda v: v == 2)
    assert m.params.n.quality == "ok"
    await m.send("power_off")
    await eventually(lambda: m.params.n.quality == m.params.k.quality == "inactive")


def test_definition_errors() -> None:
    with pytest.raises(InvalidDefinition, match=r"Typo.read_temp: polled_in names 'fuond'"):

        class Typo(Board, domain="BAD"):
            temp = Monitored(float, polled_in=["found", "fuond"])

    with pytest.raises(InvalidDefinition, match="polled_in= belongs to its reader"):

        class Twice(DistributedStateMachine, domain="BAD"):
            a = State(initial=True)
            b = State()
            go = a.to(b) | b.to(a)
            x = Monitored(float, polled_in=["a"])

            @reads(x)
            def read_all(self) -> Any:
                return (1,)

    for bad in ("found", [], [Board.found]):
        with pytest.raises(TypeError, match="takes a list of state ids"):
            Monitored(float, polled_in=bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="takes a list of state ids"):
            reads("x", polled_in=bad)  # type: ignore[arg-type]
