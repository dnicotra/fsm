import asyncio

import pytest

from fsm.adapters import FakeClock, MemoryBus, MemoryEventStore, MemoryTimerStore
from fsm.core import Event, Notify
from fsm.ports import Appended, BusMessage, Conflict, Duplicate, LogRecord, Snapshot, TimerRow


def record(revision, instance_id="i", event_id=None, payload=None):
    return LogRecord(
        instance_id, revision, event_id or f"e{revision}", Event("go", payload or {}, instance_id),
        "m", 1, (), initial_context={} if revision == 1 else None,
    )


# Event store ------------------------------------------------------------------------------------


async def test_append_checks_the_expected_revision():
    store = MemoryEventStore()
    assert await store.append("i", [record(1)], 0, [], None) == Appended(1)
    assert await store.append("i", [record(2)], 0, [], None) == Conflict(1)
    assert await store.append("i", [record(2)], 1, [], None) == Appended(2)
    with pytest.raises(ValueError, match="does not follow"):
        await store.append("i", [record(5)], 2, [], None)


async def test_dedup_key_returns_the_original_append():
    store = MemoryEventStore()
    await store.append("i", [record(1)], 0, [], None)
    assert await store.append("i", [record(2, event_id="first")], 1, [], "k") == Appended(2)
    assert await store.append("i", [record(3, event_id="second")], 2, [], "k") == Duplicate("first", 2)
    assert await store.find_dedup("i", "k") == Duplicate("first", 2)
    assert await store.find_dedup("other", "k") is None


async def test_load_returns_the_snapshot_and_the_records_after_it():
    store = MemoryEventStore()
    for revision in (1, 2, 3):
        await store.append("i", [record(revision)], revision - 1, [], None)
    assert await store.load("i") == (None, [record(1), record(2), record(3)])
    snapshot = Snapshot("i", "m", 1, 2, frozenset({"a"}), {"n": 2})
    await store.save_snapshot(snapshot)
    await store.save_snapshot(Snapshot("i", "m", 1, 1, frozenset({"a"}), {"n": 1}))  # older: ignored
    assert await store.load("i") == (snapshot, [record(3)])
    assert [r.revision async for r in store.read_log("i", after=1)] == [2, 3]


async def test_values_are_copied_in_and_out():
    store = MemoryEventStore()
    payload = {"list": [1]}
    await store.append("i", [record(1, payload=payload)], 0, [], None)
    payload["list"].append(2)
    _, (loaded,) = await store.load("i")
    assert loaded.event.payload == {"list": [1]}
    loaded.event.payload["list"].append(3)
    _, (again,) = await store.load("i")
    assert again.event.payload == {"list": [1]}


async def test_outbox_items_wait_for_their_retry_time():
    store = MemoryEventStore()
    await store.append("i", [record(1)], 0, [Notify("a"), Notify("b")], None)
    first, second = await store.pending_outbox(10, now=0)
    assert (first.index, second.index, first.revision, first.machine_type) == (0, 1, 1, "m")
    assert first.idempotency_key == "i@1#0"
    await store.retry_outbox(first.id, not_before=100, error="boom")
    assert [i.id for i in await store.pending_outbox(10, now=50)] == [second.id]
    (retried, _) = await store.pending_outbox(10, now=100)
    assert (retried.attempts, retried.last_error) == (1, "boom")
    await store.ack_outbox([first.id, second.id])
    assert await store.pending_outbox(10, now=1000) == []


async def test_timer_store():
    timers = MemoryTimerStore()
    late, early = TimerRow("t2", "i", "x", 20, "s"), TimerRow("t1", "i", "x", 10, "s")
    await timers.add(late)
    await timers.add(early)
    await timers.add(TimerRow("t1", "i", "changed", 99, "s"))  # same id: unchanged
    assert await timers.all() == [early, late]
    await timers.delete("t1")
    await timers.delete("missing")
    assert await timers.all() == [late]


# Bus ---------------------------------------------------------------------------------------------


def message(topic="t", instance_id="i", machine_type="m", n=0):
    return BusMessage(topic, {"n": n}, instance_id, machine_type, 1, 0.0)


async def test_bus_filters_and_closes():
    bus = MemoryBus()
    all_, by_topic, by_instance, by_type = (
        bus.subscribe(), bus.subscribe(topics=["a"]), bus.subscribe(instance_id="x"), bus.subscribe(machine_type="m2")
    )
    await bus.publish(message("a"))
    await bus.publish(message("b", instance_id="x", machine_type="m2"))
    assert all_.pending() == 2
    assert by_topic.get_nowait().topic == "a" and by_topic.pending() == 0
    assert by_instance.get_nowait().instance_id == "x"
    assert by_type.get_nowait().machine_type == "m2"
    all_.close()
    await bus.publish(message())
    assert all_.pending() == 2


async def test_slow_subscribers_lose_the_oldest_messages():
    bus = MemoryBus(subscriber_queue_size=2)
    sub = bus.subscribe()
    for n in range(5):
        await bus.publish(message(n=n))
    assert [sub.get_nowait().payload["n"] for _ in range(2)] == [3, 4]
    assert sub.dropped == 3


# Fake clock --------------------------------------------------------------------------------------


async def test_fake_clock_wakes_sleepers_in_order():
    clock = FakeClock(start=0)
    woke = []

    async def sleeper(name, deadline):
        await clock.sleep_until(deadline)
        woke.append((name, clock.now()))

    tasks = [asyncio.create_task(sleeper("late", 20)), asyncio.create_task(sleeper("early", 10))]
    await asyncio.sleep(0)
    await clock.advance(15)
    await asyncio.sleep(0)
    assert woke == [("early", 15)]
    await clock.advance(5)
    await asyncio.gather(*tasks)
    assert woke == [("early", 15), ("late", 20)]
    with pytest.raises(ValueError):
        await clock.set(0)


async def test_fake_clock_returns_at_once_for_past_deadlines():
    clock = FakeClock(start=100)
    await asyncio.wait_for(clock.sleep_until(50), 1)
