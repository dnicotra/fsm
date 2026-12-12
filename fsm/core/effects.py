"""Effects: requests for I/O that the runtime carries out after a step is committed.

Guards and actions never do I/O. Actions return effects instead, and the engine
adds timer effects for states with ``after`` clauses. The dispatcher executes
them from the outbox only after the step has been committed.

Every effect is a frozen dataclass with a ``kind`` tag, so it can be written to
the outbox as a plain dict (``to_dict``) and read back (``Effect.from_dict``).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, ClassVar, Mapping


class Effect:
    """Base class of all effects, with constructors for the ones hooks may return.

    Hooks build effects through these helpers, e.g.
    ``Effect.notify("order.completed", {"id": ctx["id"]})``. Timer effects are
    created only by the engine, from ``after`` clauses.
    """

    kind: ClassVar[str]
    _kinds: ClassVar[dict[str, type[Effect]]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        kind = cls.__dict__.get("kind")
        if kind is not None:
            Effect._kinds[kind] = cls

    # Constructors for hooks -------------------------------------------------

    @staticmethod
    def send(instance_id: str, event: str, payload: Mapping[str, Any] | None = None) -> SendEvent:
        """Send an event to another instance (or to this one, as a new external event)."""
        return SendEvent(instance_id=instance_id, event=event, payload=dict(payload or {}))

    @staticmethod
    def notify(topic: str, payload: Mapping[str, Any] | None = None) -> Notify:
        """Publish a notification on the event bus."""
        return Notify(topic=topic, payload=dict(payload or {}))

    @staticmethod
    def call(adapter: str, payload: Mapping[str, Any] | None = None) -> CallAdapter:
        """Ask the named effect adapter (HTTP, email, ...) to do something."""
        return CallAdapter(adapter=adapter, payload=dict(payload or {}))

    # Serialisation -----------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, **asdict(self)}  # type: ignore[call-overload]

    @staticmethod
    def from_dict(data: Mapping[str, Any]) -> Effect:
        fields = dict(data)
        kind = fields.pop("kind", None)
        try:
            cls = Effect._kinds[kind]  # type: ignore[index]
        except KeyError:
            raise ValueError(f"unknown effect kind: {kind!r}") from None
        return cls(**fields)


@dataclass(frozen=True)
class SendEvent(Effect):
    """Deliver an event to an instance, through the router."""

    kind: ClassVar[str] = "send_event"
    instance_id: str
    event: str
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StartTimer(Effect):
    """Persist a durable timer; when due, the timer service sends ``event``.

    Created by the engine when a state with an ``after`` clause is entered.
    ``due_at`` is in seconds since the epoch, computed from the triggering
    event's timestamp, so replay produces the same value.
    """

    kind: ClassVar[str] = "start_timer"
    timer_id: str
    instance_id: str
    event: str
    due_at: float
    state: str


@dataclass(frozen=True)
class CancelTimer(Effect):
    """Delete a timer whose state was exited before it fired."""

    kind: ClassVar[str] = "cancel_timer"
    timer_id: str
    instance_id: str


@dataclass(frozen=True)
class Notify(Effect):
    """Publish a notification on the event bus."""

    kind: ClassVar[str] = "notify"
    topic: str
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CallAdapter(Effect):
    """Hand a request to an effect adapter that talks to an outside system."""

    kind: ClassVar[str] = "call_adapter"
    adapter: str
    payload: Mapping[str, Any] = field(default_factory=dict)


#: Effects that only the engine may produce; an action returning one is an error.
ENGINE_ONLY_EFFECTS: tuple[type[Effect], ...] = (StartTimer, CancelTimer)
