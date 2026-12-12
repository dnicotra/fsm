"""Step semantics on small purpose-built machines."""

import copy

import pytest

from fsm.core import (
    CancelTimer,
    Effect,
    Notify,
    Reason,
    StartTimer,
    StateDef,
    Status,
    TransitionDef,
    build_definition,
    start,
    step,
)

from .helpers import T0, ev, run, send, started

S = StateDef
T = TransitionDef


def machine(states, initial=None, **kw):
    return build_definition(machine="m", version=1, initial=initial or states[0].name, states=states, **kw)


def log(label):
    """An action that appends ``label`` to ctx["log"], without mutating its input."""

    def append(ctx, event):
        return ctx | {"log": [*ctx.get("log", []), label]}, []

    append.__name__ = f"log_{label}"
    return append


def flag(name, value=True):
    def check(ctx, event):
        return ctx.get(name) == value

    check.__name__ = f"{name}_is_{value}"
    return check


# Selection -----------------------------------------------------------------------------


def test_inner_transition_beats_outer():
    d = machine([
        S("outer", initial="inner", on={"go": "a"}, states=[S("inner", on={"go": "b"})]),
        S("a"),
        S("b"),
    ])
    assert run(d, started(d), "go").configuration == {"b"}


def test_outer_handles_when_inner_guard_fails():
    d = machine([
        S("outer", initial="inner", on={"go": "a"},
          states=[S("inner", on={"go": T("b", guard=flag("ok"))})]),
        S("a"),
        S("b"),
    ])
    assert run(d, started(d), "go").configuration == {"a"}
    assert run(d, started(d, {"ok": True}), "go").configuration == {"b"}


def test_first_passing_guard_in_declared_order_wins():
    d = machine([
        S("s", on={"go": [T("a", guard=flag("x", 1)), T("b", guard=flag("x", 2)), T("c")]}),
        S("a"), S("b"), S("c"),
    ])
    assert run(d, started(d, {"x": 1}), "go").configuration == {"a"}
    assert run(d, started(d, {"x": 2}), "go").configuration == {"b"}
    assert run(d, started(d, {"x": 3}), "go").configuration == {"c"}


def test_guard_sees_event_payload():
    d = machine([S("s", on={"go": T("t", guard=lambda ctx, e: e.payload.get("n", 0) > 5)}), S("t")])
    state = started(d)
    assert send(d, state, "go", {"n": 1}).reason is Reason.GUARDS_FAILED
    assert send(d, state, "go", {"n": 9}).state.configuration == {"t"}


# Order of actions ------------------------------------------------------------------------


def test_exit_transition_entry_order_and_context_threading():
    d = machine([
        S("a", initial="a1", exit=[log("exit a")],
          states=[S("a1", exit=[log("exit a1")], on={"go": T("b2", actions=[log("t1"), log("t2")])})]),
        S("b", initial="b1", entry=[log("enter b")],
          states=[S("b1", entry=[log("enter b1")]), S("b2", entry=[log("enter b2")])]),
    ])
    result = send(d, started(d), "go")
    assert result.state.configuration == {"b", "b2"}
    assert result.state.context["log"] == ["exit a1", "exit a", "t1", "t2", "enter b", "enter b2"]
    (micro,) = result.microsteps
    assert micro.exited == ("a1", "a")
    assert micro.entered == ("b", "b2")


def test_entry_actions_run_on_start():
    d = machine([S("a", initial="a1", entry=[log("a")], states=[S("a1", entry=[log("a1")])])])
    assert started(d).context["log"] == ["a", "a1"]


def test_self_transition_exits_and_reenters():
    d = machine([S("s", entry=[log("in")], exit=[log("out")], on={"again": "s"})])
    state = run(d, started(d), "again")
    assert state.context["log"] == ["in", "out", "in"]


def test_transition_to_own_child_reenters_parent():
    d = machine([S("p", initial="c1", entry=[log("p")], on={"go": "c2"}, states=[S("c1"), S("c2")])])
    state = run(d, started(d), "go")
    assert state.configuration == {"p", "c2"}
    assert state.context["log"] == ["p", "p"]


