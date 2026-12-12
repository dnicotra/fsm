"""Hooks the runtime calls as work happens; metrics plug in here (see fsm.observability).

The default does nothing. Observers must be fast and must not raise.
"""

from __future__ import annotations


class Observer:
    def event_finished(self, machine_type: str | None, status: str, reason: str | None, seconds: float) -> None:
        """An event (or create or migration) reached its final status ``seconds`` after it was queued."""

    def step_timed(self, machine_type: str, seconds: float) -> None:
        """The pure engine step took ``seconds``."""

    def commit_timed(self, seconds: float) -> None:
        """The store append took ``seconds``."""

    def effect_done(self, kind: str, result: str) -> None:
        """An outbox item was dispatched: ``result`` is ``ok``, ``retry`` or ``dropped``."""


class Observers(Observer):
    """Fans every call out to the observers added to it."""

    def __init__(self) -> None:
        self._observers: list[Observer] = []

    def add(self, observer: Observer) -> None:
        self._observers.append(observer)

    def event_finished(self, machine_type: str | None, status: str, reason: str | None, seconds: float) -> None:
        for o in self._observers:
            o.event_finished(machine_type, status, reason, seconds)

    def step_timed(self, machine_type: str, seconds: float) -> None:
        for o in self._observers:
            o.step_timed(machine_type, seconds)

    def commit_timed(self, seconds: float) -> None:
        for o in self._observers:
            o.commit_timed(seconds)

    def effect_done(self, kind: str, result: str) -> None:
        for o in self._observers:
            o.effect_done(kind, result)
