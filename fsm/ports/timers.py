"""TimerStore port: durable timers. The timer service keeps the due order in memory."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from fsm.core import StartTimer


@dataclass(frozen=True)
class TimerRow:
    timer_id: str
    instance_id: str
    event: str
    due_at: float
    state: str

    @classmethod
    def from_effect(cls, effect: StartTimer) -> TimerRow:
        return cls(effect.timer_id, effect.instance_id, effect.event, effect.due_at, effect.state)


class TimerStore(Protocol):
    async def add(self, row: TimerRow) -> None:
        """Store a timer; adding the same timer id again changes nothing."""
        ...

    async def delete(self, timer_id: str) -> None: ...

    async def all(self) -> list[TimerRow]:
        """Every stored timer, to rebuild the due order at startup."""
        ...
