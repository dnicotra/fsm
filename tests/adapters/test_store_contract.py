"""The EventStore and TimerStore contract, run against every adapter."""

import pytest

from fsm.adapters import MemoryEventStore, MemoryTimerStore, SqliteEventStore, SqliteTimerStore
from fsm.core import ActiveTimer, Event, Microstep, Notify, SendEvent
from fsm.ports import Appended, Conflict, Duplicate, LogRecord, Migration, Snapshot, TimerRow
from tests.asyncsupport import add_cleanup


@pytest.fixture(params=["memory", "sqlite"])
def stores(request, tmp_path):
    """A factory, so a test can reopen the same database."""

    def make():
        if request.param == "memory":
            return MemoryEventStore(), MemoryTimerStore()
        store = SqliteEventStore(tmp_path / "fsm.db")
        add_cleanup(store.aclose)
        return store, SqliteTimerStore(store)

    make.backend = request.param
    return make


def record(revision, instance_id="i", event_id=None, payload=None, **kw):
    return LogRecord(
        instance_id, revision, event_id or f"{instance_id}-e{revision}", Event("go", payload or {}, instance_id, ts=1.5),
        "m", 1, (Microstep("go", (("a", "b"),), ("a",), ("b",)),),
        initial_context={"n": 0} if revision == 1 else None, **kw,
    )


async def test_append_checks_the_expected_revision(stores):
    store, _ = stores()
    assert await store.append("i", [record(1)], 0, [], None) == Appended(1)
    assert await store.append("i", [record(1, event_id="stale")], 0, [], None) == Conflict(1)
    assert await store.append("i", [record(2)], 1, [], None) == Appended(2)
    with pytest.raises(ValueError, match="does not follow"):
        await store.append("i", [record(5)], 2, [], None)
    with pytest.raises(ValueError):
        await store.append("i", [], 2, [], None)


async def test_records_round_trip(stores):
    store, _ = stores()
    migration = Migration(1, frozenset({"x", "y"}), {"k": [1, 2]}, (ActiveTimer("t", "x", "tick", 9.0),))
    first, second = record(1, payload={"nested": {"a": [1, "b"]}}), record(2, migration=migration)
    await store.append("i", [first], 0, [], None)
    await store.append("i", [second], 1, [], None)
    assert [r async for r in store.read_log("i")] == [first, second]
    assert [r.revision async for r in store.read_log("i", after=1)] == [2]


async def test_dedup_key_returns_the_original_append(stores):
    store, _ = stores()
    await store.append("i", [record(1)], 0, [], None)
    assert await store.append("i", [record(2, event_id="first")], 1, [Notify("x")], "k") == Appended(2)
    # A duplicate writes nothing: no record, no outbox rows.
    assert await store.append("i", [record(3, event_id="second")], 2, [Notify("y")], "k") == Duplicate("first", 2)
    assert await store.find_dedup("i", "k") == Duplicate("first", 2)
    assert await store.find_dedup("other", "k") is None
    assert [r.revision async for r in store.read_log("i")] == [1, 2]
    assert await store.outbox_size() == 1


async def test_dedup_wins_over_a_revision_conflict(stores):
    store, _ = stores()
    await store.append("i", [record(1)], 0, [], None)
    await store.append("i", [record(2, event_id="first")], 1, [], "k")
    assert await store.append("i", [record(2, event_id="late")], 1, [], "k") == Duplicate("first", 2)


async def test_load_returns_the_snapshot_and_the_records_after_it(stores):
    store, _ = stores()
    for revision in (1, 2, 3):
        await store.append("i", [record(revision)], revision - 1, [], None)
    assert await store.load("i") == (None, [record(1), record(2), record(3)])
    timers = (ActiveTimer("t1", "a", "tick", 5.0),)
    snapshot = Snapshot("i", "m", 1, 2, frozenset({"a", "b"}), {"n": 2}, timers)
    await store.save_snapshot(snapshot)
    await store.save_snapshot(Snapshot("i", "m", 1, 1, frozenset({"a"}), {"n": 1}))  # older: ignored
    assert await store.load("i") == (snapshot, [record(3)])
    assert await store.snapshot_of("i") == snapshot
    await store.drop_snapshots()
    assert (await store.load("i"))[0] is None
    assert await store.load("missing") == (None, [])


