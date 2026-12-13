"""Shared fixtures: a nats-server binary fixture and transport factories."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

import pytest

from statemachine_dist.transport.base import Transport
from statemachine_dist.transport.memory import MemoryBus

pytest_plugins = ["statemachine_dist.testing"]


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
        self.store = tempfile.mkdtemp(prefix="smd-nats-")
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
        from statemachine_dist.transport.nats import NatsTransport

        bucket = f"smd_test_{len(request.node.name) % 997}_{int(time.time() * 1000) % 10**8}"

        async def make() -> Transport:
            t = NatsTransport(server.url, bucket=bucket)
            await t.connect()
            made.append(t)
            return t

    yield make
    for t in made:
        await t.close()
