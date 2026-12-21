"""Large parameter values: size limits, snapshots that always fit, and keeping the event loop
free. The distributed tests run on the in-memory bus and on a real nats-server."""

from __future__ import annotations

import asyncio
import random
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass

import msgpack
import pytest
from statemachine import State

from labfsm import (
    DistributedStateMachine,
    DomainRuntime,
    Monitored,
    PayloadTooLarge,
    Setting,
    Tree,
)
from labfsm.messages import pack_value
from labfsm.transport.memory import MemoryBus

from .conftest import NatsServer
from .helpers import eventually

HB = 0.2


class Cam(DistributedStateMachine, domain="CAM"):
    """A camera whose frame size is a Setting (a simulation knob)."""

    idle = State(initial=True)
    busy = State()
    go = idle.to(busy)
    back = busy.to(idle)

    size = Setting(int, default=10, range=(1, 2000))
    frame = Monitored(list[list[float]], every=0.05)
    hits = Monitored(int, every=None, default=0)
    lut = Setting(list[float], default=[])

    def read_frame(self) -> list[list[float]]:
        n = int(self.size)
        return [[float(i * n + j) for j in range(n)] for i in range(n)]

    def on_go(self) -> None:  # sync: runs in the worker thread when hosted
        self.thread = threading.current_thread().name
        self.hits = (self.hits or 0) + 1


class Wide(DistributedStateMachine, domain="WIDE"):
    """Three ~400 kB parameters: each fits on the bus, together they do not."""

    idle = State(initial=True)
    busy = State()
    go = idle.to(busy)
    back = busy.to(idle)

    a = Monitored(list[float], every=None)
    b = Monitored(list[float], every=None)
    c = Monitored(list[float], every=None)
    small = Monitored(float, every=None, default=1.5)


@dataclass
class Env:
    """A runtime hosting machines, and a way to make fresh clients."""

    runtime: DomainRuntime
    kind: str
    url: str | None = None
    bus: MemoryBus | None = None

    def client(self) -> Tree:
        if self.bus is not None:
            return Tree(self.bus.transport(), hb_interval=HB)
        assert self.url is not None
        return Tree.connect(self.url, hb_interval=HB)


@pytest.fixture(params=["memory", pytest.param("nats", marks=pytest.mark.nats)])
async def env(request: pytest.FixtureRequest) -> AsyncIterator[Env]:
    if request.param == "memory":
        bus = MemoryBus()
        runtime = DomainRuntime(bus.transport(), [Cam, Wide], hb_interval=HB)
        e = Env(runtime, "memory", bus=bus)
    else:
        server: NatsServer = request.getfixturevalue("fresh_nats_server")
        from labfsm.transport.nats import NatsTransport

        runtime = DomainRuntime(NatsTransport(server.url), [Cam, Wide], hb_interval=HB)
        e = Env(runtime, "nats", url=server.url)
    await runtime.start()
    try:
        yield e
    finally:
        await runtime.stop()


async def test_oversized_value_is_an_error_not_a_dead_machine(env: Env) -> None:
    async with env.client() as tree:
        cam = await tree.get("CAM::Cam")
        await cam.wait_param("frame", lambda v: len(v) == 10)
        await cam.params.size.set(500)  # 500 x 500 floats: 2.25 MB > 1 MB
        await eventually(lambda: cam.params.frame.quality == "error", timeout=5)
        assert "too large" in (cam.params.frame.error or "")
        assert cam.state == "idle"
        # the machine still works, and its state changes still propagate
        assert await cam.send("go") == "busy"
        await cam.wait_for("busy")
        host = env.runtime.hosts["CAM::Cam"]
        assert len(host.machine.frame) == 500  # type: ignore[union-attr]  # kept locally
    # a client that connects now (the case that used to show DEAD forever) syncs at once
    async with env.client() as late:
        cam2 = await late.get("CAM::Cam")
        assert cam2.state == "busy"
        assert cam2.params.frame.quality == "error"
        for _ in range(int(4 * HB / 0.05)):
            assert cam2.state == "busy"
            await asyncio.sleep(0.05)
        # reported once, not on every poll
        warnings = [r for r in host.local_log if "too large" in r.message]
        assert len(warnings) == 1
        # small again: the value comes back
        await cam2.params.size.set(20)
        await cam2.wait_param("frame", lambda v: len(v) == 20)
        assert cam2.params.frame.quality == "ok"


