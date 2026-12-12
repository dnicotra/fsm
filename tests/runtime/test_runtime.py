"""The runtime end to end, on in-memory adapters and a fake clock."""

import asyncio

import pytest

from fsm.modules import UnknownMachine
from fsm.ports import TRANSITION_TOPIC
from fsm.runtime import (
    CreateRejected,
    EventState,
    InstanceExists,
    MailboxFull,
    UnknownInstance,
    UnknownRevision,
)

from .helpers import HOUR, Harness, RecordingAdapter, make_registry

ORDER_CTX = {"id": "o-1", "items": ["book"]}


async def new_order(rt, instance_id="o-1"):
    return await rt.create("order", instance_id=instance_id, context=ORDER_CTX | {"id": instance_id})


# Creating and reading instances ------------------------------------------------------------


async def test_create_and_get():
    async with Harness().runtime() as rt:
        view = await new_order(rt)
        assert view.configuration == {"open", "draft"}
        assert (view.machine_type, view.machine_version, view.revision) == ("order", 4, 1)
        assert view.allowed_events == {"submit", "cancel"}
        assert view.context == ORDER_CTX
        assert (await rt.get("o-1")) == view


async def test_create_merges_the_context_over_the_initial_context():
    async with Harness().runtime() as rt:
        view = await rt.create("order", instance_id="o", context={"id": "o"})
        assert view.context == {"id": "o"}  # order has no initial_context
    from fsm.core import StateDef, build_definition
    registry = make_registry()
    registry.add(build_definition(machine="defaults", version=1, initial="a", states=[StateDef("a")],
                                  initial_context={"limit": 3, "mode": "auto"}))
    async with Harness().runtime(registry=registry) as rt:
        assert (await rt.create("defaults", instance_id="d", context={"mode": "manual"})).context == {
            "limit": 3, "mode": "manual"}
        assert (await rt.create("defaults", instance_id="e")).context == {"limit": 3, "mode": "auto"}


async def test_create_generates_an_id_when_none_is_given():
    async with Harness().runtime() as rt:
        view = await rt.create("counter")
        assert len(view.instance_id) == 32


async def test_create_errors():
    async with Harness().runtime() as rt:
        await new_order(rt)
        with pytest.raises(InstanceExists):
            await new_order(rt)
        with pytest.raises(UnknownMachine):
            await rt.create("nope")
        with pytest.raises(UnknownMachine):
            await rt.create("order", version=3)
        with pytest.raises(CreateRejected) as info:
            await rt.create("order", instance_id="bad", context={"items": "not a list"})
        assert info.value.reason == "context_invalid"
        with pytest.raises(UnknownInstance):
            await rt.get("bad")


async def test_unknown_instance():
    async with Harness().runtime() as rt:
        with pytest.raises(UnknownInstance):
            await rt.send("ghost", "submit")
        with pytest.raises(UnknownInstance):
            await rt.get("ghost")
        with pytest.raises(UnknownInstance):
            await rt.history("ghost")


# Sending events ----------------------------------------------------------------------------------


async def test_send_and_wait_returns_the_commit():
    async with Harness().runtime() as rt:
        await new_order(rt)
        status = await rt.send("o-1", "submit", wait=True)
        assert (status.state, status.revision) == (EventState.COMMITTED, 2)
        assert (await rt.get("o-1")).configuration == {"open", "submitted"}


async def test_send_without_wait_is_queued_then_committed():
    async with Harness().runtime() as rt:
        await new_order(rt)
        status = await rt.send("o-1", "submit")
        assert status.state is EventState.QUEUED
        await rt.settle()
        final = rt.event_status(status.event_id)
        assert (final.state, final.revision) == (EventState.COMMITTED, 2)


async def test_refused_events_report_their_reason_and_change_nothing():
    async with Harness().runtime() as rt:
        await rt.create("order", instance_id="empty", context={"id": "empty", "items": []})
        guard = await rt.send("empty", "submit", wait=True)
        assert (guard.state, guard.reason) == (EventState.REJECTED, "guards_failed")
        unknown = await rt.send("empty", "paid", wait=True)
        assert (unknown.state, unknown.reason) == (EventState.REJECTED, "no_transition")

        await rt.create("relay", instance_id="r")
        hook = await rt.send("r", "explode", wait=True)
        assert (hook.state, hook.reason) == (EventState.REJECTED, "hook_error")
        assert "RuntimeError: hook failed" in hook.detail
        assert (await rt.get("empty")).revision == 1
        assert (await rt.get("r")).revision == 1
        assert len(await rt.history("empty")) == 1  # refused events are not appended


