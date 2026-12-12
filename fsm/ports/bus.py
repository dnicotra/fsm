"""EventBus port: publishes notifications (hook ``Notify`` effects and transitions) to subscribers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

#: Topic of the notice the runtime publishes after every commit.
TRANSITION_TOPIC = "fsm.transition"


@dataclass(frozen=True)
class BusMessage:
    topic: str
    payload: Mapping[str, Any]
    instance_id: str
    machine_type: str
    revision: int
    ts: float


class Subscription(Protocol):
    def __aiter__(self) -> AsyncIterator[BusMessage]: ...

    async def get(self) -> BusMessage: ...

    def close(self) -> None: ...


class EventBus(Protocol):
    async def publish(self, message: BusMessage) -> None: ...

    def subscribe(
        self,
        *,
        topics: Collection[str] | None = None,
        instance_id: str | None = None,
        machine_type: str | None = None,
    ) -> Subscription:
        """Messages matching every filter given; ``None`` matches anything."""
        ...
