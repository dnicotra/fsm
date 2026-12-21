"""Relationships, predicates and the ``.when()`` rule engine."""

from __future__ import annotations

import pytest
from statemachine import State
from statemachine.exceptions import InvalidDefinition

from labfsm import (
    DEAD,
    UNKNOWN,
    Child,
    Children,
    CommandRejected,
    DistributedStateMachine,
    Monitored,
    Peer,
    Setting,
    TransitionNotAllowed,
    instance,
    predicate,
    when,
)
from labfsm import State as DistState
from labfsm.proxies import expand_names
from labfsm.testing import TreeFactory

from .helpers import eventually


class Switch(DistributedStateMachine, domain="SW"):
    """A child that can be put in any state by hand."""

    a = State(initial=True)
    b = State()
    c = State()

    to_a = b.to(a) | c.to(a)
    to_b = a.to(b) | c.to(b)
    to_c = a.to(c) | b.to(c)

    level = Setting(float, default=0.0)


def switches(n: int) -> list:  # type: ignore[type-arg]
    return [instance(Switch, name=f"s{i}") for i in range(n)]


def test_brace_expansion() -> None:
    assert expand_names("HV::ch{00..03}") == ["HV::ch00", "HV::ch01", "HV::ch02", "HV::ch03"]
    assert expand_names("HV::ch{8..10}") == ["HV::ch8", "HV::ch9", "HV::ch10"]
    assert expand_names("X::{a,b}{1..2}") == ["X::a1", "X::a2", "X::b1", "X::b2"]
    assert expand_names("X::plain") == ["X::plain"]


def test_definition_errors() -> None:
    with pytest.raises(InvalidDefinition, match="prepare"):

        class Bad(DistributedStateMachine, domain="B"):
            idle = State(initial=True)
            ready = State()
            prepare = idle.to(ready)
            back = ready.to(idle)

    with pytest.raises(InvalidDefinition, match="events"):

        class Shadow(DistributedStateMachine, domain="B"):
            idle = State(initial=True)
            ready = State()
            go = idle.to(ready)
            back = ready.to(idle)
            events = Monitored(int)

    with pytest.raises(ValueError, match="invalid domain"):

        class BadDomain(DistributedStateMachine, domain="A.B"):
            idle = State(initial=True)
            ready = State()
            go = idle.to(ready)
            back = ready.to(idle)

    with pytest.raises(ValueError, match="Children"):
        Child("X::a{1..2}")
    with pytest.raises(TypeError, match="predicate"):
        DistState().to(DistState()).when(lambda m: True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="truth value"):
        bool(Child("X::a").is_("b"))


async def test_rule_fires_from_child_state(tree_factory: TreeFactory) -> None:
    class Parent(DistributedStateMachine, domain="P"):
        ok = State(initial=True)
        alarm = State()
        sw = Child("SW::s0")
        raise_alarm = ok.to(alarm).when(sw.is_("c"))
        clear = alarm.to(ok).when(sw.is_("a"))

    tree = await tree_factory(Parent, *switches(1), hb_interval=0.1)
    parent = await tree.get("P::Parent")
    sw = await tree.get("SW::s0")
    await sw.send("to_b")
    await tree.settle()
    assert parent.state == "ok"
    await sw.send("to_c")
    await parent.wait_for("alarm")
    await sw.send("to_a")
    await parent.wait_for("ok")
    assert tree.host("P::Parent").rule_errors == []


async def test_rule_fires_from_own_parameter(tree_factory: TreeFactory) -> None:
    class Heater(DistributedStateMachine, domain="H"):
        idle = State(initial=True)
        hot = State()
        temp = Monitored(float, every=0.02, limits=(0, 50))
        overheat = idle.to(hot).when(temp.above(40))
        cooled = hot.to(idle).when(temp.below(30))

        def __init__(self) -> None:
            self.t = 20.0
            super().__init__()

        def read_temp(self) -> float:
            return self.t

    tree = await tree_factory(Heater, hb_interval=0.1)
    h = await tree.get("H::Heater")
    tree.machine("H::Heater").t = 45.0  # type: ignore[attr-defined]
    await h.wait_for("hot")
    tree.machine("H::Heater").t = 35.0  # type: ignore[attr-defined]
    await tree.settle()
    assert h.state == "hot"  # 35 is not below 30: hysteresis
    tree.machine("H::Heater").t = 25.0  # type: ignore[attr-defined]
    await h.wait_for("idle")


