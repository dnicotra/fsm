"""Interruptible commands (decision D17): rules, ``.interrupts()`` events and ``abort``
cut a running command short; protective work is never interrupted."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from statemachine import State

from labfsm import (
    CommandInterrupted,
    DistributedStateMachine,
    DomainRuntime,
    MachineHandle,
    Monitored,
    NotOwner,
    Setting,
    TransitionNotAllowed,
    Tree,
    interrupts,
    when,
)
from labfsm.testing import TreeFactory

from .helpers import eventually


class Psu(DistributedStateMachine, domain="INT"):
    """A supply whose ``start`` ramps for 3 s in a callback (async or blocking)."""

    off = State(initial=True)
    ramping = State()
    on = State()
    fault = State()

    start = off.to(ramping)
    done = ramping.to(on)
    stop = (ramping.to(off) | on.to(off)).interrupts()
    reset = fault.to(off)

    current = Monitored(float, every=0.02)
    blocking = Setting(bool, default=False)

    # per-source rules joined with `|`: both must be registered
    trip = ramping.to(fault).when(current.above(2.0)) | on.to(fault).when(current.above(2.0))

    def __init__(self) -> None:
        self.ramp_steps = 0
        self.reads_during_ramp = 0
        self.ramping_now = False
        self.overcurrent = False  # simulated hardware fault
        super().__init__()

    def read_current(self) -> float:
        if self.ramping_now:
            self.reads_during_ramp += 1
        return 5.0 if self.overcurrent else 0.0

    def write_blocking(self, value: bool) -> None:
        self.blocking = value

    async def after_start(self) -> None:
        if self.blocking:
            await self.run_blocking(self._ramp_blocking)
            return
        for _ in range(30):
            self.ramp_steps += 1
            await asyncio.sleep(0.1)

    def _ramp_blocking(self) -> None:
        self.ramping_now = True
        try:
            for _ in range(30):
                self.ramp_steps += 1
                time.sleep(0.02)  # a driver call: readings queued meanwhile must not be lost
                self.fsm_sleep(0.08)
        finally:
            self.ramping_now = False


def test_rules_joined_with_or_are_all_registered() -> None:
    class Joined(DistributedStateMachine, domain="INT"):
        a = State(initial=True)
        b = State()
        c = State()
        x = State()
        back = x.to(a) | b.to(a) | c.to(a)
        go = a.to(b)
        go2 = b.to(c)
        level = Monitored(float, every=None)
        both = a.to(x).when(level.above(1)) | b.to(x).when(level.above(2), interrupt=False)
        only_c = c.to(x).when(level.above(3)) | a.to(c)

    rules = {(r.event, tuple(sorted(r.sources)), r.interrupt) for r in Joined.fsm_rules}
    assert rules == {
        ("both", ("a",), True),
        ("both", ("b",), False),
        ("only_c", ("c",), True),
    }
    assert Psu.fsm_interrupting == frozenset({"stop"})


def test_function_forms() -> None:
    class Nested(DistributedStateMachine, domain="INT"):
        a = State(initial=True)
        b = State()
        level = Monitored(float, every=None)
        go = when(a.to(b), level.above(1), interrupt=False)
        halt = interrupts(b.to(a))

    assert [(r.event, r.interrupt) for r in Nested.fsm_rules] == [("go", False)]
    assert Nested.fsm_interrupting == frozenset({"halt"})


@pytest.mark.parametrize("blocking", [False, True], ids=["async", "blocking"])
async def test_rule_interrupts_running_command(tree_factory: TreeFactory, blocking: bool) -> None:
    tree = await tree_factory(Psu, hb_interval=0.1)
    psu = await tree.get("INT::Psu")
    await psu.params.blocking.set(blocking)
    t0 = time.monotonic()
    start = asyncio.create_task(psu.send("start", timeout=10))
    await eventually(lambda: psu.state == "ramping")  # published while the callback runs
    tree.runtimes["INT"].machine("INT::Psu").overcurrent = True  # the hardware trips
    # the commanded transition happened, so the command succeeds; the rule takes over
    assert await start == "ramping"
    await psu.wait_for("fault", timeout=2)
    assert time.monotonic() - t0 < 1.5
    machine = tree.runtimes["INT"].machine("INT::Psu")
    assert machine.ramp_steps < 30
    if blocking:  # fsm_sleep() let the readings through
        assert machine.reads_during_ramp > 0


async def test_interrupting_event_does_not_wait_in_line(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Psu, hb_interval=0.1)
    psu = await tree.get("INT::Psu")
    await psu.params.blocking.set(True)
    start = asyncio.create_task(psu.send("start", timeout=10))
    await eventually(lambda: psu.state == "ramping")
    t0 = time.monotonic()
    assert await psu.send("stop") == "off"
    assert time.monotonic() - t0 < 0.5
    with pytest.raises(CommandInterrupted, match="'stop'"):
        await start
    host = tree.runtimes["INT"].host("INT::Psu")
    await eventually(lambda: not host._thread_busy, timeout=1)


async def test_ordinary_commands_still_wait(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Psu, hb_interval=0.1)
    psu = await tree.get("INT::Psu")
    start = asyncio.create_task(psu.send("start", timeout=10))
    await eventually(lambda: psu.state == "ramping")
    t0 = time.monotonic()
    assert await psu.send("done", timeout=10) == "on"  # not interrupting: runs afterwards
    assert time.monotonic() - t0 > 2.0
    assert await start == "ramping"


async def test_interrupting_event_not_allowed_now_waits(tree_factory: TreeFactory) -> None:
    class Slow(DistributedStateMachine, domain="INT"):
        idle = State(initial=True)
        configuring = State()
        ready = State()
        configure = idle.to(configuring)
        finish = configuring.to(ready)
        halt = (ready.to(idle)).interrupts()

        async def after_configure(self) -> None:
            await asyncio.sleep(0.5)

    tree = await tree_factory(Slow, hb_interval=0.1)
    m = await tree.get("INT::Slow")
    configure = asyncio.create_task(m.send("configure"))
    await eventually(lambda: m.state == "configuring")
    with pytest.raises(TransitionNotAllowed):  # waited, then ran in `configuring`
        await m.send("halt")
    assert await configure == "configuring"


async def test_rule_from_source_interrupts_before_target(tree_factory: TreeFactory) -> None:
    class Interlocked(DistributedStateMachine, domain="INT"):
        off = State(initial=True)
        on = State()
        locked = State()
        switch_on = off.to(on)
        switch_off = on.to(off)
        unlock = locked.to(off)
        interlock = Monitored(bool, every=0.02)
        lock = off.to(locked).when(interlock.equals(True))

        def __init__(self) -> None:
            self.finished = False
            self.door_open = False
            super().__init__()

        def read_interlock(self) -> bool:
            return self.door_open

        async def on_switch_on(self) -> None:  # transition content: still in `off`
            await asyncio.sleep(2.0)
            self.finished = True

    tree = await tree_factory(Interlocked, hb_interval=0.1)
    m = await tree.get("INT::Interlocked")
    switch_on = asyncio.create_task(m.send("switch_on", timeout=10))
    await asyncio.sleep(0.2)
    tree.runtimes["INT"].machine("INT::Interlocked").door_open = True
    with pytest.raises(CommandInterrupted, match="rule 'lock'"):
        await switch_on
    await m.wait_for("locked", timeout=1)
    assert not tree.runtimes["INT"].machine("INT::Interlocked").finished


async def test_rule_with_interrupt_false_waits(tree_factory: TreeFactory) -> None:
    class Patient(DistributedStateMachine, domain="INT"):
        off = State(initial=True)
        busy = State()
        done = State()
        go = off.to(busy)
        reset = done.to(off)
        flag = Setting(bool, default=False)
        finish = busy.to(done).when(flag.equals(True), interrupt=False)

        def __init__(self) -> None:
            self.finished = False
            super().__init__()

        async def after_go(self) -> None:
            await asyncio.sleep(0.6)
            self.finished = True

    tree = await tree_factory(Patient, hb_interval=0.1)
    m = await tree.get("INT::Patient")
    await m.params.flag.set(True)
    assert await m.send("go") == "busy"  # the reply comes once after_go is done
    await m.wait_for("done", timeout=1)
    assert tree.runtimes["INT"].machine("INT::Patient").finished


async def test_abort(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Psu, hb_interval=0.1)
    psu = await tree.get("INT::Psu")
    assert await psu.abort() is False  # nothing to interrupt
    start = asyncio.create_task(psu.send("start", timeout=10))
    await eventually(lambda: psu.state == "ramping")
    queued = asyncio.create_task(psu.send("done", timeout=10))
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    assert await psu.abort() is True
    assert time.monotonic() - t0 < 0.5
    with pytest.raises(CommandInterrupted, match="abort"):
        await start
    with pytest.raises(CommandInterrupted, match="before it ran"):
        await queued
    assert psu.state == "ramping"  # abort stops the work; it does not change state
    assert await psu.send("stop") == "off"


async def test_rule_cascades_are_not_interrupted(tree_factory: TreeFactory) -> None:
    class Protective(DistributedStateMachine, domain="INT"):
        on = State(initial=True)
        fault = State()
        off = State()
        stop = (on.to(off) | fault.to(off)).interrupts()
        restart = off.to(on)
        alarm = Setting(bool, default=False)
        trip = on.to(fault).when(alarm.equals(True))

        def __init__(self) -> None:
            self.safe = False
            super().__init__()

        async def on_trip(self) -> None:  # the protective action
            await asyncio.sleep(0.5)
            self.safe = True

    tree = await tree_factory(Protective, hb_interval=0.1)
    m = await tree.get("INT::Protective")
    await m.params.alarm.set(True)
    await asyncio.sleep(0.1)
    assert await m.send("stop") == "off"  # waited for the trip to complete
    assert tree.runtimes["INT"].machine("INT::Protective").safe
    assert await m.abort() is False


async def test_only_the_owner_can_interrupt(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Psu, hb_interval=0.1, user="alice")
    psu = await tree.get("INT::Psu")
    await tree.take("INT::Psu")
    start = asyncio.create_task(psu.send("start", timeout=10))
    await eventually(lambda: psu.state == "ramping")
    bob = MachineHandle(psu.remote, "bob", lambda: "bob")
    with pytest.raises(NotOwner):
        await bob.send("stop")
    with pytest.raises(NotOwner):
        await bob.abort()
    assert psu.state == "ramping"
    assert await psu.send("stop") == "off"
    with pytest.raises(CommandInterrupted):
        await start


@pytest.mark.nats
async def test_interrupt_over_nats(nats_server: object) -> None:
    url = nats_server.url  # type: ignore[attr-defined]
    from labfsm.transport.nats import NatsTransport

    runtime = DomainRuntime(NatsTransport(url), [Psu], hb_interval=0.1)
    await runtime.start()
    try:
        async with Tree.connect(url, hb_interval=0.1) as tree:
            psu = await tree.get("INT::Psu")
            start = asyncio.create_task(psu.send("start", timeout=10))
            await eventually(lambda: psu.state == "ramping")
            assert await psu.send("stop") == "off"
            with pytest.raises(CommandInterrupted):
                await start
            start = asyncio.create_task(psu.send("start", timeout=10))
            await eventually(lambda: psu.state == "ramping")
            assert await psu.abort() is True
            with pytest.raises(CommandInterrupted):
                await start
    finally:
        await runtime.stop()


def test_worker_thread_runs_queued_calls_inside_a_wait() -> None:
    from labfsm.worker import WorkerThread

    worker = WorkerThread("test-worker")
    order: list[str] = []
    stop = threading.Event()

    def long_call() -> str:
        order.append("long: start")
        time.sleep(0.05)  # busy, not waiting: a read submitted now is queued...
        worker.wait(0.2)  # ...and runs here, inside the wait
        order.append("long: end")
        interrupted = worker.wait(5.0, stop)
        return "interrupted" if interrupted else "timed out"

    long = worker.submit(long_call)
    time.sleep(0.01)
    read = worker.submit(lambda: order.append("read") or 42)
    assert read.result(timeout=1) == 42
    assert order == ["long: start", "read"]
    time.sleep(0.25)
    stop.set()
    worker.wake()
    assert long.result(timeout=1) == "interrupted"
    assert order == ["long: start", "read", "long: end"]
    worker.shutdown()
