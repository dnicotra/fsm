"""Timer service: fires due timers as events.

Timers are rows in the ``TimerStore``; this service keeps them in a heap by
due time, rebuilt from the store at startup. A fired timer becomes an event
with the timer id as its idempotency key, so firing twice after a crash does no
harm, and as ``timer_id``, so the engine ignores timers whose state was left.
The row is deleted once the instance has processed the event.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
from collections.abc import Awaitable, Callable

from fsm.config import RuntimeConfig
from fsm.core import Event
from fsm.ports import Clock, TimerRow, TimerStore

from ._aio import wait_first
from .errors import MailboxFull, ShuttingDown, UnknownInstance
from .status import EventStatus

log = logging.getLogger("fsm.runtime.timers")


class TimerService:
    def __init__(
        self,
        store: TimerStore,
        clock: Clock,
        send: Callable[[Event], Awaitable[EventStatus]],
        config: RuntimeConfig,
    ) -> None:
        self.store = store
        self.clock = clock
        self._send = send
        self.config = config
        self._rows: dict[str, TimerRow] = {}
        self._heap: list[tuple[float, int, str]] = []
        self._seq = itertools.count()
        self._firing: set[str] = set()
        self._to_delete: list[str] = []
        self._wake = asyncio.Event()
        self._busy = False

    async def load(self) -> None:
        for row in await self.store.all():
            self._track(row, row.due_at)

    async def schedule(self, row: TimerRow) -> None:
        await self.store.add(row)
        if row.timer_id not in self._rows:
            self._track(row, row.due_at)
            self._wake.set()

    async def cancel(self, timer_id: str) -> None:
        await self.store.delete(timer_id)
        self._rows.pop(timer_id, None)
        self._firing.discard(timer_id)

    def outcome(self, timer_id: str, done: bool) -> None:
        """Called by the actor once a timer event has been processed (``done``) or has failed."""
        self._firing.discard(timer_id)
        if done:
            if self._rows.pop(timer_id, None) is not None:
                self._to_delete.append(timer_id)
        elif timer_id in self._rows:
            self._push(timer_id, self.clock.now() + self.config.timer_retry)
        self._wake.set()

    def pending(self) -> list[TimerRow]:
        return sorted(self._rows.values(), key=lambda r: (r.due_at, r.timer_id))

    def idle(self) -> bool:
        now = self.clock.now()
        return not (self._busy or self._firing or self._to_delete) and not any(
            due <= now and timer_id in self._rows for due, _, timer_id in self._heap
        )

    # Loop -------------------------------------------------------------------------------------

    async def run(self) -> None:
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep firing other timers
                log.exception("timer service error")
                await asyncio.sleep(0.1)

    async def _tick(self) -> None:
        self._wake.clear()
        self._busy = True
        try:
            while self._to_delete:
                await self.store.delete(self._to_delete.pop())
            entry = self._next()
            if entry is not None and entry[0] <= self.clock.now():
                heapq.heappop(self._heap)
                await self._fire(self._rows[entry[2]])
                return
        finally:
            self._busy = False
        if entry is None:
            await self._wake.wait()
        else:
            await wait_first(self.clock.sleep_until(entry[0]), self._wake.wait())

    def _next(self) -> tuple[float, int, str] | None:
        while self._heap:
            due, seq, timer_id = self._heap[0]
            if timer_id in self._rows and timer_id not in self._firing:
                return due, seq, timer_id
            heapq.heappop(self._heap)  # cancelled, done, or already firing
        return None

    async def _fire(self, row: TimerRow) -> None:
        event = Event(
            row.event, {}, row.instance_id, idempotency_key=row.timer_id, ts=self.clock.now(), timer_id=row.timer_id
        )
        self._firing.add(row.timer_id)
        try:
            status = await self._send(event)
        except UnknownInstance:
            self.outcome(row.timer_id, done=True)
        except (MailboxFull, ShuttingDown) as exc:
            log.info("timer %s not queued (%s); retrying", row.timer_id, type(exc).__name__)
            self.outcome(row.timer_id, done=False)
        except Exception:  # noqa: BLE001
            log.exception("timer %s failed to fire; retrying", row.timer_id)
            self.outcome(row.timer_id, done=False)
        else:
            if status.duplicate:  # it fired and was committed before
                self.outcome(row.timer_id, done=True)
            # Otherwise the actor reports the outcome once it has processed the event.

    def _track(self, row: TimerRow, due_at: float) -> None:
        self._rows[row.timer_id] = row
        self._push(row.timer_id, due_at)

    def _push(self, timer_id: str, due_at: float) -> None:
        heapq.heappush(self._heap, (due_at, next(self._seq), timer_id))