def test_targetless_transition_runs_actions_only():
    d = machine([S("s", after={"1h": "tick"}, exit=[log("out")],
                   on={"bump": T(actions=[log("bump")]), "tick": "s"})])
    state = started(d)
    result = send(d, state, "bump")
    assert result.committed
    assert result.state.configuration == {"s"}
    assert result.state.context["log"] == ["bump"]
    assert result.state.timers == state.timers  # nothing exited, so the timer keeps running
    assert result.effects == ()
    assert result.microsteps[0].transitions == (("s", None),)


def test_transition_actions_return_effects_in_order():
    def two_effects(ctx, event):
        return ctx, [Effect.notify("one"), Effect.send("other", "ping", {"n": 1})]

    d = machine([S("a", on={"go": T("b", actions=[two_effects])}), S("b", entry=[lambda c, e: (c, [Effect.call("email")])])])
    effects = send(d, started(d), "go").effects
    assert [e.kind for e in effects] == ["notify", "send_event", "call_adapter"]


# Parallel states -----------------------------------------------------------------------------


def parallel(r1_on=None, r2_on=None, p_on=None, extra=()):
    return machine([
        S("p", type="parallel", on=p_on or {}, states=[
            S("r1", initial="x1", states=[S("x1", on=r1_on or {}), S("y1")]),
            S("r2", initial="x2", states=[S("x2", on=r2_on or {}), S("y2")]),
        ]),
        S("out"),
        *extra,
    ])


def test_one_event_moves_both_regions():
    d = parallel(r1_on={"tick": "y1"}, r2_on={"tick": "y2"})
    result = send(d, started(d), "tick")
    assert result.state.configuration == {"p", "r1", "y1", "r2", "y2"}
    (micro,) = result.microsteps
    assert micro.transitions == (("x1", "y1"), ("x2", "y2"))


def test_transition_inside_one_region_leaves_the_other_alone():
    d = parallel(r1_on={"go": "y1"})
    result = send(d, started(d), "go")
    assert result.state.configuration == {"p", "r1", "y1", "r2", "x2"}
    assert result.microsteps[0].exited == ("x1",)


def test_conflict_first_in_document_order_wins_when_it_exits_everything():
    d = parallel(r1_on={"go": "out"}, r2_on={"go": "y2"})
    result = send(d, started(d), "go")
    assert result.state.configuration == {"out"}
    assert result.microsteps[0].transitions == (("x1", "out"),)


def test_conflict_first_in_document_order_wins_when_it_is_local():
    d = parallel(r1_on={"go": "y1"}, r2_on={"go": "out"})
    result = send(d, started(d), "go")
    assert result.state.configuration == {"p", "r1", "y1", "r2", "x2"}
    assert result.microsteps[0].transitions == (("x1", "y1"),)


def test_transition_across_regions_exits_and_reenters_the_parallel_state():
    # The least common *compound* ancestor of x1 and y2 is the root, not p.
    d = machine([
        S("p", type="parallel", entry=[log("enter p")], exit=[log("exit p")], states=[
            S("r1", initial="x1", states=[S("x1", on={"jump": "y2"}), S("y1")]),
            S("r2", initial="x2", states=[S("x2"), S("y2")]),
        ]),
    ])
    result = send(d, started(d), "jump")
    assert result.state.configuration == {"p", "r1", "x1", "r2", "y2"}
    assert result.state.context["log"] == ["enter p", "exit p", "enter p"]
    assert result.microsteps[0].exited == ("x2", "r2", "x1", "r1", "p")


def test_transition_on_parallel_state_found_once():
    d = parallel(p_on={"leave": T("out", actions=[log("leave")])})
    state = run(d, started(d), "leave")
    assert state.configuration == {"out"}
    assert state.context["log"] == ["leave"]  # found from both leaves, taken once