async def test_repeated_idempotency_key_returns_the_original_result():
    async with Harness().runtime() as rt:
        await rt.create("counter", instance_id="c")
        first = await rt.send("c", "inc", idempotency_key="k1", wait=True)
        again = await rt.send("c", "inc", idempotency_key="k1", wait=True)
        assert again.duplicate and not first.duplicate
        assert (again.event_id, again.revision) == (first.event_id, 2)
        assert (await rt.get("c")).context == {"n": 1}


async def test_duplicates_queued_together_commit_once():
    async with Harness().runtime() as rt:
        await rt.create("counter", instance_id="c")
        a = await rt.send("c", "inc", idempotency_key="k")
        b = await rt.send("c", "inc", idempotency_key="k")
        await rt.settle()
        statuses = [rt.event_status(a.event_id), rt.event_status(b.event_id)]
        assert [s.duplicate for s in statuses] == [False, True]
        assert (await rt.get("c")).context == {"n": 1}


async def test_queued_duplicate_is_a_duplicate_even_when_the_state_moved_on():
    # After the first submit, a second one would have no transition; with the
    # same key it must still report the original result, not a rejection.
    async with Harness().runtime() as rt:
        await new_order(rt)
        a = await rt.send("o-1", "submit", idempotency_key="k")
        b = await rt.send("o-1", "submit", idempotency_key="k")
        await rt.settle()
        second = rt.event_status(b.event_id)
        assert (second.state, second.duplicate, second.revision) == (EventState.COMMITTED, True, 2)
        assert rt.event_status(a.event_id).revision == 2


async def test_full_mailbox_answers_mailbox_full():
    h = Harness(mailbox_size=1)
    gate = asyncio.Event()
    original_append = h.store.append

    async def slow_append(*args, **kwargs):
        await gate.wait()
        return await original_append(*args, **kwargs)

    async with h.runtime() as rt:
        await rt.create("counter", instance_id="c")
        h.store.append = slow_append
        await rt.send("c", "inc")  # taken by the actor, which then waits on the store
        await asyncio.sleep(0)
        await rt.send("c", "inc")  # fills the mailbox
        with pytest.raises(MailboxFull):
            await rt.send("c", "inc")
        gate.set()
        await rt.settle()
        assert (await rt.get("c")).context == {"n": 2}


async def test_settle_lets_a_backlog_drain():
    # settle() once spun so hard that SQLite's worker thread starved and the
    # outbox never drained.
    async with Harness().runtime() as rt:
        for i in range(20):
            await rt.create("counter", instance_id=f"c{i}")
        for _ in range(20):
            for i in range(20):
                await rt.send(f"c{i}", "inc")
        await rt.settle(timeout=15)
        assert await rt.store.outbox_size() == 0
        assert (await rt.get("c7")).context == {"n": 20}


async def test_shutdown_drains_queued_events():
    h = Harness()
    async with h.runtime() as rt:
        await rt.create("counter", instance_id="c")
        for _ in range(5):
            await rt.send("c", "inc")
    async with h.runtime() as rt:
        assert (await rt.get("c")).context == {"n": 5}


# Timers -------------------------------------------------------------------------------------------


async def test_timer_fires_after_48_hours():
    h = Harness()
    async with h.runtime() as rt:
        await new_order(rt)
        await rt.send("o-1", "submit", wait=True)
        await rt.settle()
        (row,) = await h.timer_store.all()
        assert row.due_at == h.clock.now() + 48 * HOUR

        await h.clock.advance(47 * HOUR)
        await rt.settle()
        assert (await rt.get("o-1")).configuration == {"open", "submitted"}

        await h.clock.advance(2 * HOUR)
        await rt.settle()
        view = await rt.get("o-1")
        assert view.configuration == {"expired"} and view.final
        assert await h.timer_store.all() == []


