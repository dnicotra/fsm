"""Small asyncio helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable


async def wait_first(*awaitables: Awaitable[object]) -> None:
    """Wait until any of ``awaitables`` finishes, then cancel the others."""
    tasks = [asyncio.ensure_future(a) for a in awaitables]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
