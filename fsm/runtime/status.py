"""Event status: queued, then committed, ignored, rejected or failed.

Committed events are in the log; rejected and ignored ones are not appended, so
their status lives only here, in a bounded in-memory table.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from enum import StrEnum

#: Reasons the runtime adds to the engine's ``Reason`` values.
INSTANCE_EXISTS = "instance_exists"
CONFLICT = "conflict"
ERROR = "error"


class EventState(StrEnum):
    QUEUED = "queued"
    COMMITTED = "committed"
    IGNORED = "ignored"
    REJECTED = "rejected"
    FAILED = "failed"  # the runtime itself failed (store error, actor crash)


@dataclass(frozen=True)
class EventStatus:
    event_id: str
    instance_id: str
    event: str
    state: EventState
    revision: int | None = None
    reason: str | None = None
    detail: str | None = None
    #: True when this answers a repeated idempotency key: the original event's result.
    duplicate: bool = False

    @property
    def final(self) -> bool:
        return self.state is not EventState.QUEUED


class EventTracker:
    def __init__(self, max_size: int = 100_000) -> None:
        self.max_size = max_size
        self._statuses: OrderedDict[str, EventStatus] = OrderedDict()
        self._waiters: dict[str, list[asyncio.Future[EventStatus]]] = {}

    def record(self, status: EventStatus) -> EventStatus:
        self._statuses[status.event_id] = status
        self._statuses.move_to_end(status.event_id)
        while len(self._statuses) > self.max_size:
            self._statuses.popitem(last=False)
        if status.final:
            for waiter in self._waiters.pop(status.event_id, []):
                if not waiter.done():
                    waiter.set_result(status)
        return status

    def get(self, event_id: str) -> EventStatus | None:
        return self._statuses.get(event_id)

    async def wait(self, event_id: str, timeout: float | None = None) -> EventStatus:
        """The final status, or the current one if ``timeout`` passes first."""
        status = self.get(event_id)
        if status is not None and status.final:
            return status
        waiter: asyncio.Future[EventStatus] = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(event_id, []).append(waiter)
        try:
            return await asyncio.wait_for(asyncio.shield(waiter), timeout)
        except TimeoutError:
            current = self.get(event_id)
            if current is None:
                raise
            return current
        finally:
            waiters = self._waiters.get(event_id)
            if waiters is not None and waiter in waiters:
                waiters.remove(waiter)
                if not waiters:
                    del self._waiters[event_id]