async def test_rule_on_child_parameter_and_composition(tree_factory: TreeFactory) -> None:
    class Parent(DistributedStateMachine, domain="P"):
        ok = State(initial=True)
        alarm = State()
        x = Child("SW::s0")
        y = Child("SW::s1")
        both = (x.is_("b") & y.is_("b")) | x.params.level.above(5)
        not_c = ~x.is_("c")
        raise_alarm = ok.to(alarm).when(both & not_c)
        clear = alarm.to(ok).when(~both | x.is_("c"))

    tree = await tree_factory(Parent, *switches(2), hb_interval=0.1)
    parent = await tree.get("P::Parent")
    x, y = await tree.get("SW::s0"), await tree.get("SW::s1")
    await x.send("to_b")
    await tree.settle()
    assert parent.state == "ok"
    await y.send("to_b")
    await parent.wait_for("alarm")
    await y.send("to_a")
    await parent.wait_for("ok")
    await x.params.level.set(6)
    await parent.wait_for("alarm")
    await x.send("to_c")
    await parent.wait_for("ok")


async def test_children_aggregates_and_count(tree_factory: TreeFactory) -> None:
    class Group(DistributedStateMachine, domain="G"):
        some = State(initial=True)
        many = State()
        all_c = State()
        kids = Children("SW::s{0..3}")
        go_many = some.to(many).when(kids.count("b", "c") >= 2)
        go_all = (some.to(all_c) | many.to(all_c)).when(kids.all("c"))
        back = (many.to(some) | all_c.to(some)).when(kids.none("b", "c"))

    tree = await tree_factory(Group, *switches(4), hb_interval=0.1)
    g = await tree.get("G::Group")
    group = tree.machine("G::Group")
    assert len(group.kids) == 4  # type: ignore[attr-defined]
    assert group.kids["s1"].name == "SW::s1"  # type: ignore[attr-defined]
    assert group.kids.count("a") == 4  # type: ignore[attr-defined]
    s = [await tree.get(f"SW::s{i}") for i in range(4)]
    await s[0].send("to_b")
    await tree.settle()
    assert g.state == "some"
    await s[1].send("to_c")
    await g.wait_for("many")
    for k in s:
        if not k.is_("c"):
            await k.send("to_c")
    await g.wait_for("all_c")
    for k in s:
        await k.send("to_a")
    await g.wait_for("some")


async def test_children_send_gathers_errors(tree_factory: TreeFactory) -> None:
    class Group(DistributedStateMachine, domain="G"):
        idle = State(initial=True)
        busy = State()
        kids = Children("SW::s{0..2}")
        go = idle.to(busy)
        back = busy.to(idle)

        async def on_go(self) -> None:
            self.results = await self.kids.send("to_b")

    tree = await tree_factory(Group, *switches(3), hb_interval=0.1)
    g = await tree.get("G::Group")
    await g.send("go")
    assert tree.machine("G::Group").results == {  # type: ignore[attr-defined]
        "SW::s0": "b",
        "SW::s1": "b",
        "SW::s2": "b",
    }
    await (await tree.get("SW::s1")).send("to_a")
    with pytest.raises(ExceptionGroup) as info:
        await tree.machine("G::Group").kids.send("to_b")  # type: ignore[attr-defined]
    assert len(info.value.exceptions) == 2
    assert all(isinstance(e, TransitionNotAllowed) for e in info.value.exceptions)


async def test_loop_guard(tree_factory: TreeFactory) -> None:
    class PingPong(DistributedStateMachine, domain="L"):
        ping = State(initial=True)
        pong = State()
        armed = Setting(bool, default=False)
        always = predicate(lambda m: bool(m.armed), "armed")
        go = ping.to(pong).when(always)
        back = pong.to(ping).when(always)

    tree = await tree_factory(PingPong, hb_interval=0.1)
    pp = await tree.get("L::PingPong")
    host = tree.host("L::PingPong")
    await pp.params.armed.set(True)
    await eventually(lambda: bool(host.rule_errors))
    assert "more than 32 automatic transitions" in host.rule_errors[0]
    await tree.settle()
    # machine stays in its last state and is still usable
    state = pp.state
    assert state in ("ping", "pong")
    await pp.params.armed.set(False)
    await pp.send("go" if state == "ping" else "back")


