"""Property tests: random event sequences, random statecharts, and the runtime against a model.

Invariants checked after every step:

- the configuration is valid: every active state's parent is active, an active
  compound state has exactly one active child, a parallel state all its regions;
- the context is valid against the machine's schema;
- no stuck states: a configuration that is not final always has some event to handle;
- every running timer belongs to an active state;
- a refused event changes nothing, a committed one adds exactly one revision;
- the step is deterministic and never mutates its input;
- replaying the committed events from the start gives the same state.
"""

import asyncio
import copy
import itertools
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from fsm.core import (
    ROOT,
    Event,
    Reason,
    StateDef,
    StateKind,
    TransitionDef,
    action,
    allowed_events,
    build_definition,
    guard,
    start,
    step,
)
from fsm.modules import load_machine, validate_definition

from ..core.helpers import assert_valid_configuration

ROOT_DIR = Path(__file__).resolve().parents[2]
ORDER = load_machine(ROOT_DIR / "machines" / "order" / "order.yaml").definition
PROPERTY_SETTINGS = settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])


def check_invariants(definition, before, result, event, *, valid_machine=True):
    state = result.state
    if not result.committed:
        assert state is before, "a refused event must leave the state untouched"
        return
    assert state.revision == before.revision + 1
    assert_valid_configuration(definition, state.configuration)
    if definition.validate_context is not None:
        definition.validate_context(state.context)
    if valid_machine and not definition.in_final_state(state.configuration):
        assert allowed_events(definition, state.configuration), f"stuck in {sorted(state.configuration)}"
    for timer in state.timers:
        assert timer.state in state.configuration, f"timer {timer.timer_id} outlived its state"


def run_sequence(definition, context, actions, ts=1000.0):
    # Machines that fail load-time validation (random ones may) are not held to "no stuck states".
    valid_machine = not validate_definition(definition)
    """Drive ``definition`` with a list of ("event", name, payload) or ("timer", index) actions."""
    result = start(definition, Event("fsm.start", instance_id="p", ts=ts), context)
    if not result.committed:
        return None, []
    state = result.state
    committed = [("start", context)]
    for i, act in enumerate(actions):
        ts += 60.0
        if act[0] == "timer":
            if not state.timers:
                continue
            timer = state.timers[act[1] % len(state.timers)]
            event = Event(timer.event, {}, "p", idempotency_key=timer.timer_id, ts=ts, timer_id=timer.timer_id)
        else:
            event = Event(act[1], act[2], "p", ts=ts)
        snapshot = copy.deepcopy(state)
        result = step(definition, state, event)
        assert state == snapshot, "step mutated its input"
        assert step(definition, state, event) == result, "step is not deterministic"
        check_invariants(definition, state, result, event, valid_machine=valid_machine)
        if result.committed:
            committed.append(("event", event))
            state = result.state
    return state, committed


def replay(definition, committed):
    state = None
    for kind, value in committed:
        if kind == "start":
            state = start(definition, Event("fsm.start", instance_id="p", ts=1000.0), value).state
        else:
            result = step(definition, state, value)
            assert result.committed
            state = result.state
    return state


# The order machine ---------------------------------------------------------------------------------------

ORDER_EVENTS = sorted({t.event for node in ORDER.states.values() for t in node.transitions} | {"bogus"})
order_actions = st.lists(
    st.one_of(
        st.tuples(st.just("event"), st.sampled_from(ORDER_EVENTS), st.just({})),
        st.tuples(st.just("timer"), st.integers(0, 3)),
    ),
    max_size=25,
)
order_contexts = st.fixed_dictionaries({"id": st.just("p"), "items": st.lists(st.sampled_from(["a", "b"]), max_size=2)})


@PROPERTY_SETTINGS
@given(order_contexts, order_actions)
def test_order_machine_invariants_hold_for_any_event_sequence(context, actions):
    state, committed = run_sequence(ORDER, context, actions)
    assert replay(ORDER, committed) == state


# Random statecharts ---------------------------------------------------------------------------------------

ALPHABET = ["a", "b", "c"]


@guard
def flag_set(ctx, event):
    return ctx.get("flag", False)


@action
def toggle(ctx, event):
    return ctx | {"flag": not ctx.get("flag", False)}, []


@action
def count(ctx, event):
    return ctx | {"n": ctx.get("n", 0) + 1}, []


