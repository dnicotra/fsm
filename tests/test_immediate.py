"""``Setting(..., immediate=True)``: written at once, even while a command runs."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from statemachine import State

from labfsm import DistributedStateMachine, MachineHandle, NotOwner, Setting, SettingRejected
from labfsm.testing import TreeFactory

from .helpers import eventually


class Ramp(DistributedStateMachine, domain="IMM"):
    """A ramp that reads its rate at every step; ``style`` picks how the callback waits."""

    off = State(initial=True)
    ramping = State()
    on = State()
    ramp_up = off.to(ramping)
    done = ramping.to(on)
    ramp_down = on.to(off) | ramping.to(off)

    rate = Setting(float, range=(1, 100), default=10.0, immediate=True)
    target = Setting(float, range=(0, 1000), default=100.0)  # an ordinary setting
    style = Setting(str, default="async")
    limit = Setting(float, default=5.0, immediate=True, allowed_in=["off"])

    def __init__(self) -> None:
        self.rates_seen: list[float] = []
        self.writes: list[tuple[float, str]] = []
        super().__init__()

    def write_rate(self, value: float) -> None:
        self.writes.append((value, threading.current_thread().name))

    async def after_ramp_up(self) -> None:
        if self.style == "async":
            for _ in range(15):
                self.rates_seen.append(float(self.rate))
                await asyncio.sleep(0.06)
        else:
            await self.run_blocking(self._blocking_ramp)

    def _blocking_ramp(self) -> None:
        for _ in range(15):
            self.rates_seen.append(float(self.rate))
            if self.style == "fsm_sleep":
                self.fsm_sleep(0.06)
            else:
                time.sleep(0.06)


async def start_ramp(tree: object, m: MachineHandle) -> asyncio.Task[str | None]:
    command = asyncio.create_task(m.send("ramp_up", timeout=10))
    await m.wait_for("ramping", timeout=2)
    return command


@pytest.mark.parametrize("style", ["async", "fsm_sleep"])
async def test_written_at_once_and_seen_by_the_running_command(
    tree_factory: TreeFactory, style: str
) -> None:
    tree = await tree_factory(Ramp, hb_interval=0.1)
    m = await tree.get("IMM::Ramp")
    await m.params.style.set(style)
    command = await start_ramp(tree, m)
    await asyncio.sleep(0.2)
    t0 = time.monotonic()
    assert await m.params.rate.set(50) == 50.0
    assert time.monotonic() - t0 < 0.3  # the ramp takes 0.9 s
    assert await command == "ramping"  # not an interruption: the command ran to its end
    machine = tree.machine("IMM::Ramp")
    assert machine.rates_seen[0] == 10.0 and machine.rates_seen[-1] == 50.0
    assert machine.writes[-1][0] == 50.0
    assert machine.writes[-1][1].startswith("fsm-")  # the worker thread, as always


async def test_an_ordinary_setting_still_waits(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Ramp, hb_interval=0.1)
    m = await tree.get("IMM::Ramp")
    command = await start_ramp(tree, m)
    t0 = time.monotonic()
    assert await m.params.target.set(500) == 500.0
    assert time.monotonic() - t0 > 0.6
    assert command.done()


async def test_a_blocking_callback_that_does_not_cooperate_delays_it(
    tree_factory: TreeFactory,
) -> None:
    """With ``time.sleep()`` the worker thread is busy until the callback returns: the
    write is accepted at once but reaches the driver (and returns) only then."""
    tree = await tree_factory(Ramp, hb_interval=0.1)
    m = await tree.get("IMM::Ramp")
    await m.params.style.set("time.sleep")
    command = await start_ramp(tree, m)
    t0 = time.monotonic()
    await m.params.rate.set(50)
    assert time.monotonic() - t0 > 0.6  # came back only once the 0.9 s ramp was over
    await command


async def test_validated_against_the_current_state(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Ramp, hb_interval=0.1)
    m = await tree.get("IMM::Ramp")
    command = await start_ramp(tree, m)
    with pytest.raises(SettingRejected, match="cannot be set in state ramping"):
        await m.params.limit.set(3)
    with pytest.raises(SettingRejected, match="outside range"):
        await m.params.rate.set(500)
    assert not command.done()  # refused at once, too
    await command


async def test_ownership_applies(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Ramp, hb_interval=0.1, user="alice")
    m = await tree.get("IMM::Ramp")
    await tree.take("IMM::Ramp")
    bob = MachineHandle(m.remote, "bob", lambda: "bob")
    with pytest.raises(NotOwner):
        await bob.params.rate.set(20)
    assert await m.params.rate.set(20) == 20.0


async def test_writes_keep_their_order(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Ramp, hb_interval=0.1)
    m = await tree.get("IMM::Ramp")
    await asyncio.gather(*(m.params.rate.set(v) for v in (20, 30, 40)))
    assert [v for v, _ in tree.machine("IMM::Ramp").writes] == [20.0, 30.0, 40.0]
    await eventually(lambda: m.params.rate.value == 40.0)


async def test_the_flag_is_in_the_metadata(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Ramp, hb_interval=0.1)
    m = await tree.get("IMM::Ramp")
    assert m.meta is not None
    flags = {p.name: p.immediate for p in m.meta.params}
    assert flags["rate"] is True and flags["target"] is False
