"""Lifecycle hooks: ``fsm_resume()`` (start in the hardware's state after a restart) and
``fsm_shutdown()`` (leave the hardware safe on a normal stop)."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from statemachine import State

from labfsm import CommandInterrupted, DistributedStateMachine, DomainRuntime, Tree
from labfsm.testing import TreeFactory
from labfsm.transport.memory import MemoryBus

# The "hardware" outlives the process: a restarted machine finds it as it was left.
HARDWARE: dict[str, object] = {}


class Supply(DistributedStateMachine, domain="LIFE"):
    off = State(initial=True)
    on = State()
    switch_on = off.to(on)
    switch_off = on.to(off)

    def __init__(self) -> None:
        self.entered: list[str] = []
        super().__init__()

    def fsm_resume(self) -> str | None:
        return "on" if HARDWARE.get("output") else None

    def on_enter_off(self) -> None:
        self.entered.append("off")
        HARDWARE["output"] = False

    def on_enter_on(self) -> None:
        self.entered.append("on")
        HARDWARE["output"] = True

    def fsm_shutdown(self) -> None:
        HARDWARE["shutdown_thread"] = threading.current_thread().name
        HARDWARE["output"] = False


@pytest.fixture(autouse=True)
def fresh_hardware() -> None:
    HARDWARE.clear()


async def test_resume_adopts_the_hardware_state_after_a_crash(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Supply, hb_interval=0.1)
    m = await tree.get("LIFE::Supply")
    assert await m.send("switch_on") == "on"
    await tree.kill("LIFE")  # a crash: no fsm_shutdown(), the output stays on
    assert HARDWARE["output"] is True and "shutdown_thread" not in HARDWARE
    await tree.revive("LIFE")
    await m.wait_for("on", timeout=3)
    revived = tree.machine("LIFE::Supply")
    assert revived.entered == []  # adopted, not re-entered: on_enter_on did not run
    assert tree.host("LIFE::Supply").resumed
    assert await m.send("switch_off") == "off"  # and it works as usual afterwards
    assert revived.entered == ["off"]


async def test_default_is_the_initial_state(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Supply, hb_interval=0.1)
    m = await tree.get("LIFE::Supply")
    assert m.state == "off"
    assert tree.machine("LIFE::Supply").entered == ["off"]  # entered, callbacks ran
    assert not tree.host("LIFE::Supply").resumed


@pytest.mark.parametrize("answer", ["boom", "nonexistent"])
async def test_a_failing_resume_falls_back_to_the_initial_state(
    tree_factory: TreeFactory, answer: str
) -> None:
    class Flaky(DistributedStateMachine, domain="LIFE"):
        off = State(initial=True)
        on = State()
        switch_on = off.to(on)
        switch_off = on.to(off)

        def fsm_resume(self) -> str | None:
            if answer == "boom":
                raise OSError("instrument not answering")
            return answer

    tree = await tree_factory(Flaky, hb_interval=0.1)
    assert (await tree.get("LIFE::Flaky")).state == "off"
    log = [r.message for r in tree.host("LIFE::Flaky").local_log]
    assert any("fsm_resume()" in line and "initial state" in line for line in log)


def test_resume_must_be_a_plain_def() -> None:
    class Async(DistributedStateMachine, domain="LIFE"):
        off = State(initial=True)
        on = State()
        go = off.to(on)
        back = on.to(off)

        async def fsm_resume(self) -> str | None:  # type: ignore[override]
            return "on"

    async def start() -> None:
        runtime = DomainRuntime(MemoryBus().transport(), [Async])
        try:
            await runtime.start()
        finally:
            await runtime.stop(graceful=False)

    with pytest.raises(TypeError, match="plain def"):
        asyncio.run(start())


def test_hooks_are_not_called_without_a_runtime() -> None:
    HARDWARE["output"] = True
    plain = Supply()
    assert plain.off.is_active  # a plain StateMachine: initial state, as always


async def test_graceful_stop_interrupts_and_calls_fsm_shutdown() -> None:
    class Slow(Supply):
        async def after_switch_on(self) -> None:
            await asyncio.sleep(10)

    tree = Tree.local(Slow, hb_interval=0.1)
    await tree.start()
    m = await tree.get("LIFE::Slow")
    command = asyncio.create_task(m.send("switch_on", timeout=15))
    await m.wait_for("on", timeout=3)
    t0 = time.monotonic()
    await tree.close()  # graceful
    assert time.monotonic() - t0 < 2
    with pytest.raises(CommandInterrupted, match="shutdown"):
        await command
    assert HARDWARE["output"] is False
    assert str(HARDWARE["shutdown_thread"]).startswith("fsm-")  # in the worker thread


async def test_a_hanging_shutdown_hook_is_abandoned() -> None:
    class Stuck(Supply):
        def fsm_shutdown(self) -> None:
            time.sleep(5)

    runtime = DomainRuntime(MemoryBus().transport(), [Stuck], shutdown_timeout=0.3)
    await runtime.start()
    t0 = time.monotonic()
    await runtime.stop()
    assert time.monotonic() - t0 < 1.5