async def test_leaving_the_state_cancels_the_timer():
    h = Harness()
    async with h.runtime() as rt:
        await new_order(rt)
        await rt.send("o-1", "submit", wait=True)
        await rt.send("o-1", "approve", wait=True)
        await rt.settle()
        assert await h.timer_store.all() == []
        await h.clock.advance(49 * HOUR)
        await rt.settle()
        assert "fulfilment" in (await rt.get("o-1")).configuration


async def test_a_timer_that_fires_twice_is_harmless():
    h = Harness()
    async with h.runtime() as rt:
        await new_order(rt)
        await rt.send("o-1", "submit", wait=True)
        await rt.settle()
        (row,) = await h.timer_store.all()
        await h.clock.advance(49 * HOUR)
        await rt.settle()
        revision = (await rt.get("o-1")).revision
        # As if the process crashed after the commit but before deleting the row.
        await rt.timers.schedule(row)
        await rt.settle()
        assert (await rt.get("o-1")).revision == revision
        assert await h.timer_store.all() == []


async def test_timers_survive_a_restart():
    h = Harness()
    async with h.runtime() as rt:
        await new_order(rt)
        await rt.send("o-1", "submit", wait=True)
        await rt.settle()
    async with h.runtime() as rt:
        await h.clock.advance(48 * HOUR)
        await rt.settle()
        assert (await rt.get("o-1")).configuration == {"expired"}


# Effects -----------------------------------------------------------------------------------------


async def test_notifications_and_transitions_reach_subscribers():
    async with Harness().runtime() as rt:
        everything = rt.subscribe()
        completed = rt.subscribe(topics=["order.completed"])
        other = rt.subscribe(instance_id="o-2")
        await new_order(rt)
        for name in ["submit", "approve", "paid", "shipped", "delivered"]:
            await rt.send("o-1", name, wait=True)
        await rt.settle()

        message = completed.get_nowait()
        assert (message.payload, message.instance_id, message.machine_type, message.revision) == (
            {"id": "o-1"}, "o-1", "order", 6,
        )
        notices = []
        while everything.pending():
            m = everything.get_nowait()
            if m.topic == TRANSITION_TOPIC:
                notices.append(m.payload)
        assert [n["event"] for n in notices] == ["fsm.start", "submit", "approve", "paid", "shipped", "delivered"]
        assert notices[-1]["configuration"] == ["completed"] and notices[-1]["final"]
        assert [m["event"] for m in notices[-1]["microsteps"]] == ["delivered", "done.state.fulfilment"]
        assert other.pending() == 0


async def test_events_between_instances():
    async with Harness().runtime() as rt:
        await rt.create("relay", instance_id="a", context={"peer": "b"})
        await rt.create("relay", instance_id="b")
        await rt.send("a", "ping", wait=True)
        await rt.settle()
        assert (await rt.get("b")).context == {"pongs": 1}
        (pong,) = [r for r in await rt.history("b") if r.event.name == "pong"]
        assert pong.event.payload == {"from": "a"}
        assert pong.event.idempotency_key == "a@2#0"


async def test_event_for_a_missing_instance_is_dropped():
    async with Harness().runtime() as rt:
        await rt.create("relay", instance_id="a", context={"peer": "nobody"})
        await rt.send("a", "ping", wait=True)
        await rt.settle()
        assert await rt.store.outbox_size() == 0


async def test_adapter_calls_are_retried_with_backoff():
    h = Harness(retry_initial=10.0)
    adapter = h.adapters["audit"] = RecordingAdapter(failures=2)
    async with h.runtime() as rt:
        await rt.create("relay", instance_id="r")
        await rt.send("r", "audit", {"user": "u1"}, wait=True)
        await rt.settle()
        assert adapter.calls == [] and adapter.failures == 1  # first attempt failed
        await h.clock.advance(10)  # retry after 10s fails again
        await rt.settle()
        assert adapter.failures == 0 and adapter.calls == []
        await h.clock.advance(15)  # next retry is 20s after the second failure
        await rt.settle()
        assert adapter.calls == []
        await h.clock.advance(5)
        await rt.settle()
        assert adapter.calls == [({"event": "audit", "user": "u1"}, "r", "r@2#0")]
        assert await rt.store.outbox_size() == 0


