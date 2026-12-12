"""Cleanup callbacks that must run inside a test's event loop (closing database connections)."""

from collections.abc import Awaitable, Callable

CLEANUPS: list[Callable[[], Awaitable[object]]] = []


def add_cleanup(callback: Callable[[], Awaitable[object]]) -> None:
    CLEANUPS.append(callback)