def test_target_inside_parallel_enters_all_regions():
    d = machine([
        S("before", on={"go": "y2"}),
        S("p", type="parallel", states=[
            S("r1", initial="x1", states=[S("x1"), S("y1")]),
            S("r2", initial="x2", states=[S("x2"), S("y2")]),
        ]),
    ])
    result = send(d, started(d), "go")
    assert result.state.configuration == {"p", "r1", "x1", "r2", "y2"}
    assert result.microsteps[0].entered == ("p", "r1", "x1", "r2", "y2")


# Final states and done events ----------------------------------------------------------------


def test_compound_done_event_is_handled_by_its_parent():
    d = machine([
        S("job", initial="working", on={"done.state.job": T("idle", actions=[log("done")])},
          states=[S("working", on={"finish": "finished"}), S("finished", final=True)]),
        S("idle"),
    ])
    result = send(d, started(d), "finish")
    assert result.state.configuration == {"idle"}
    assert result.state.context["log"] == ["done"]
    assert [m.event for m in result.microsteps] == ["finish", "done.state.job"]


def test_initial_final_state_completes_on_start():
    d = machine([S("p", initial="f", on={"done.state.p": "end"}, states=[S("f", final=True)]), S("end", final=True)])
    result = start(d, ev("fsm.start"))
    assert result.state.configuration == {"end"}
    assert d.in_final_state(result.state.configuration)


def test_done_events_that_never_settle_are_rejected():
    d = machine([
        S("a", initial="fa", on={"done.state.a": "b"}, states=[S("fa", final=True)]),
        S("b", initial="fb", on={"done.state.b": "a"}, states=[S("fb", final=True)]),
        S("start", on={"go": "a"}),
    ], initial="start")
    state = started(d)
    result = step(d, state, ev("go"), max_microsteps=10)
    assert (result.status, result.reason) == (Status.REJECTED, Reason.TOO_MANY_MICROSTEPS)
    assert result.state is state


# Timers ---------------------------------------------------------------------------------------


def test_timer_ids_are_unique_per_entry():
    d = machine([S("wait", after={"10s": "timeout"}, on={"poke": "wait", "timeout": "gone"}), S("gone")])
    first = started(d)
    second = send(d, first, "poke")
    (cancel, start_again) = second.effects
    assert isinstance(cancel, CancelTimer) and cancel.timer_id == first.timers[0].timer_id
    assert isinstance(start_again, StartTimer) and start_again.timer_id != cancel.timer_id
    # The old timer firing late is stale; the new one works.
    assert send(d, second.state, "timeout", timer_id=cancel.timer_id).reason is Reason.STALE_TIMER
    fired = send(d, second.state, "timeout", timer_id=start_again.timer_id)
    assert fired.state.configuration == {"gone"}


def test_several_timers_on_one_state():
    d = machine([S("s", after={"1m": "warn", "5m": "fail"}, on={"warn": T(), "fail": "x"}), S("x")])
    result = start(d, ev("fsm.start"))
    timers = {e.event: e.due_at for e in result.effects}
    assert timers == {"warn": T0 + 60, "fail": T0 + 300}
    warned = send(d, result.state, "warn", timer_id=result.state.timers[0].timer_id)
    assert [t.event for t in warned.state.timers] == ["fail"]


def test_timer_started_and_cancelled_in_one_step_produces_no_effects():
    d = machine([
        S("idle", on={"go": "brief"}),
        S("brief", initial="f", after={"1h": "late"}, on={"done.state.brief": "after", "late": "after"},
          states=[S("f", final=True)]),
        S("after"),
    ])
    result = send(d, started(d), "go")
    assert result.state.configuration == {"after"}
    assert result.effects == ()
    assert result.state.timers == ()


def test_timer_due_time_comes_from_the_event():
    d = machine([S("a", on={"go": "b"}), S("b", after={"2h": "x"}, on={"x": "a"})])
    result = send(d, started(d), "go", ts=T0 + 100)
    assert result.effects[0].due_at == T0 + 100 + 7200


