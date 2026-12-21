"""Runtime behaviour: thread pool, ordering, commands, liveness basics."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from statemachine import State

from labfsm import (
    CommandTimeout,
    DistributedStateMachine,
    MachineDead,
    Monitored,
    RemoteError,
    Tree,
    UnknownMachine,
)
from labfsm.testing import TreeFactory

from .helpers import eventually


class Slow(DistributedStateMachine, domain="SLOW"):
    """A machine with a reader that blocks for a long time (like a hung GPIB call)."""

    idle = State(initial=True)
    busy = State()
    go = idle.to(busy)
    back = busy.to(idle)
    value = Monitored(float, every=0.01)

    def __init__(self) -> None:
        self.threads: set[str] = set()
        super().__init__()

    def read_value(self) -> float:
        self.threads.add(threading.current_thread().name)
        time.sleep(1.0)
        return 1.0

    def on_go(self) -> None:
        self.threads.add(threading.current_thread().name)


class Fast(DistributedStateMachine, domain="FAST"):
    idle = State(initial=True)
    busy = State()
    go = idle.to(busy)
    back = busy.to(idle)
    ticks = Monitored(int, every=0.01)

    def __init__(self) -> None:
        self.n = 0
        self.order: list[int] = []
        super().__init__()

    def read_ticks(self) -> int:
        self.n += 1
        return self.n

    async def on_go(self, i: int = 0) -> None:
        self.order.append(i)

    async def on_back(self, i: int = 0) -> None:
        await asyncio.sleep(0.001 * (i % 3))
        self.order.append(i)


async def test_blocking_reader_does_not_stall_other_machines(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Slow, Fast, hb_interval=0.1, debug=True)
    fast = await tree.get("FAST::Fast")
    slow_machine = tree.machine("SLOW::Slow")
    await asyncio.sleep(0.05)  # the slow reader is now blocking its thread
    t0 = time.perf_counter()
    for _ in range(10):
        await fast.send("go")
        await fast.send("back")
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5, f"20 commands took {elapsed:.3f} s while a reader blocked"
    ticks = fast.params.ticks.value
    await asyncio.sleep(0.3)
    assert fast.params.ticks.value > ticks + 5  # polling of the other machine continued
    # the loop itself never stalled: a 50 ms sleep takes ~50 ms
    t0 = time.perf_counter()
    await asyncio.sleep(0.05)
    assert time.perf_counter() - t0 < 0.09
    # sync callbacks and readers run in the machine's own worker thread
    slow = await tree.get("SLOW::Slow")
    await slow.send("go", timeout=5)
    assert all(name.startswith("fsm-Slow") for name in slow_machine.threads)  # type: ignore[attr-defined]


async def test_commands_are_processed_in_order(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Fast, hb_interval=0.1)
    fast = await tree.get("FAST::Fast")

    async def pair(i: int) -> None:
        await fast.send("go", i=i)
        await fast.send("back", i=i)

    # Fire commands without awaiting each one: the owner side must keep arrival order.
    tasks = []
    for i in range(20):
        tasks.append(asyncio.ensure_future(fast.send("go" if i % 2 == 0 else "back", i=i)))
        await asyncio.sleep(0)
    await asyncio.gather(*tasks)
    assert tree.machine("FAST::Fast").order == list(range(20))  # type: ignore[attr-defined]


async def test_callback_errors_and_timeouts(tree_factory: TreeFactory) -> None:
    class Grumpy(DistributedStateMachine, domain="G"):
        a = State(initial=True)
        b = State()
        explode = a.to(b)
        wait = a.to(b)
        back = b.to(a)

        def on_explode(self) -> None:
            raise RuntimeError("driver exploded")

        async def on_wait(self) -> None:
            await asyncio.sleep(0.5)

    tree = await tree_factory(Grumpy, hb_interval=0.1)
    g = await tree.get("G::Grumpy")
    with pytest.raises(RemoteError, match="driver exploded") as info:
        await g.send("explode")
    assert info.value.error_type == "RuntimeError"
    assert g.state == "a"
    with pytest.raises(CommandTimeout):
        await g.send("wait", timeout=0.1)
    assert g.state != "DEAD"  # a slow command is not a dead machine
    await g.wait_for("b")


async def test_unknown_and_dead_machines(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Fast, hb_interval=0.1)
    with pytest.raises(UnknownMachine):
        await tree.get("FAST::Nope")
    fast = await tree.get("FAST::Fast")
    await tree.kill("FAST")
    await fast.wait_for("DEAD", timeout=1)
    assert fast.params.ticks.quality == "stale"
    with pytest.raises(MachineDead):
        await fast.send("go")
    await tree.revive("FAST")
    await fast.wait_for("idle", timeout=2)
    assert await fast.send("go") == "busy"


async def test_tree_context_manager_and_names() -> None:
    async with Tree.local(Fast, hb_interval=0.05) as tree:
        assert "FAST::Fast" in await tree.names()
        fast = await tree.get("FAST::Fast")
        await eventually(lambda: fast.params.ticks.value is not None)


async def test_decorated_callbacks_run_when_hosted(tree_factory: TreeFactory) -> None:
    """Callbacks attached with ``@event.on`` are called as they were attached (they used
    to fail with "missing 1 required positional argument: 'self'" once hosted)."""

    class Decorated(DistributedStateMachine, domain="DECO"):
        a = State(initial=True)
        b = State()
        go = a.to(b)
        back = b.to(a)

        def __init__(self) -> None:
            self.calls: list[str] = []
            super().__init__()

        @go.on
        def sync_deco(self) -> None:
            self.calls.append(f"sync in {threading.current_thread().name}")

        @back.on
        async def async_deco(self) -> None:
            await asyncio.sleep(0)
            self.calls.append("async")

        def on_go(self) -> None:  # by name: offloaded to the worker thread
            self.calls.append(f"named in {threading.current_thread().name}")

    tree = await tree_factory(Decorated, hb_interval=0.1)
    m = await tree.get("DECO::Decorated")
    assert await m.send("go") == "b"
    assert await m.send("back") == "a"
    calls = tree.machine("DECO::Decorated").calls
    assert calls[-1] == "async"
    assert any(c.startswith("named in fsm-") for c in calls)
    # decorated sync callbacks are not offloaded (decision D7): they run on the loop
    assert "sync in MainThread" in calls
