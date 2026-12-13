"""Testing helpers: pytest fixtures and fake instruments.

Enable the fixtures in a project's ``conftest.py``::

    pytest_plugins = ["statemachine_dist.testing"]

Fixtures:

* ``smd_registry`` (autouse): a fresh machine registry for every test.
* ``tree_factory``: ``tree = await tree_factory(A, B, hb_interval=0.1)`` builds and starts
  a local tree, closed at teardown.
* ``tree``: a started local tree of the machines named by ``@pytest.mark.machines(A, B)``.

A local tree supports fault injection: ``await tree.kill("PSU")`` (process crash),
``await tree.revive("PSU")``, ``await tree.disconnect("PSU")`` / ``tree.reconnect`` (network
drop) and ``await tree.settle()`` (wait for quiescence).
"""

from __future__ import annotations

import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

import pytest

from .machine import DistributedStateMachine, MachineSpec, registry
from .tree import Tree

__all__ = ["FakeInstrument", "InstrumentError", "TreeFactory"]


class InstrumentError(IOError):
    """Raised by a :class:`FakeInstrument` when a fault is injected."""


class FakeInstrument:
    """A thread-safe, SCPI-flavoured simulated instrument.

    ``write("VOLT 5")`` stores register ``VOLT``; ``query("VOLT?")`` returns it as text.
    Subclasses add physics by overriding :meth:`compute` (called for unknown queries).
    Every call sleeps ``latency`` seconds (blocking, like a real driver), and faults can be
    injected with :meth:`fail` / :meth:`heal`.
    """

    def __init__(self, latency: float = 0.0, **registers: Any) -> None:
        self.latency = latency
        self.registers: dict[str, Any] = {k.upper(): v for k, v in registers.items()}
        self.log: list[str] = []
        self._lock = threading.Lock()
        self._fail: str | None = None
        self.connected = True

    def fail(self, message: str = "instrument not responding") -> None:
        """Make every following call raise :class:`InstrumentError`."""
        self._fail = message

    def heal(self) -> None:
        """Stop failing."""
        self._fail = None

    def _io(self, line: str) -> None:
        if self.latency:
            time.sleep(self.latency)
        if self._fail is not None or not self.connected:
            raise InstrumentError(self._fail or "disconnected")
        self.log.append(line)

    def write(self, line: str) -> None:
        """``"KEY value"`` stores ``value`` (converted to float when possible)."""
        with self._lock:
            self._io(line)
            key, _, raw = line.partition(" ")
            self.registers[key.upper()] = _parse(raw.strip())

    def query(self, line: str) -> str:
        """``"KEY?"`` returns the register (or :meth:`compute`'s answer) as text."""
        with self._lock:
            self._io(line)
            key = line.strip().rstrip("?").upper()
            if key in self.registers:
                return str(self.registers[key])
            return str(self.compute(key))

    def compute(self, key: str) -> Any:
        """Answer queries for derived quantities; override in subclasses."""
        raise InstrumentError(f"unknown query {key}?")

    def get(self, key: str, default: Any = None) -> Any:
        """Read a register directly (no latency, no faults)."""
        with self._lock:
            return self.registers.get(key.upper(), default)

    def set(self, key: str, value: Any) -> None:
        """Set a register directly (no latency, no faults)."""
        with self._lock:
            self.registers[key.upper()] = value

    def reconnect(self) -> None:
        """Simulate re-opening the connection."""
        self.connected = True
        self._fail = None


def _parse(raw: str) -> Any:
    try:
        return float(raw)
    except ValueError:
        return raw


TreeFactory = Callable[..., Awaitable[Tree]]


@pytest.fixture(autouse=True)
def smd_registry() -> Iterator[Any]:
    """A fresh registry for every test (restored afterwards)."""
    saved = registry.save()
    yield registry
    registry.restore(saved)


@pytest.fixture
async def tree_factory() -> AsyncIterator[TreeFactory]:
    """Build started local trees; all are closed at teardown."""
    made: list[Tree] = []

    async def make(*machines: MachineSpec | type[DistributedStateMachine], **kw: Any) -> Tree:
        tree = Tree.local(*machines, **kw)
        made.append(tree)
        await tree.start()
        return tree

    yield make
    for t in made:
        await t.close()


@pytest.fixture
async def tree(request: pytest.FixtureRequest, tree_factory: TreeFactory) -> Tree:
    """A started local tree of the machines given by ``@pytest.mark.machines(...)``
    (keyword arguments of the marker go to ``Tree.local``)."""
    marker = request.node.get_closest_marker("machines")
    if marker is None:
        raise pytest.UsageError("the 'tree' fixture needs @pytest.mark.machines(...)")
    return await tree_factory(*marker.args, **marker.kwargs)


def pytest_configure(config: pytest.Config) -> None:
    """Register the ``machines`` marker."""
    config.addinivalue_line(
        "markers", "machines(*classes, **tree_kwargs): machines of the tree fixture"
    )
