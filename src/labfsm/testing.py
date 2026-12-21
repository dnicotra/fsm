"""Testing helpers: pytest fixtures and fake instruments.

Enable the fixtures in a project's ``conftest.py``::

    pytest_plugins = ["labfsm.testing"]

Fixtures:

* ``fsm_registry`` (autouse): a fresh machine registry for every test.
* ``tree_factory``: ``tree = await tree_factory(A, B, hb_interval=0.1)`` builds and starts
  a local tree, closed at teardown.
* ``tree``: a started local tree of the machines named by ``@pytest.mark.machines(A, B)``.

A local tree supports fault injection: ``await tree.kill("PSU")`` (process crash),
``await tree.revive("PSU")``, ``await tree.disconnect("PSU")`` / ``tree.reconnect`` (network
drop) and ``await tree.settle()`` (wait for quiescence).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

import pytest

from .machine import DistributedStateMachine, MachineSpec, registry
from .sim import FakeInstrument, InstrumentError
from .tree import Tree

__all__ = ["FakeInstrument", "InstrumentError", "TreeFactory"]


TreeFactory = Callable[..., Awaitable[Tree]]


@pytest.fixture(autouse=True)
def fsm_registry() -> Iterator[Any]:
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
    (keyword arguments of the marker go to ``Tree.local``).

    Args:
        request: pytest's request (to read the marker).
        tree_factory: The :func:`tree_factory` fixture.
    """
    marker = request.node.get_closest_marker("machines")
    if marker is None:
        raise pytest.UsageError("the 'tree' fixture needs @pytest.mark.machines(...)")
    return await tree_factory(*marker.args, **marker.kwargs)


def pytest_configure(config: pytest.Config) -> None:
    """Register the ``machines`` marker.

    Args:
        config: pytest's configuration.
    """
    config.addinivalue_line(
        "markers", "machines(*classes, **tree_kwargs): machines of the tree fixture"
    )