async def test_snapshot_fits_and_omitted_values_are_fetched(env: Env) -> None:
    host = env.runtime.hosts["WIDE::Wide"]
    machine = host.machine
    for name in "abc":
        setattr(machine, name, [random.random() for _ in range(45_000)])  # ~405 kB each
    await asyncio.sleep(0.2)
    snap = host.snapshot()
    assert sum(p.omitted for p in snap.params.values()) >= 1  # it had to trim
    assert len(msgpack.packb(snap.model_dump(mode="python"))) <= host.max_payload
    async with env.client() as tree:
        wide = await tree.get("WIDE::Wide")
        assert wide.state == "idle"  # synchronised, never DEAD
        assert wide.params.small.value == 1.5
        for name in "abc":
            await wide.wait_param(name, lambda v: len(v) == 45_000)
            assert wide.params[name].value == getattr(machine, name)
        assert await wide.send("go") == "busy"


async def test_too_large_commands_fail_at_the_caller(env: Env) -> None:
    async with env.client() as tree:
        cam = await tree.get("CAM::Cam")
        with pytest.raises(PayloadTooLarge):
            await cam.params.lut.set([0.5] * 200_000)  # 1.8 MB
        with pytest.raises(PayloadTooLarge):
            await cam.send("go", blob="x" * 2_000_000)
        assert cam.state == "idle"
        assert await cam.send("go") == "busy"


async def test_parameters_set_from_worker_threads(env: Env) -> None:
    async with env.client() as tree:
        cam = await tree.get("CAM::Cam")
        await cam.send("go")
        await cam.wait_param("hits", lambda v: v == 1)
        machine = env.runtime.hosts["CAM::Cam"].machine
        assert machine.thread.startswith("fsm-Cam")  # type: ignore[union-attr]


async def test_large_values_keep_the_event_loop_free() -> None:
    """A 1000 x 1000 matrix polled every 0.1 s never stalls the loop for long (before the
    fix: ~150 ms per poll)."""

    class Big(DistributedStateMachine, domain="BIG"):
        idle = State(initial=True)
        busy = State()
        go = idle.to(busy)
        back = busy.to(idle)
        frame = Monitored(list[list[float]], every=0.1)

        def read_frame(self) -> list[list[float]]:
            return [[random.random() for _ in range(1000)] for _ in range(1000)]

    async with Tree.local(Big, hb_interval=HB, max_payload=64 * 2**20) as tree:
        big = await tree.get("BIG::Big")
        await big.wait_param("frame", lambda v: len(v) == 1000, timeout=10)
        loop = asyncio.get_running_loop()
        worst, end = 0.0, loop.time() + 2.0
        while loop.time() < end:
            t = loop.time()
            await asyncio.sleep(0.002)
            worst = max(worst, loop.time() - t - 0.002)
        assert worst < 0.1, f"event loop stalled for {worst * 1000:.0f} ms"
        assert tree.host("BIG::Big").machine.__dict__["_fsm_params"]["frame"].packed_only  # type: ignore[union-attr]


async def test_large_setting_round_trip() -> None:
    async with Tree.local(Cam, hb_interval=HB, max_payload=4 * 2**20) as tree:
        cam = await tree.get("CAM::Cam")
        lut = [i / 7 for i in range(100_000)]  # 0.9 MB: large, but fits
        assert await cam.params.lut.set(lut) is None  # large values are not echoed back
        await cam.wait_param("lut", lambda v: len(v) == 100_000)
        assert cam.params.lut.value == lut
        assert tree.machine("CAM::Cam").lut == lut  # decoded on access


def test_chunked_encoding_is_byte_identical() -> None:
    rows = [[random.random() for _ in range(300)] for _ in range(700)]
    flat = [random.random() for _ in range(50_000)]
    mixed = [{"k": i} for i in range(5000)]
    for value in (rows, flat, mixed, [], [1.0], tuple(flat)):
        assert pack_value(value) == msgpack.packb(value, use_bin_type=True)
    param = Cam.fsm_params["frame"]
    assert param.coerce_pack(rows) == msgpack.packb(rows, use_bin_type=True)
    ints = [[1, 2, 3]] * 2000
    assert param.coerce_pack(ints) == msgpack.packb([[1.0, 2.0, 3.0]] * 2000)
