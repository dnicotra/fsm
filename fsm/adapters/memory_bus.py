"""In-process asyncio pub/sub event bus.

Each subscriber has a bounded queue. A subscriber that falls behind loses its
oldest messages (counted in ``dropped``) instead of slowing down publishers.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection

from fsm.ports import BusMessage


class MemorySubscription:
    def __init__(
        self,
        bus: MemoryBus,
        *,
        topics: Collection[str] | None,
        instance_id: str | None,
        machine_type: str | None,
        maxsize: int,
    ) -> None:
        self._bus = bus
        self.topics = frozenset(topics) if topics is not None else None
        self.instance_id = instance_id
        self.machine_type = machine_type
        self._queue: asyncio.Queue[BusMessage] = asyncio.Queue(maxsize)
        self.dropped = 0
        self.closed = False

    def matches(self, message: BusMessage) -> bool:
        return (
            (self.topics is None or message.topic in self.topics)
            and (self.instance_id is None or message.instance_id == self.instance_id)
            and (self.machine_type is None or message.machine_type == self.machine_type)
        )

    def offer(self, message: BusMessage) -> None:
        if self._queue.full():
            self._queue.get_nowait()
            self.dropped += 1
        self._queue.put_nowait(message)

    async def get(self) -> BusMessage:
        return await self._queue.get()

    def get_nowait(self) -> BusMessage:
        return self._queue.get_nowait()

    def pending(self) -> int:
        return self._queue.qsize()

    def close(self) -> None:
        self.closed = True
        self._bus._subscribers.discard(self)

    async def __aiter__(self) -> AsyncIterator[BusMessage]:
        while not self.closed:
            yield await self.get()


class MemoryBus:
    def __init__(self, *, subscriber_queue_size: int = 1000) -> None:
        self.subscriber_queue_size = subscriber_queue_size
        self._subscribers: set[MemorySubscription] = set()

    async def publish(self, message: BusMessage) -> None:
        for subscription in list(self._subscribers):
            if subscription.matches(message):
                subscription.offer(message)

    def subscribe(
        self,
        *,
        topics: Collection[str] | None = None,
        instance_id: str | None = None,
        machine_type: str | None = None,
    ) -> MemorySubscription:
        subscription = MemorySubscription(
            self, topics=topics, instance_id=instance_id, machine_type=machine_type,
            maxsize=self.subscriber_queue_size,
        )
        self._subscribers.add(subscription)
        return subscription
