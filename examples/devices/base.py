"""A base class for simulated hardware that talks to the runtime both ways."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any


class Device:
    """An effect adapter with a link back to the runtime.

    - ``call`` receives commands. Delivery is at least once, so ``seen`` drops
      a command whose idempotency key was already handled, as real adapters should.
    - ``emit`` sends an event, as hardware input would (a pin changed, a reading arrived).
    - ``later`` sends an event after a delay on the runtime's clock, which is a
      fake clock in tests, so a 20 second motor run takes no time at all.
    """

    def __init__(self) -> None:
        self.runtime: Any = None
        self._keys: set[str] = set()
        self._tasks: dict[asyncio.Task[None], float] = {}
        self._sending = 0
        self.log: list[tuple[float, str]] = []

    # Lifecycle, called by the runtime ---------------------------------------------------------

    async def start(self, runtime: Any) -> None:
        # One device may be registered under several adapter names; start once.
        self.runtime = runtime

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def idle(self) -> bool:
        now = self.runtime.clock.now() if self.runtime else 0.0
        return self._sending == 0 and not any(due <= now for due in self._tasks.values())

    # Helpers ----------------------------------------------------------------------------------

    def seen(self, idempotency_key: str) -> bool:
        if idempotency_key in self._keys:
            return True
        self._keys.add(idempotency_key)
        return False

    def note(self, text: str) -> None:
        self.log.append((self.runtime.clock.now() if self.runtime else 0.0, text))

    async def emit(self, instance_id: str, event: str, payload: Mapping[str, Any] | None = None, *, wait: bool = False):
        self._sending += 1
        try:
            return await self.runtime.send(instance_id, event, payload, wait=wait)
        finally:
            self._sending -= 1

    def later(self, delay: float, instance_id: str, event: str, payload: Mapping[str, Any] | None = None) -> asyncio.Task[None]:
        due = self.runtime.clock.now() + delay

        async def fire() -> None:
            await self.runtime.clock.sleep_until(due)
            await self.emit(instance_id, event, payload)

        task = asyncio.get_running_loop().create_task(fire())
        self._tasks[task] = due
        task.add_done_callback(lambda t: self._tasks.pop(t, None))
        return task

    def every(self, interval: float, tick) -> asyncio.Task[None]:
        """Call ``await tick()`` every ``interval`` seconds of runtime clock until stopped."""

        async def loop() -> None:
            due = self.runtime.clock.now() + interval
            while True:
                self._tasks[task] = due
                await self.runtime.clock.sleep_until(due)
                self._sending += 1
                try:
                    await tick()
                finally:
                    self._sending -= 1
                due += interval

        task = asyncio.get_running_loop().create_task(loop())
        self._tasks[task] = self.runtime.clock.now() + interval
        task.add_done_callback(lambda t: self._tasks.pop(t, None))
        return task
