"""JSON encoding of everything a store keeps: log records, snapshots, effects and timers.

Stores write these strings and nothing else, so a value that is not JSON
(a ``datetime`` in a context, say) fails when the step is committed, in every
adapter alike. Tuples come back as lists, as they would from any JSON store.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from fsm.core import ActiveTimer, Effect, Event, Microstep
from fsm.ports import LogRecord, Migration, Snapshot


def dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def loads(text: str) -> Any:
    return json.loads(text)


# Pieces --------------------------------------------------------------------------------------


def event_to_dict(event: Event) -> dict[str, Any]:
    return {
        "name": event.name,
        "payload": dict(event.payload),
        "instance_id": event.instance_id,
        "idempotency_key": event.idempotency_key,
        "ts": event.ts,
        "timer_id": event.timer_id,
    }


def event_from_dict(data: Mapping[str, Any]) -> Event:
    return Event(
        name=data["name"],
        payload=data.get("payload", {}),
        instance_id=data.get("instance_id", ""),
        idempotency_key=data.get("idempotency_key"),
        ts=data.get("ts", 0.0),
        timer_id=data.get("timer_id"),
    )


def microstep_to_dict(m: Microstep) -> dict[str, Any]:
    return {
        "event": m.event,
        "transitions": [list(t) for t in m.transitions],
        "exited": list(m.exited),
        "entered": list(m.entered),
    }


def microstep_from_dict(data: Mapping[str, Any]) -> Microstep:
    return Microstep(
        data["event"],
        tuple((source, target) for source, target in data["transitions"]),
        tuple(data["exited"]),
        tuple(data["entered"]),
    )


def timers_to_list(timers: tuple[ActiveTimer, ...]) -> list[dict[str, Any]]:
    return [{"timer_id": t.timer_id, "state": t.state, "event": t.event, "due_at": t.due_at} for t in timers]


def timers_from_list(data: list[Mapping[str, Any]]) -> tuple[ActiveTimer, ...]:
    return tuple(ActiveTimer(t["timer_id"], t["state"], t["event"], t["due_at"]) for t in data)


# Records ----------------------------------------------------------------------------------------


def record_to_dict(record: LogRecord) -> dict[str, Any]:
    data: dict[str, Any] = {
        "instance_id": record.instance_id,
        "revision": record.revision,
        "event_id": record.event_id,
        "event": event_to_dict(record.event),
        "machine_type": record.machine_type,
        "machine_version": record.machine_version,
        "microsteps": [microstep_to_dict(m) for m in record.microsteps],
    }
    if record.initial_context is not None:
        data["initial_context"] = dict(record.initial_context)
    if record.migration is not None:
        m = record.migration
        data["migration"] = {
            "from_version": m.from_version,
            "configuration": sorted(m.configuration),
            "context": dict(m.context),
            "timers": timers_to_list(m.timers),
        }
    return data


def record_from_dict(data: Mapping[str, Any]) -> LogRecord:
    migration = None
    if "migration" in data:
        m = data["migration"]
        migration = Migration(m["from_version"], frozenset(m["configuration"]), m["context"], timers_from_list(m["timers"]))
    return LogRecord(
        instance_id=data["instance_id"],
        revision=data["revision"],
        event_id=data["event_id"],
        event=event_from_dict(data["event"]),
        machine_type=data["machine_type"],
        machine_version=data["machine_version"],
        microsteps=tuple(microstep_from_dict(m) for m in data["microsteps"]),
        initial_context=data.get("initial_context"),
        migration=migration,
    )


def snapshot_to_dict(snapshot: Snapshot) -> dict[str, Any]:
    return {
        "instance_id": snapshot.instance_id,
        "machine_type": snapshot.machine_type,
        "machine_version": snapshot.machine_version,
        "revision": snapshot.revision,
        "configuration": sorted(snapshot.configuration),
        "context": dict(snapshot.context),
        "timers": timers_to_list(snapshot.timers),
    }


def snapshot_from_dict(data: Mapping[str, Any]) -> Snapshot:
    return Snapshot(
        instance_id=data["instance_id"],
        machine_type=data["machine_type"],
        machine_version=data["machine_version"],
        revision=data["revision"],
        configuration=frozenset(data["configuration"]),
        context=data["context"],
        timers=timers_from_list(data["timers"]),
    )


# Round trips, for adapters that keep objects but must behave like a JSON store -------------------


def roundtrip_record(record: LogRecord) -> LogRecord:
    return record_from_dict(loads(dumps(record_to_dict(record))))


def roundtrip_snapshot(snapshot: Snapshot) -> Snapshot:
    return snapshot_from_dict(loads(dumps(snapshot_to_dict(snapshot))))


def roundtrip_effect(effect: Effect) -> Effect:
    return Effect.from_dict(loads(dumps(effect.to_dict())))
