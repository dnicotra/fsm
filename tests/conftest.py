"""Shared fixtures: a nats-server binary fixture and transport factories."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path

import pytest

from labfsm import Tree
from labfsm.transport.base import Transport
from labfsm.transport.memory import MemoryBus

pytest_plugins = ["labfsm.testing"]

ROOT = Path(__file__).resolve().parent.parent
LAB_DIR = ROOT / "examples" / "lab"
LAB_FILE = LAB_DIR / "lab.py"
if str(LAB_DIR) not in sys.path:
    sys.path.insert(0, str(LAB_DIR))


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--slow",
        action="store_true",
        help="also run the tests marked slow (the chaos test); CI does",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip tests marked ``slow`` unless ``--slow`` is given or their file is named on the
    command line (``pytest tests/test_chaos.py`` still runs it)."""
    if config.getoption("--slow"):
        return
    named = {Path(arg.split("::", 1)[0]).resolve() for arg in config.args}
    skip = pytest.mark.skip(reason="slow: run with --slow, or name its file")
    for item in items:
        if "slow" in item.keywords and item.path.resolve() not in named:
            item.add_marker(skip)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def nats_binary() -> str | None:
    """Path of a nats-server binary (``$NATS_SERVER_BIN`` or ``PATH``), if any."""
    return os.environ.get("NATS_SERVER_BIN") or shutil.which("nats-server")


class NatsServer:
    """A throwaway nats-server with JetStream, for tests."""

    def __init__(self, binary: str) -> None:
        self.binary = binary
        self.port = _free_port()
        self.store = tempfile.mkdtemp(prefix="fsm-nats-")
        self.proc: subprocess.Popen[bytes] | None = None

    @property
    def url(self) -> str:
        return f"nats://127.0.0.1:{self.port}"

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [self.binary, "-js", "-a", "127.0.0.1", "-p", str(self.port), "-sd", self.store],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("nats-server did not start")

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(5)
            self.proc = None

    def cleanup(self) -> None:
        self.stop()
        shutil.rmtree(self.store, ignore_errors=True)


@pytest.fixture(scope="session")
def nats_server() -> Iterator[NatsServer]:
    """A nats-server for the whole session; skips the test when the binary is missing."""
    binary = nats_binary()
    if binary is None:
        pytest.skip(
            "nats-server not found: install it (https://github.com/nats-io/nats-server/releases)"
            " or set NATS_SERVER_BIN to run the NATS tests"
        )
    server = NatsServer(binary)
    server.start()
    yield server
    server.cleanup()


TransportFactory = Callable[[], Awaitable[Transport]]


@pytest.fixture(params=["memory", pytest.param("nats", marks=pytest.mark.nats)])
async def transport_factory(request: pytest.FixtureRequest) -> AsyncIterator[TransportFactory]:
    """Factory of connected transports that all talk to the same bus/server."""
    made: list[Transport] = []
    if request.param == "memory":
        bus = MemoryBus()

        async def make() -> Transport:
            t = bus.transport()
            await t.connect()
            made.append(t)
            return t
    else:
        server: NatsServer = request.getfixturevalue("nats_server")
        from labfsm.transport.nats import NatsTransport

        bucket = f"fsm_test_{len(request.node.name) % 997}_{int(time.time() * 1000) % 10**8}"

        async def make() -> Transport:
            t = NatsTransport(server.url, bucket=bucket)
            await t.connect()
            made.append(t)
            return t

    yield make
    for t in made:
        await t.close()


# -- the example lab on every transport -----------------------------------------------------


class LabEnv:
    """The example lab, either in-process or split across OS processes over NATS."""

    tree: Tree
    dead_after: float

    async def kill(self, domain: str) -> None:
        """Crash the process (runtime) hosting ``domain``."""
        raise NotImplementedError

    async def revive(self, domain: str) -> None:
        """Restart it."""
        raise NotImplementedError

    async def close(self) -> None:
        """Tear everything down."""
        raise NotImplementedError


