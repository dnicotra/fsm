"""EventStore port: the append-only event log, snapshots, dedup keys and the outbox.

The log is the source of truth. Each accepted event is one ``LogRecord``; a
snapshot is a cache of the state at some revision. ``append`` writes the log
record, the outbox entries and the idempotency key in one transaction, and
fails with ``Conflict`` if the instance is no longer at ``expected_revision``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from fsm.core import ActiveTimer, Effect, Event, Microstep


@dataclass(frozen=True)
class Migration:
    """The state an instance was moved to by ``migrate_from_<n>`` hooks.

    The result is stored rather than recomputed, so the log replays even if a
    migration hook later changes or is removed.
    """

    from_version: int
    configuration: frozenset[str]
    context: Mapping[str, Any]
    timers: tuple[ActiveTimer, ...] = ()


@dataclass(frozen=True)
class LogRecord:
    instance_id: str
    revision: int
    event_id: str
    event: Event
    machine_type: str
    machine_version: int
    microsteps: tuple[Microstep, ...]
    #: The context the instance was created with; only on the record at revision 1.
    initial_context: Mapping[str, Any] | None = None
    #: Set on records that moved the instance to ``machine_version`` instead of processing an event.
    migration: Migration | None = None


@dataclass(frozen=True)
class Snapshot:
    instance_id: str
    machine_type: str
    machine_version: int
    revision: int
    configuration: frozenset[str]
    context: Mapping[str, Any]
    timers: tuple[ActiveTimer, ...] = ()


@dataclass(frozen=True)
class Appended:
    revision: int


@dataclass(frozen=True)
class Conflict:
    current_revision: int


@dataclass(frozen=True)
class Duplicate:
    """The idempotency key was already used; this is the original result."""

    event_id: str
    revision: int


AppendResult = Appended | Conflict | Duplicate


@dataclass(frozen=True)
class OutboxItem:
    id: int
    instance_id: str
    machine_type: str
    revision: int  # the revision whose commit produced this effect
    index: int  # position among that commit's effects
    effect: Effect
    attempts: int = 0
    not_before: float = 0.0
    last_error: str | None = None
    #: When the commit happened (the timestamp of the event that produced it), for outbox lag.
    created_at: float = 0.0

    @property
    def idempotency_key(self) -> str:
        """Stable across redeliveries, so receivers can drop duplicates."""
        return f"{self.instance_id}@{self.revision}#{self.index}"


class EventStore(Protocol):
    async def load(self, instance_id: str) -> tuple[Snapshot | None, list[LogRecord]]:
        """The latest snapshot (if any) and the log records after it."""
        ...

    async def append(
        self,
        instance_id: str,
        records: Sequence[LogRecord],
        expected_revision: int,
        outbox: Sequence[Effect],
        dedup_key: str | None,
    ) -> AppendResult: ...

    async def save_snapshot(self, snapshot: Snapshot) -> None:
        """Keep the snapshot unless a newer one is already stored."""
        ...

    def read_log(self, instance_id: str, after: int = 0) -> AsyncIterator[LogRecord]: ...

    def instance_ids(self) -> AsyncIterator[str]:
        """Every instance with a log, for maintenance tools such as the replay check."""
        ...

    async def find_dedup(self, instance_id: str, key: str) -> Duplicate | None: ...

    async def pending_outbox(self, limit: int, now: float) -> list[OutboxItem]:
        """Unacknowledged items whose retry time has come, oldest first."""
        ...

    async def ack_outbox(self, ids: Sequence[int]) -> None: ...

    async def retry_outbox(self, item_id: int, not_before: float, error: str) -> None:
        """Record a failed attempt; the item is offered again after ``not_before``."""
        ...
