import pytest

from fsm.core import (
    ActiveTimer,
    CancelTimer,
    InstanceState,
    Reason,
    StartTimer,
    Status,
    complete_configuration,
    migrate_state,
)

from .helpers import ev, order_machine

D = order_machine()


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        ({"submitted"}, {"open", "submitted"}),
        ({"open"}, {"open", "draft"}),
        ({"fulfilment"}, {"fulfilment", "payment", "pending", "shipping", "packing"}),
        ({"settled"}, {"fulfilment", "payment", "settled", "shipping", "packing"}),
        ({"settled", "in_transit"}, {"fulfilment", "payment", "settled", "shipping", "in_transit"}),
        ({"completed"}, {"completed"}),
        (set(), {"open", "draft"}),
    ],
)
def test_complete_configuration(states, expected):
    assert complete_configuration(D, states) == expected


@pytest.mark.parametrize(
    ("states", "message"),
    [
        ({"draft", "submitted"}, "'open' would have several active children: draft, submitted"),
        ({"draft", "completed"}, "the machine would have several active children: completed, open"),
        ({"nowhere"}, "unknown state 'nowhere'"),
        ({"#root"}, "unknown state '#root'"),
    ],
)
def test_impossible_configurations(states, message):
    with pytest.raises(ValueError, match=message):
        complete_configuration(D, states)


def state(configuration, timers=(), revision=3):
    return InstanceState(frozenset(configuration), {"id": "o"}, revision, tuple(timers))


def test_migration_keeps_starts_and_cancels_timers():
    expire = ActiveTimer("old-expire", "submitted", "expire", 50.0)
    stray = ActiveTimer("old-stray", "draft", "remind", 60.0)
    result = migrate_state(D, state({"open", "submitted"}, [expire, stray]), {"submitted"}, {"id": "o"}, ev("fsm.migrate"))
    assert result.status is Status.COMMITTED
    assert result.state.revision == 4
    assert result.state.timers == (expire,)  # still in 'submitted', which still declares 'expire'
    assert result.effects == (CancelTimer("old-stray", "order-1"),)


def test_migration_into_a_timed_state_starts_its_timer():
    result = migrate_state(D, state({"open", "draft"}), {"submitted"}, {"id": "o", "x": 1}, ev("fsm.migrate", ts=100.0))
    (start,) = result.effects
    assert isinstance(start, StartTimer)
    assert (start.state, start.event, start.due_at) == ("submitted", "expire", 100.0 + 48 * 3600)
    assert result.state.context == {"id": "o", "x": 1}


def test_invalid_migrations_are_rejected():
    before = state({"open", "draft"})
    bad_config = migrate_state(D, before, {"draft", "submitted"}, {}, ev("fsm.migrate"))
    assert (bad_config.status, bad_config.reason) == (Status.REJECTED, Reason.INVALID_CONFIGURATION)
    assert bad_config.state is before

    def validate(ctx):
        if "id" not in ctx:
            raise ValueError("id is required")

    strict = order_machine()
    object.__setattr__(strict, "validate_context", validate)
    bad_ctx = migrate_state(strict, before, {"draft"}, {}, ev("fsm.migrate"))
    assert bad_ctx.reason is Reason.CONTEXT_INVALID and "id is required" in bad_ctx.detail