async def test_guard_rejection_skips_rule(tree_factory: TreeFactory) -> None:
    class Guarded(DistributedStateMachine, domain="L"):
        a = State(initial=True)
        b = State()
        c = State()
        sw = Child("SW::s0")
        allow = Setting(bool, default=False)
        first = a.to(b, cond="allowed").when(sw.is_("b"))
        second = a.to(c).when(sw.is_("b"))
        reset = b.to(a) | c.to(a)

        def allowed(self) -> bool:
            return bool(self.allow)

    tree = await tree_factory(Guarded, *switches(1), hb_interval=0.1)
    g = await tree.get("L::Guarded")
    await (await tree.get("SW::s0")).send("to_b")
    await g.wait_for("c")  # first is declared first but its guard rejects it


async def test_predicates_as_guards_and_transition_not_allowed(tree_factory: TreeFactory) -> None:
    class Gate(DistributedStateMachine, domain="L"):
        closed = State(initial=True)
        open_ = State()
        sw = Child("SW::s0")
        open_gate = closed.to(open_, cond=sw.is_("b"))
        close_gate = open_.to(closed)

    tree = await tree_factory(Gate, *switches(1), hb_interval=0.1)
    gate = await tree.get("L::Gate")
    with pytest.raises(TransitionNotAllowed, match="Open gate"):
        await gate.send("open_gate")
    with pytest.raises(TransitionNotAllowed):
        await gate.send("close_gate")
    with pytest.raises(TransitionNotAllowed):
        await gate.send("no_such_event")
    await (await tree.get("SW::s0")).send("to_b")
    await tree.settle()
    assert await gate.send("open_gate") == "open_"


async def test_function_form_of_when(tree_factory: TreeFactory) -> None:
    class F(DistributedStateMachine, domain="F"):
        a = State(initial=True)
        b = State()
        sw = Child("SW::s0")
        go = when(a.to(b), sw.is_("c"))
        back = b.to(a)

    tree = await tree_factory(F, *switches(1), hb_interval=0.1)
    f = await tree.get("F::F")
    await (await tree.get("SW::s0")).send("to_c")
    await f.wait_for("b")


async def test_peer_is_read_only_and_dead_unknown(tree_factory: TreeFactory) -> None:
    class Watcher(DistributedStateMachine, domain="W"):
        fine = State(initial=True)
        blind = State()
        other = Peer("SW::s0")
        ghost = Peer("SW::nobody")
        lost = fine.to(blind).when(other.is_dead())
        found = blind.to(fine).when(~other.is_dead())

    tree = await tree_factory(Watcher, *switches(1), hb_interval=0.1)
    w = tree.machine("W::Watcher")
    assert w.other.state == "a"  # type: ignore[attr-defined]
    assert w.ghost.state == DEAD  # type: ignore[attr-defined]
    assert not hasattr(w.other, "send")  # type: ignore[attr-defined]
    with pytest.raises(CommandRejected):
        await w.other.params.level.set(3)  # type: ignore[attr-defined]
    handle = await tree.get("W::Watcher")
    await tree.kill("SW")
    await handle.wait_for("blind", timeout=2)
    await tree.revive("SW")
    await handle.wait_for("fine", timeout=2)
    assert UNKNOWN not in (w.other.state,)  # type: ignore[attr-defined]


async def test_name_class_keyword(tree_factory: TreeFactory) -> None:
    class Gauge(DistributedStateMachine, domain="VAC", name="gauge"):
        vented = State(initial=True)
        good = State()
        pump = vented.to(good)
        vent = good.to(vented)

    assert Gauge.fsm_default_name() == "VAC::gauge"
    tree = await tree_factory(Gauge, hb_interval=0.1)
    assert await (await tree.get("VAC::gauge")).send("pump") == "good"
