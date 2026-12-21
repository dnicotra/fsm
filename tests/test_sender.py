"""Every published transition says who caused it: the command's sender, or ``"rule"``.

``labfsm watch`` prints it ("tripped (on -> trip) by rule"), and the chaos test relies on it
to tell rule-fired transitions from commanded ones.
"""

from __future__ import annotations

import asyncio

from statemachine import State

from labfsm import Child, DistributedStateMachine, MachineHandle, Setting, Tree
from labfsm.messages import StateMsg
from labfsm.testing import TreeFactory

from .helpers import eventually


class Heater(DistributedStateMachine, domain="SND"):
    off = State(initial=True)
    on = State()
    hot = State()

    switch_on = off.to(on)
    switch_off = on.to(off) | hot.to(off)

    temp = Setting(float, default=0.0)
    overheat = on.to(hot).when(temp.above(50))


class Breaker(DistributedStateMachine, domain="BRK"):
    """A trip with a protective entry callback, as real machines have."""

    closed = State(initial=True)
    tripped = State()
    load = Setting(float, default=0.0)
    trip = closed.to(tripped).when(load.above(10))
    reset = tripped.to(closed)

    def __init__(self) -> None:
        self.output = 1.0
        super().__init__()

    def on_enter_tripped(self) -> None:  # blocking: runs in the worker thread
        self.output = 0.0

    def after_trip(self) -> None:
        pass


class SlowHeater(DistributedStateMachine, domain="SLOW"):
    """Its command keeps running in the target state, while the scheduler publishes it."""

    off = State(initial=True)
    on = State()
    switch_on = off.to(on)
    switch_off = on.to(off)

    def after_switch_on(self) -> None:
        self.fsm_sleep(0.2)


class Watcher(DistributedStateMachine, domain="WATCH"):
    """Follows a child: a rule fired by another machine's change."""

    idle = State(initial=True)
    alarm = State()
    heater = Child("SND::Heater")
    to_alarm = idle.to(alarm).when(heater.is_("hot"))
    reset = alarm.to(idle)


def record(tree: Tree, *domains: str) -> list[tuple[str, str | None, str | None]]:
    """(machine, event, sender) of every state publication of ``domains``' runtimes."""
    seen: list[tuple[str, str | None, str | None]] = []

    def on_state(msg: StateMsg) -> None:
        if msg.event is not None:
            seen.append((msg.machine, msg.event, msg.sender))

    for domain in domains:
        tree.runtimes[domain].on_state_change(on_state)
    return seen


async def last_transition(h: MachineHandle, event: str) -> str | None:
    """The sender of ``h``'s last transition, once it is ``event``, as clients see it."""

    def arrived() -> bool:
        tr = h.remote.last_transition
        return tr is not None and tr.event == event

    await eventually(arrived)
    assert h.remote.last_transition is not None
    return h.remote.last_transition.sender


async def test_commanded_and_rule_fired_transitions(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Heater, user="alice")
    seen = record(tree, "SND")
    h = await tree.get("SND::Heater")
    assert await h.send("switch_on") == "on"
    await h.params.temp.set(60)  # a command; the rule fires after it
    await h.wait_for("hot")
    await tree.settle()
    assert ("SND::Heater", "switch_on", "alice") in seen
    assert ("SND::Heater", "overheat", "rule") in seen
    assert all(sender is not None for _, _, sender in seen), seen


async def test_rule_with_blocking_callbacks(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Breaker, user="alice")
    seen = record(tree, "BRK")
    b = await tree.get("BRK::Breaker")
    await b.params.load.set(20)
    await b.wait_for("tripped")
    await tree.settle()
    assert seen == [("BRK::Breaker", "trip", "rule")]
    await b.params.load.set(0)
    assert await b.send("reset") == "closed"
    await tree.settle()
    assert seen[-1] == ("BRK::Breaker", "reset", "alice")


async def test_proxies_see_the_sender(tree_factory: TreeFactory) -> None:
    """What clients (``labfsm watch``, the UI) read: ``RemoteMachine.last_transition``."""
    tree = await tree_factory(Heater, user="alice")
    h: MachineHandle = await tree.get("SND::Heater")
    await h.params.temp.set(60)
    await h.send("switch_on")  # the rule fires right after the command (D4)
    await h.wait_for("hot")
    assert await last_transition(h, "overheat") == "rule"
    assert await h.send("switch_off") == "off"
    assert await last_transition(h, "switch_off") == "alice"


async def test_rule_fired_by_another_machine(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Heater, Watcher, user="alice")
    seen = record(tree, "WATCH")
    h = await tree.get("SND::Heater")
    w = await tree.get("WATCH::Watcher")
    await h.params.temp.set(60)
    await h.send("switch_on")
    await w.wait_for("alarm")
    await tree.settle()
    assert seen == [("WATCH::Watcher", "to_alarm", "rule")]


async def test_command_still_running_in_its_target_state(tree_factory: TreeFactory) -> None:
    """Published while ``after_switch_on()`` runs: by the scheduler, not by the command."""
    tree = await tree_factory(SlowHeater, user="alice")
    seen = record(tree, "SLOW")
    h = await tree.get("SLOW::SlowHeater")
    command = asyncio.create_task(h.send("switch_on"))
    await h.wait_for("on")
    assert seen == [("SLOW::SlowHeater", "switch_on", "alice")]
    assert await command == "on"
    await tree.settle()
    assert seen == [("SLOW::SlowHeater", "switch_on", "alice")]
