"""SQLite event store and timer store, in WAL mode via aiosqlite.

One database file holds the log, snapshots, idempotency keys, the outbox and
the timers::

    store = SqliteEventStore("fsm.db")
    timers = SqliteTimerStore(store)      # same connection, same file

``append`` runs in one ``BEGIN IMMEDIATE`` transaction: it checks the
idempotency key and the expected revision, then writes the log record, the
outbox rows and the key, so they commit together or not at all.

The connection opens on first use. Every statement runs under one asyncio
lock, so a coroutine never sees another one's half-finished transaction (for
example, outbox rows that may still be rolled back).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import aiosqlite

from fsm.core import Effect
from fsm.ports import Appended, AppendResult, Conflict, Duplicate, LogRecord, OutboxItem, Snapshot, TimerRow

from .serde import dumps, loads, record_from_dict, record_to_dict, snapshot_from_dict, snapshot_to_dict

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS log (
    instance_id     TEXT    NOT NULL,
    revision        INTEGER NOT NULL,
    event_id        TEXT    NOT NULL,
    machine_type    TEXT    NOT NULL,
    machine_version INTEGER NOT NULL,
    record          TEXT    NOT NULL,
    PRIMARY KEY (instance_id, revision)
);
CREATE UNIQUE INDEX IF NOT EXISTS log_event_id ON log (event_id);
CREATE TABLE IF NOT EXISTS snapshots (
    instance_id TEXT    PRIMARY KEY,
    revision    INTEGER NOT NULL,
    snapshot    TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS dedup (
    instance_id TEXT    NOT NULL,
    key         TEXT    NOT NULL,
    event_id    TEXT    NOT NULL,
    revision    INTEGER NOT NULL,
    PRIMARY KEY (instance_id, key)
);
CREATE TABLE IF NOT EXISTS outbox (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id  TEXT    NOT NULL,
    machine_type TEXT    NOT NULL,
    revision     INTEGER NOT NULL,
    idx          INTEGER NOT NULL,
    effect       TEXT    NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    not_before   REAL    NOT NULL DEFAULT 0,
    last_error   TEXT,
    created_at   REAL    NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox (not_before, id);
CREATE TABLE IF NOT EXISTS timers (
    timer_id    TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    event       TEXT NOT NULL,
    due_at      REAL NOT NULL,
    state       TEXT NOT NULL
);
"""


