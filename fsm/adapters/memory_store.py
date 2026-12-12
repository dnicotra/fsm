"""In-memory EventStore and TimerStore, for tests and for running without persistence.

They behave like the durable adapters: revision checks, dedup keys and the
outbox all change in one step (there is no await inside ``append``), and every
value is copied on the way in and out, as if it had been serialised.
"""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace

from fsm.core import Effect
from fsm.ports import Appended, AppendResult, Conflict, Duplicate, LogRecord, OutboxItem, Snapshot, TimerRow


class MemoryEventStore:
    def __init__(self) -> None:
        self._logs: dict[str, list[LogRecord]] = {}
        self._snapshots: dict[str, Snapshot] = {}
        self._dedup: dict[tuple[str, str], Duplicate] = {}
        self._outbox: dict[int, OutboxItem] = {}
        self._next_outbox_id = 1

    async def load(self, instance_id: str) -> tuple[Snapshot | None, list[LogRecord]]:
        snapshot = self._snapshots.get(instance_id)
        after = snapshot.revision if snapshot else 0
        records = [r for r in self._logs.get(instance_id, []) if r.revision > after]
        return copy.deepcopy(snapshot), copy.deepcopy(records)

    async def append(
        self,
        instance_id: str,
        records: Sequence[LogRecord],
        expected_revision: int,
        outbox: Sequence[Effect],
        dedup_key: str | None,
    ) -> AppendResult:
        if not records:
            raise ValueError("append needs at least one record")
        if dedup_key is not None and (instance_id, dedup_key) in self._dedup:
            return self._dedup[(instance_id, dedup_key)]
        log = self._logs.get(instance_id, [])
        current = log[-1].revision if log else 0
        if current != expected_revision:
            return Conflict(current)
        for offset, record in enumerate(records, start=1):
            if record.instance_id != instance_id or record.revision != expected_revision + offset:
                raise ValueError(f"record {record.revision} does not follow revision {expected_revision}")

        last = records[-1]
        self._logs.setdefault(instance_id, []).extend(copy.deepcopy(list(records)))
        for index, effect in enumerate(outbox):
            item_id = self._next_outbox_id
            self._next_outbox_id += 1
            self._outbox[item_id] = OutboxItem(
                item_id, instance_id, last.machine_type, last.revision, index, copy.deepcopy(effect)
            )
        if dedup_key is not None:
            self._dedup[(instance_id, dedup_key)] = Duplicate(last.event_id, last.revision)
        return Appended(last.revision)

    async def save_snapshot(self, snapshot: Snapshot) -> None:
        current = self._snapshots.get(snapshot.instance_id)
        if current is None or current.revision < snapshot.revision:
            self._snapshots[snapshot.instance_id] = copy.deepcopy(snapshot)

    async def read_log(self, instance_id: str, after: int = 0) -> AsyncIterator[LogRecord]:
        for record in list(self._logs.get(instance_id, [])):
            if record.revision > after:
                yield copy.deepcopy(record)

    async def find_dedup(self, instance_id: str, key: str) -> Duplicate | None:
        return self._dedup.get((instance_id, key))

    async def pending_outbox(self, limit: int, now: float) -> list[OutboxItem]:
        due = [item for item in self._outbox.values() if item.not_before <= now]
        return copy.deepcopy(due[:limit])

    async def ack_outbox(self, ids: Sequence[int]) -> None:
        for item_id in ids:
            self._outbox.pop(item_id, None)

    async def retry_outbox(self, item_id: int, not_before: float, error: str) -> None:
        item = self._outbox.get(item_id)
        if item is not None:
            self._outbox[item_id] = replace(
                item, attempts=item.attempts + 1, not_before=not_before, last_error=error
            )

    # For tests and inspection ---------------------------------------------------------------

    def drop_snapshots(self) -> None:
        self._snapshots.clear()

    def snapshot_of(self, instance_id: str) -> Snapshot | None:
        return copy.deepcopy(self._snapshots.get(instance_id))

    def outbox_size(self) -> int:
        return len(self._outbox)


class MemoryTimerStore:
    def __init__(self) -> None:
        self._rows: dict[str, TimerRow] = {}

    async def add(self, row: TimerRow) -> None:
        self._rows.setdefault(row.timer_id, row)

    async def delete(self, timer_id: str) -> None:
        self._rows.pop(timer_id, None)

    async def all(self) -> list[TimerRow]:
        return sorted(self._rows.values(), key=lambda r: (r.due_at, r.timer_id))
