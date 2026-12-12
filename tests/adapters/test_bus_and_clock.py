import asyncio

import pytest

from fsm.adapters import FakeClock, MemoryBus
from fsm.ports import BusMessage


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