class SqliteEventStore:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    # Connection -------------------------------------------------------------------------------

    async def _connect(self) -> aiosqlite.Connection:
        if self._db is None:
            db = await aiosqlite.connect(self.path, isolation_level=None)
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA synchronous=NORMAL")
            await db.execute("PRAGMA busy_timeout=5000")
            await db.executescript(SCHEMA)
            row = await (await db.execute("SELECT value FROM meta WHERE key = 'schema_version'")).fetchone()
            if row is None:
                await db.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            elif int(row[0]) != SCHEMA_VERSION:
                await db.close()
                raise RuntimeError(f"{self.path} has schema version {row[0]}; this server needs {SCHEMA_VERSION}")
            self._db = db
        return self._db

    async def aclose(self) -> None:
        async with self._lock:
            if self._db is not None:
                await self._db.close()
                self._db = None

    async def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[Any]:
        async with self._lock:
            db = await self._connect()
            return list(await (await db.execute(sql, params)).fetchall())

    async def _execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        async with self._lock:
            db = await self._connect()
            await db.execute(sql, params)

    # EventStore --------------------------------------------------------------------------------

    async def load(self, instance_id: str) -> tuple[Snapshot | None, list[LogRecord]]:
        async with self._lock:
            db = await self._connect()
            row = await (await db.execute("SELECT snapshot FROM snapshots WHERE instance_id = ?", (instance_id,))).fetchone()
            snapshot = snapshot_from_dict(loads(row[0])) if row else None
            after = snapshot.revision if snapshot else 0
            rows = await (
                await db.execute(
                    "SELECT record FROM log WHERE instance_id = ? AND revision > ? ORDER BY revision",
                    (instance_id, after),
                )
            ).fetchall()
        return snapshot, [record_from_dict(loads(r[0])) for r in rows]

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
        for offset, record in enumerate(records, start=1):
            if record.instance_id != instance_id or record.revision != expected_revision + offset:
                raise ValueError(f"record {record.revision} does not follow revision {expected_revision}")
        # Encode before the transaction, so a value that is not JSON changes nothing.
        encoded = [dumps(record_to_dict(r)) for r in records]
        effects = [dumps(e.to_dict()) for e in outbox]
        last = records[-1]

        async with self._lock:
            db = await self._connect()
            await db.execute("BEGIN IMMEDIATE")
            try:
                if dedup_key is not None:
                    row = await (
                        await db.execute(
                            "SELECT event_id, revision FROM dedup WHERE instance_id = ? AND key = ?",
                            (instance_id, dedup_key),
                        )
                    ).fetchone()
                    if row is not None:
                        await db.execute("ROLLBACK")
                        return Duplicate(row[0], row[1])
                row = await (
                    await db.execute("SELECT MAX(revision) FROM log WHERE instance_id = ?", (instance_id,))
                ).fetchone()
                current = row[0] or 0
                if current != expected_revision:
                    await db.execute("ROLLBACK")
                    return Conflict(current)
                await db.executemany(
                    "INSERT INTO log (instance_id, revision, event_id, machine_type, machine_version, record)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (instance_id, r.revision, r.event_id, r.machine_type, r.machine_version, text)
                        for r, text in zip(records, encoded, strict=True)
                    ],
                )
                await db.executemany(
                    "INSERT INTO outbox (instance_id, machine_type, revision, idx, effect, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (instance_id, last.machine_type, last.revision, i, text, last.event.ts)
                        for i, text in enumerate(effects)
                    ],
                )
                if dedup_key is not None:
                    await db.execute(
                        "INSERT INTO dedup (instance_id, key, event_id, revision) VALUES (?, ?, ?, ?)",
                        (instance_id, dedup_key, last.event_id, last.revision),
                    )
                await db.execute("COMMIT")
            except BaseException:
                try:
                    await db.execute("ROLLBACK")
                except aiosqlite.Error:
                    pass  # the failure ended the transaction already
                raise
        return Appended(last.revision)

    async def save_snapshot(self, snapshot: Snapshot) -> None:
        await self._execute(
            "INSERT INTO snapshots (instance_id, revision, snapshot) VALUES (?, ?, ?)"
            " ON CONFLICT (instance_id) DO UPDATE SET revision = excluded.revision, snapshot = excluded.snapshot"
            " WHERE excluded.revision > snapshots.revision",
            (snapshot.instance_id, snapshot.revision, dumps(snapshot_to_dict(snapshot))),
        )

    async def read_log(self, instance_id: str, after: int = 0) -> AsyncIterator[LogRecord]:
        rows = await self._fetchall(
            "SELECT record FROM log WHERE instance_id = ? AND revision > ? ORDER BY revision", (instance_id, after)
        )
        for row in rows:
            yield record_from_dict(loads(row[0]))

    async def instance_ids(self) -> AsyncIterator[str]:
        for row in await self._fetchall("SELECT DISTINCT instance_id FROM log ORDER BY instance_id"):
            yield row[0]

    async def find_dedup(self, instance_id: str, key: str) -> Duplicate | None:
        rows = await self._fetchall(
            "SELECT event_id, revision FROM dedup WHERE instance_id = ? AND key = ?", (instance_id, key)
        )
        return Duplicate(rows[0][0], rows[0][1]) if rows else None

    async def pending_outbox(self, limit: int, now: float) -> list[OutboxItem]:
        rows = await self._fetchall(
            "SELECT id, instance_id, machine_type, revision, idx, effect, attempts, not_before, last_error, created_at"
            " FROM outbox WHERE not_before <= ? ORDER BY id LIMIT ?",
            (now, limit),
        )
        return [
            OutboxItem(r[0], r[1], r[2], r[3], r[4], Effect.from_dict(loads(r[5])), r[6], r[7], r[8], r[9])
            for r in rows
        ]

    async def ack_outbox(self, ids: Sequence[int]) -> None:
        if ids:
            placeholders = ",".join("?" * len(ids))
            await self._execute(f"DELETE FROM outbox WHERE id IN ({placeholders})", list(ids))  # noqa: S608

    async def retry_outbox(self, item_id: int, not_before: float, error: str) -> None:
        await self._execute(
            "UPDATE outbox SET attempts = attempts + 1, not_before = ?, last_error = ? WHERE id = ?",
            (not_before, error, item_id),
        )

    # Inspection, shared with the memory store ----------------------------------------------------

    async def snapshot_of(self, instance_id: str) -> Snapshot | None:
        rows = await self._fetchall("SELECT snapshot FROM snapshots WHERE instance_id = ?", (instance_id,))
        return snapshot_from_dict(loads(rows[0][0])) if rows else None

    async def drop_snapshots(self) -> None:
        await self._execute("DELETE FROM snapshots")

    async def outbox_size(self) -> int:
        return (await self._fetchall("SELECT COUNT(*) FROM outbox"))[0][0]


class SqliteTimerStore:
    """Timers in the same database file (and connection) as an ``SqliteEventStore``."""

    def __init__(self, store: SqliteEventStore) -> None:
        self.store = store

    async def add(self, row: TimerRow) -> None:
        await self.store._execute(
            "INSERT OR IGNORE INTO timers (timer_id, instance_id, event, due_at, state) VALUES (?, ?, ?, ?, ?)",
            (row.timer_id, row.instance_id, row.event, row.due_at, row.state),
        )

    async def delete(self, timer_id: str) -> None:
        await self.store._execute("DELETE FROM timers WHERE timer_id = ?", (timer_id,))

    async def all(self) -> list[TimerRow]:
        rows = await self.store._fetchall(
            "SELECT timer_id, instance_id, event, due_at, state FROM timers ORDER BY due_at, timer_id"
        )
        return [TimerRow(*r) for r in rows]