async def test_instance_ids(stores):
    store, _ = stores()
    for iid in ("b", "a"):
        await store.append(iid, [record(1, iid)], 0, [], None)
    assert [i async for i in store.instance_ids()] == ["a", "b"]


async def test_values_are_copied_in_and_out(stores):
    store, _ = stores()
    payload = {"list": [1]}
    await store.append("i", [record(1, payload=payload)], 0, [], None)
    payload["list"].append(2)
    _, (loaded,) = await store.load("i")
    assert loaded.event.payload == {"list": [1]}
    loaded.event.payload["list"].append(3)
    _, (again,) = await store.load("i")
    assert again.event.payload == {"list": [1]}


async def test_values_that_are_not_json_change_nothing(stores):
    store, _ = stores()
    with pytest.raises(TypeError):
        await store.append("i", [record(1, payload={"when": object()})], 0, [], None)
    with pytest.raises(TypeError):
        await store.append("i", [record(1)], 0, [Notify("t", {"bad": {1, 2}})], None)
    assert await store.load("i") == (None, [])
    assert await store.outbox_size() == 0
    assert await store.append("i", [record(1)], 0, [], None) == Appended(1)


async def test_outbox_items_wait_for_their_retry_time(stores):
    store, _ = stores()
    await store.append("i", [record(1)], 0, [Notify("a", {"x": 1}), SendEvent("j", "ping")], None)
    first, second = await store.pending_outbox(10, now=0)
    assert (first.index, second.index, first.revision, first.machine_type) == (0, 1, 1, "m")
    assert (first.effect, second.effect) == (Notify("a", {"x": 1}), SendEvent("j", "ping"))
    assert first.idempotency_key == "i@1#0"
    await store.retry_outbox(first.id, not_before=100, error="boom")
    assert [i.id for i in await store.pending_outbox(10, now=50)] == [second.id]
    retried, _ = await store.pending_outbox(10, now=100)
    assert (retried.attempts, retried.last_error, retried.not_before) == (1, "boom", 100)
    assert len(await store.pending_outbox(1, now=100)) == 1
    await store.ack_outbox([first.id, second.id])
    assert await store.pending_outbox(10, now=1000) == []
    await store.ack_outbox([])


async def test_timer_store(stores):
    _, timers = stores()
    late, early = TimerRow("t2", "i", "x", 20.0, "s"), TimerRow("t1", "i", "x", 10.0, "s")
    await timers.add(late)
    await timers.add(early)
    await timers.add(TimerRow("t1", "i", "changed", 99.0, "s"))  # same id: unchanged
    assert await timers.all() == [early, late]
    await timers.delete("t1")
    await timers.delete("missing")
    assert await timers.all() == [late]


async def test_data_survives_reopening(stores):
    if stores.backend == "memory":
        pytest.skip("nothing to reopen")
    store, timers = stores()
    await store.append("i", [record(1)], 0, [Notify("a")], "k")
    await timers.add(TimerRow("t", "i", "x", 1.0, "s"))
    await store.aclose()
    store, timers = stores()
    assert (await store.load("i"))[1] == [record(1)]
    assert await store.find_dedup("i", "k") == Duplicate("i-e1", 1)
    assert len(await store.pending_outbox(10, now=0)) == 1
    assert [t.timer_id for t in await timers.all()] == ["t"]


async def test_sqlite_refuses_another_schema_version(tmp_path):
    store = SqliteEventStore(tmp_path / "fsm.db")
    await store.append("i", [record(1)], 0, [], None)
    await store._execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    await store.aclose()
    reopened = SqliteEventStore(tmp_path / "fsm.db")
    with pytest.raises(RuntimeError, match="schema version 99"):
        await reopened.load("i")