def test_timer_event_without_handler_keeps_state():
    d = machine([S("s", after={"1s": "ping"}, on={"other": "s"})])
    state = started(d)
    result = send(d, state, "ping", timer_id=state.timers[0].timer_id)
    assert (result.status, result.reason) == (Status.REJECTED, Reason.NO_TRANSITION)
    assert result.state is state


# Failures and purity -----------------------------------------------------------------------------


def test_raising_guard_rejects_and_keeps_state():
    def boom(ctx, event):
        raise RuntimeError("nope")

    d = machine([S("a", on={"go": T("b", guard=boom)}), S("b")])
    state = started(d)
    result = send(d, state, "go")
    assert (result.status, result.reason) == (Status.REJECTED, Reason.HOOK_ERROR)
    assert "guard 'boom'" in result.detail and "RuntimeError: nope" in result.detail
    assert result.state is state


def test_action_that_mutates_then_raises_leaves_input_untouched():
    def mutate_then_fail(ctx, event):
        ctx["items"].append("bad")
        ctx["touched"] = True
        raise ValueError("halfway")

    d = machine([S("a", on={"go": T("b", actions=[mutate_then_fail])}), S("b")])
    state = started(d, {"items": []})
    before = copy.deepcopy(state)
    result = send(d, state, "go")
    assert result.reason is Reason.HOOK_ERROR
    assert state == before
    assert state.context == {"items": []}


def test_in_place_mutation_does_not_leak_into_previous_state():
    def mutate(ctx, event):
        ctx["n"] = ctx.get("n", 0) + 1
        return ctx, []

    d = machine([S("a", on={"go": T("a", actions=[mutate])})])
    s1 = started(d)
    s2 = run(d, s1, "go")
    s3 = run(d, s2, "go")
    assert (s1.context, s2.context, s3.context) == ({}, {"n": 1}, {"n": 2})


@pytest.mark.parametrize(
    ("returned", "message"),
    [
        (None, "must return (context, effects)"),
        (({"a": 1},), "must return (context, effects)"),
        ((["not", "a", "mapping"], []), "non-mapping context"),
        (({}, 5), "non-iterable effects"),
        (({}, ["text"]), "not an Effect"),
        (({}, [StartTimer("t", "i", "e", 0.0, "s")]), "timers are declared with 'after'"),
        (({}, [CancelTimer("t", "i")]), "timers are declared with 'after'"),
    ],
)
def test_invalid_action_results_are_hook_errors(returned, message):
    d = machine([S("a", on={"go": T("b", actions=[lambda ctx, e: returned])}), S("b")])
    result = send(d, started(d), "go")
    assert result.reason is Reason.HOOK_ERROR
    assert message in result.detail


def test_invalid_context_rejects_the_event():
    def validate(ctx):
        if ctx.get("count", 0) > 1:
            raise ValueError("count too high")

    def inc(ctx, event):
        return ctx | {"count": ctx.get("count", 0) + 1}, []

    d = machine([S("a", on={"go": T("a", actions=[inc])})], validate_context=validate)
    state = run(d, started(d), "go")
    result = send(d, state, "go")
    assert (result.status, result.reason) == (Status.REJECTED, Reason.CONTEXT_INVALID)
    assert "count too high" in result.detail
    assert start(d, ev("fsm.start"), {"count": 5}).reason is Reason.CONTEXT_INVALID


def test_rejected_and_ignored_results_carry_no_effects():
    d = machine([S("a", on={"go": T("b", guard=flag("ok"), actions=[lambda c, e: (c, [Effect.notify("x")])])}), S("b")])
    result = send(d, started(d), "go")
    assert result.effects == () and result.microsteps == ()


def test_committed_effects_from_start():
    d = machine([S("a", entry=[lambda c, e: (c, [Effect.notify("hello")])])])
    result = start(d, ev("fsm.start"))
    assert result.status is Status.COMMITTED
    assert result.effects == (Notify("hello", {}),)
    assert result.state.revision == 1
