"""The order machine from DESIGN.md, driven through the pure step function."""

from fsm.core import CancelTimer, Notify, Reason, StartTimer, Status, allowed_events

from .helpers import ORDER_ID, T0, order_machine, run, send, started

HOURS = 3600
D = order_machine()


def submitted_state():
    state = started(D, {"id": ORDER_ID, "items": ["book"]})
    result = send(D, state, "submit")
    assert result.committed
    return result


def test_start_enters_initial_configuration():
    state = started(D)
    assert state.configuration == {"open", "draft"}
    assert state.revision == 1
    assert state.context == {"id": ORDER_ID, "items": []}
    assert state.timers == ()


def test_submit_without_items_is_rejected_by_guard():
    state = started(D)
    result = send(D, state, "submit")
    assert result.status is Status.REJECTED
    assert result.reason is Reason.GUARDS_FAILED
    assert result.state is state


def test_unknown_event_is_rejected():
    result = send(D, started(D), "paid")
    assert (result.status, result.reason) == (Status.REJECTED, Reason.NO_TRANSITION)


def test_ignore_policy_ignores_unhandled_events():
    d = order_machine(on_unhandled="ignore")
    state = started(d)
    for name in ("paid", "submit"):
        result = send(d, state, name)
        assert result.status is Status.IGNORED
        assert result.state is state


def test_submit_runs_action_and_starts_the_48h_timer():
    result = submitted_state()
    state = result.state
    assert state.configuration == {"open", "submitted"}
    assert state.revision == 2
    assert state.context["submitted_at"] == T0
    (timer_effect,) = result.effects
    assert isinstance(timer_effect, StartTimer)
    assert timer_effect.event == "expire"
    assert timer_effect.due_at == T0 + 48 * HOURS
    assert timer_effect.instance_id == ORDER_ID
    assert [t.timer_id for t in state.timers] == [timer_effect.timer_id]
    (micro,) = result.microsteps
    assert micro.transitions == (("draft", "submitted"),)
    assert micro.exited == ("draft",)
    assert micro.entered == ("submitted",)


def test_cancel_on_parent_applies_to_children_and_cancels_timer():
    submitted = submitted_state().state
    result = send(D, submitted, "cancel")
    assert result.state.configuration == {"cancelled"}
    assert result.effects == (CancelTimer(submitted.timers[0].timer_id, ORDER_ID),)
    assert result.state.timers == ()
    assert D.in_final_state(result.state.configuration)
    # From draft too, where no timer is running.
    result = send(D, started(D), "cancel")
    assert result.state.configuration == {"cancelled"}
    assert result.effects == ()


def test_fired_timer_expires_the_order():
    submitted = submitted_state().state
    timer = submitted.timers[0]
    result = send(D, submitted, "expire", ts=timer.due_at, timer_id=timer.timer_id)
    assert result.state.configuration == {"expired"}
    assert result.effects == ()  # the timer fired, so nothing to cancel
    assert result.state.timers == ()


def test_stale_timer_is_ignored():
    submitted = submitted_state().state
    timer = submitted.timers[0]
    cancelled = send(D, submitted, "cancel").state
    result = send(D, cancelled, "expire", timer_id=timer.timer_id)
    assert (result.status, result.reason) == (Status.IGNORED, Reason.STALE_TIMER)
    assert result.state is cancelled


def test_approve_enters_every_region_of_the_parallel_state():
    submitted = submitted_state().state
    result = send(D, submitted, "approve")
    assert result.state.configuration == {"fulfilment", "payment", "pending", "shipping", "packing"}
    assert result.effects == (CancelTimer(submitted.timers[0].timer_id, ORDER_ID),)
    assert result.microsteps[0].entered == ("fulfilment", "payment", "pending", "shipping", "packing")


def test_regions_progress_independently_and_completion_raises_done():
    state = run(D, submitted_state().state, "approve", "paid", "shipped")
    assert state.configuration == {"fulfilment", "payment", "settled", "shipping", "in_transit"}

    result = send(D, state, "delivered")
    assert result.state.configuration == {"completed"}
    assert result.effects == (Notify("order.completed", {"id": ORDER_ID}),)
    events = [m.event for m in result.microsteps]
    # Region shipping completes, then the parallel state; done.state.shipping has no handler.
    assert events == ["delivered", "done.state.fulfilment"]
    assert result.microsteps[1].transitions == (("fulfilment", "completed"),)
    assert result.state.revision == state.revision + 1


def test_region_done_does_not_complete_parallel_early():
    state = run(D, submitted_state().state, "approve", "shipped")
    result = send(D, state, "delivered")
    assert "fulfilment" in result.state.configuration
    assert result.effects == ()
    result = send(D, result.state, "paid")
    assert result.state.configuration == {"completed"}


def test_finished_machine_rejects_further_events():
    done = send(D, started(D), "cancel").state
    result = send(D, done, "submit")
    assert (result.status, result.reason) == (Status.REJECTED, Reason.NO_TRANSITION)


def test_allowed_events():
    assert allowed_events(D, started(D).configuration) == {"submit", "cancel"}
    assert allowed_events(D, submitted_state().state.configuration) == {"approve", "reject", "expire", "cancel"}
    fulfilment = run(D, submitted_state().state, "approve").configuration
    assert allowed_events(D, fulfilment) == {"paid", "shipped"}  # done.state.* is internal


def test_replay_is_deterministic():
    names = ["submit", "approve", "shipped", "paid", "delivered"]
    first = run(D, started(D, {"id": ORDER_ID, "items": ["x"]}), *names)
    second = run(D, started(D, {"id": ORDER_ID, "items": ["x"]}), *names)
    assert first == second