@st.composite
def statecharts(draw):
    names = (f"s{i}" for i in itertools.count())
    nodes = []  # (name, kind, depth)

    def state(depth, kind=None):
        name = next(names)
        if kind is None:
            options = ["atomic", "atomic", "final", "compound", "parallel"] if depth < 3 else ["atomic", "final"]
            kind = draw(st.sampled_from(options))
        nodes.append((name, kind))
        if kind == "compound":
            children = [state(depth + 1) for _ in range(draw(st.integers(1, 3)))]
            initial = draw(st.sampled_from([c["name"] for c in children]))
            return {"name": name, "states": children, "initial": initial}
        if kind == "parallel":
            regions = [state(depth + 1, "compound") for _ in range(draw(st.integers(2, 3)))]
            return {"name": name, "states": regions, "type": "parallel"}
        return {"name": name, "final": kind == "final"}

    top = [state(0) for _ in range(draw(st.integers(1, 3)))]
    all_names = [n for n, _ in nodes]
    composite = [n for n, k in nodes if k in ("compound", "parallel")]
    on, after = {}, {}
    for name, kind in nodes:
        if kind == "final":
            continue
        events = ALPHABET + [f"done.state.{c}" for c in composite]
        transitions = {}
        for _ in range(draw(st.integers(0, 3))):
            event = draw(st.sampled_from(events))
            target = draw(st.one_of(st.none(), st.sampled_from(all_names)))
            transitions.setdefault(event, []).append(TransitionDef(
                to=target,
                guard=draw(st.sampled_from([None, None, flag_set])),
                actions=draw(st.lists(st.sampled_from([toggle, count]), max_size=2)),
            ))
        on[name] = transitions
        if draw(st.integers(0, 4)) == 0:
            after[name] = {draw(st.sampled_from(["10s", "1m"])): draw(st.sampled_from(ALPHABET))}

    def build(spec):
        return StateDef(
            name=spec["name"],
            states=[build(c) for c in spec.get("states", [])],
            initial=spec.get("initial"),
            type=spec.get("type"),
            final=spec.get("final", False),
            on=on.get(spec["name"], {}),
            after=after.get(spec["name"], {}),
        )

    initial = draw(st.sampled_from([s["name"] for s in top]))
    return build_definition(machine="random", version=1, initial=initial, states=[build(s) for s in top])


random_actions = st.lists(
    st.one_of(
        st.tuples(st.just("event"), st.sampled_from(ALPHABET), st.just({})),
        st.tuples(st.just("timer"), st.integers(0, 3)),
    ),
    max_size=20,
)


@PROPERTY_SETTINGS
@given(statecharts(), random_actions, st.booleans())
def test_random_statecharts_keep_valid_configurations(definition, actions, flag):
    state, committed = run_sequence(definition, {"flag": flag}, actions)
    if state is None:  # start itself can be refused, e.g. done events that never settle
        return
    assert replay(definition, committed) == state


@PROPERTY_SETTINGS
@given(statecharts())
def test_random_statecharts_start_in_a_valid_configuration(definition):
    result = start(definition, Event("fsm.start", instance_id="p"), {})
    if result.committed:
        assert_valid_configuration(definition, result.state.configuration)
    else:
        assert result.reason is Reason.TOO_MANY_MICROSTEPS
    assert all(definition.states[s].kind is not StateKind.FINAL or definition.states[s].parent != ROOT
               or definition.in_final_state(result.state.configuration) for s in result.state.configuration)


# The runtime against a model -------------------------------------------------------------------------------

sends = st.lists(
    st.tuples(st.sampled_from(["inc", "inc", "nope"]), st.one_of(st.none(), st.sampled_from(["k1", "k2", "k3"]))),
    max_size=15,
)


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(sends)
def test_runtime_matches_a_model_with_idempotency_keys(events):
    """Committing through the runtime equals applying each first use of a key once, in order."""
    from tests.runtime.helpers import Harness

    seen, expected = set(), 0
    for name, key in events:
        if key is not None and key in seen:
            continue
        if name == "inc":
            expected += 1
            if key is not None:
                seen.add(key)

    async def run():
        async with Harness().runtime() as rt:
            await rt.create("counter", instance_id="c")
            for name, key in events:
                await rt.send("c", name, idempotency_key=key)
            await rt.settle()
            view = await rt.get("c")
            history = await rt.history("c")
        return view, history

    view, history = asyncio.run(run())
    assert view.context.get("n", 0) == expected
    assert view.revision == expected + 1 == len(history)