class MemoryLab(LabEnv):
    def __init__(self, hb: float) -> None:
        import lab

        self.tree = Tree.local(*lab.MACHINES, hb_interval=hb)
        self.dead_after = 3 * hb

    async def kill(self, domain: str) -> None:
        await self.tree.kill(domain)

    async def revive(self, domain: str) -> None:
        await self.tree.revive(domain)

    async def close(self) -> None:
        await self.tree.close()


class NatsLab(LabEnv):
    """The lab split across three OS processes talking over a real nats-server."""

    GROUPS = {"p1": ["PSU", "DAQ"], "p2": ["TEMP"], "p3": ["HV", "LAB"]}

    def __init__(self, server: NatsServer, hb: float) -> None:
        self.server = server
        self.hb = hb
        self.dead_after = 3 * hb
        self.procs: dict[str, subprocess.Popen[bytes]] = {}
        self.tree = Tree.connect(server.url, hb_interval=hb)

    def _spawn(self, group: str) -> None:
        cmd = [
            sys.executable,
            "-m",
            "labfsm.cli",
            "run",
            str(LAB_FILE),
            "--bus",
            self.server.url,
            "--hb-interval",
            str(self.hb),
            "--log-level",
            "WARNING",
        ]
        for d in self.GROUPS[group]:
            cmd += ["--domain", d]
        self.procs[group] = subprocess.Popen(
            cmd, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    async def start(self, names: list[str]) -> None:
        for group in self.GROUPS:
            self._spawn(group)
        await self.tree.start()
        await self.wait_alive(names)

    async def wait_alive(self, names: list[str], timeout: float = 20.0) -> None:
        import asyncio

        for name in names:
            handle = await self.tree.get(name)
            deadline = asyncio.get_running_loop().time() + timeout
            while handle.state in ("DEAD", "UNKNOWN"):
                if asyncio.get_running_loop().time() > deadline:
                    raise TimeoutError(f"{name} never came up")
                await asyncio.sleep(0.05)
        # A process that started before another one saw it DEAD (no responders) and only
        # resynchronises on its next heartbeat: give every process a few heartbeats.
        await asyncio.sleep(3 * self.hb)

    def _group_of(self, domain: str) -> str:
        return next(g for g, ds in self.GROUPS.items() if domain in ds)

    async def kill(self, domain: str) -> None:
        proc = self.procs[self._group_of(domain)]
        proc.kill()
        proc.wait(5)

    async def revive(self, domain: str) -> None:
        self._spawn(self._group_of(domain))

    async def close(self) -> None:
        await self.tree.close()
        for proc in self.procs.values():
            if proc.poll() is None:
                proc.terminate()
        for proc in self.procs.values():
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.fixture
def fresh_nats_server() -> Iterator[NatsServer]:
    """A nats-server for one test (clean subjects and KV)."""
    binary = nats_binary()
    if binary is None:
        pytest.skip("nats-server not found (set NATS_SERVER_BIN)")
    server = NatsServer(binary)
    server.start()
    yield server
    server.cleanup()


LAB_MACHINES = [
    "LAB::Measurement",
    "PSU::PowerSupply",
    "TEMP::Chiller",
    "DAQ::Digitizer",
    "HV::ch00",
    "HV::ch01",
    "HV::ch02",
    "HV::ch03",
]


@pytest.fixture(params=["memory", pytest.param("nats", marks=pytest.mark.nats)])
async def lab_env(request: pytest.FixtureRequest) -> AsyncIterator[LabEnv]:
    """The example lab, parametrised over transports (memory: one process; nats: three
    OS processes)."""
    env: LabEnv
    if request.param == "memory":
        env = MemoryLab(hb=0.2)
        await env.tree.start()
    else:
        server = request.getfixturevalue("fresh_nats_server")
        env = NatsLab(server, hb=0.25)
        await env.start(LAB_MACHINES)
    try:
        yield env
    finally:
        await env.close()