async def test_adapter_lifecycle_runs_once_per_object():
    class Lifecycle(RecordingAdapter):
        def __init__(self):
            super().__init__()
            self.started, self.stopped = 0, 0

        async def start(self, runtime):
            self.started += 1

        async def stop(self):
            self.stopped += 1

    h = Harness()
    shared = h.adapters["audit"] = h.adapters["audit2"] = Lifecycle()
    async with h.runtime():
        assert shared.started == 1
    assert shared.stopped == 1


async def test_effects_without_an_adapter_stay_in_the_outbox():
    async with Harness().runtime() as rt:
        await rt.create("relay", instance_id="r")
        await rt.send("r", "audit", wait=True)
        await rt.settle()
        (item,) = await rt.store.pending_outbox(10, now=float("inf"))
        assert item.attempts == 1 and "no effect adapter named 'audit'" in item.last_error


# Actors, snapshots and recovery ------------------------------------------------------------------


async def test_idle_actors_are_evicted_with_a_snapshot():
    h = Harness(idle_timeout=0.05)
    async with h.runtime() as rt:
        await rt.create("counter", instance_id="c")
        await rt.send("c", "inc", wait=True)
        await asyncio.sleep(0.2)
        assert rt.live_actors() == 0
        assert (await h.store.snapshot_of("c")).revision == 2
        status = await rt.send("c", "inc", wait=True)
        assert status.revision == 3
        assert (await rt.get("c")).context == {"n": 2}


async def test_least_recently_used_actors_are_evicted_past_the_limit():
    async with Harness(max_actors=2).runtime() as rt:
        for name in ["a", "b", "c"]:
            await rt.create("counter", instance_id=name)
            await rt.settle()
        assert rt.live_actors() <= 2
        for name in ["a", "b", "c"]:
            assert (await rt.send(name, "inc", wait=True)).revision == 2


async def test_snapshots_are_written_every_n_records_and_are_only_a_cache():
    h = Harness(snapshot_every=3)
    async with h.runtime() as rt:
        await rt.create("counter", instance_id="c")
        for _ in range(4):
            await rt.send("c", "inc", wait=True)
        assert (await h.store.snapshot_of("c")).revision == 3
    async with h.runtime() as rt:
        assert (await rt.get("c")).context == {"n": 4}
    await h.store.drop_snapshots()
    async with h.runtime() as rt:
        assert (await rt.get("c")).context == {"n": 4}


async def test_history_and_time_travel():
    async with Harness().runtime() as rt:
        await new_order(rt)
        for name in ["submit", "approve", "paid"]:
            await rt.send("o-1", name, wait=True)
        history = await rt.history("o-1")
        assert [r.revision for r in history] == [4, 3, 2, 1]
        assert [r.event.name for r in history] == ["paid", "approve", "submit", "fsm.start"]
        assert history[-1].initial_context == ORDER_CTX
        then = await rt.at_revision("o-1", 2)
        assert then.configuration == {"open", "submitted"} and then.revision == 2
        with pytest.raises(UnknownRevision):
            await rt.at_revision("o-1", 9)


async def test_revision_conflict_reloads_and_retries():
    # Two runtimes on one store stand in for a stale actor.
    h = Harness()
    async with h.runtime() as a, h.runtime() as b:
        await a.create("counter", instance_id="c")
        await b.get("c")  # b's actor is now live at revision 1
        await a.send("c", "inc", wait=True)  # revision 2, behind b's back
        status = await b.send("c", "inc", wait=True)
        assert (status.state, status.revision) == (EventState.COMMITTED, 3)
        assert (await b.get("c")).context == {"n": 2}


async def test_store_failure_fails_the_event_and_the_actor_recovers():
    h = Harness()
    original_append = h.store.append
    failures = [ConnectionError("disk unplugged")]

    async def flaky_append(*args, **kwargs):
        if failures:
            raise failures.pop()
        return await original_append(*args, **kwargs)

    async with h.runtime() as rt:
        await rt.create("counter", instance_id="c")
        h.store.append = flaky_append
        failed = await rt.send("c", "inc", wait=True)
        assert (failed.state, failed.reason) == (EventState.FAILED, "error")
        assert "disk unplugged" in failed.detail
        ok = await rt.send("c", "inc", wait=True)
        assert (ok.state, ok.revision) == (EventState.COMMITTED, 2)
