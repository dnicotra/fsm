from datetime import timedelta

import pytest

from fsm.core import ROOT, DefinitionError, StateDef, StateKind, TransitionDef, build_definition, parse_duration

from .helpers import has_items, order_machine

S = StateDef
T = TransitionDef


def build(states, initial=None, **kw):
    return build_definition(machine="m", version=1, initial=initial or states[0].name, states=states, **kw)


def problems(states, initial=None, **kw) -> str:
    with pytest.raises(DefinitionError) as info:
        build(states, initial, **kw)
    return "\n".join(info.value.problems)


# The order machine compiles to the expected tree -------------------------------------


def test_order_machine_kinds_and_tree():
    d = order_machine()
    kinds = {name: node.kind for name, node in d.states.items() if name != ROOT}
    assert kinds["open"] is StateKind.COMPOUND
    assert kinds["draft"] is StateKind.ATOMIC
    assert kinds["fulfilment"] is StateKind.PARALLEL
    assert kinds["payment"] is StateKind.COMPOUND
    assert kinds["completed"] is StateKind.FINAL
    assert d.initial == "open"
    assert d.root.children == ("open", "fulfilment", "completed", "rejected", "cancelled", "expired")
    assert d.states["settled"].ancestors == ("payment", "fulfilment", ROOT)
    assert d.is_descendant("settled", "fulfilment")
    assert not d.is_descendant("fulfilment", "fulfilment")


def test_document_order_is_preorder():
    d = order_machine()
    by_order = sorted((n for n in d.states if n != ROOT), key=lambda n: d.states[n].order)
    assert by_order[:5] == ["open", "draft", "submitted", "fulfilment", "payment"]


def test_transitions_and_timers_are_compiled():
    d = order_machine()
    (submit,) = d.states["draft"].transitions
    assert (submit.source, submit.event, submit.target) == ("draft", "submit", "submitted")
    assert submit.guard is not None and submit.guard.name == "has_items" and submit.guard.fn is has_items
    assert [a.name for a in submit.actions] == ["stamp_submitted"]
    (timer,) = d.states["submitted"].after
    assert (timer.delay, timer.event, timer.label) == (48 * 3600, "expire", "48h")
    orders = [t.order for n in d.states for t in d.states[n].transitions]
    assert len(set(orders)) == len(orders)


def test_definition_is_immutable():
    d = order_machine()
    with pytest.raises(TypeError):
        d.states["x"] = d.root  # type: ignore[index]
    with pytest.raises(AttributeError):
        d.version = 5  # type: ignore[misc]


def test_list_of_transitions_keeps_declared_order():
    d = build([S("a", on={"go": [T("b", guard=has_items), T("c")]}), S("b"), S("c")])
    assert [t.target for t in d.states["a"].transitions] == ["b", "c"]


# Structural validation ------------------------------------------------------------------


def test_duplicate_state_names():
    assert "used more than once" in problems([S("a", initial="x", states=[S("x")]), S("x")])


def test_reserved_and_empty_names():
    assert "invalid state name" in problems([S(ROOT)], initial=ROOT)
    assert "invalid state name" in problems([S("a"), S("")])


def test_initial_must_be_top_level():
    assert "not a top-level state" in problems([S("a", initial="b", states=[S("b")])], initial="b")


def test_unknown_target():
    assert "unknown state 'nowhere'" in problems([S("a", on={"go": "nowhere"})])


def test_compound_needs_initial_child():
    assert "must name its initial child" in problems([S("a", states=[S("b")])])
    assert "is not one of its children" in problems([S("a", initial="c", states=[S("b")]), S("c")])


def test_atomic_cannot_name_initial():
    assert "atomic state 'a' cannot name an initial child" in problems([S("a", initial="a")])


def test_parallel_regions_must_be_compound():
    msg = problems([S("p", type="parallel", states=[S("r1")])])
    assert "region 'r1' of parallel state 'p' must be a compound state" in msg


def test_parallel_needs_regions_and_no_initial():
    assert "needs at least one region" in problems([S("p", type="parallel")])
    region = S("r", initial="x", states=[S("x")])
    assert "cannot name an initial child" in problems([S("p", type="parallel", initial="r", states=[region])])


def test_final_states_have_no_children_transitions_or_timers():
    msg = problems([S("f", final=True, states=[S("x")], on={"go": "f"}, after={"1s": "go"})])
    assert "cannot have child states" in msg
    assert "cannot have outgoing transitions" in msg
    assert "cannot have timers" in msg


def test_bad_hooks_and_timers():
    msg = problems([S("a", on={"go": T("a", guard="not callable")}, after={"soon": "go"})])  # type: ignore[arg-type]
    assert "guard: hook must be callable" in msg
    assert "invalid duration 'soon'" in msg


def test_unknown_policy_and_type():
    assert "on_unhandled" in problems([S("a")], on_unhandled="explode")
    assert "unknown type 'sequential'" in problems([S("a", type="sequential")])  # type: ignore[arg-type]


def test_all_problems_are_reported_together():
    with pytest.raises(DefinitionError) as info:
        build([S("a", on={"x": "nope", "y": "nada"}), S("a")])
    assert len(info.value.problems) == 3
    assert "invalid machine 'm'" in str(info.value)


# Durations ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("48h", 172800), ("1h30m", 5400), ("500ms", 0.5), ("2d", 172800), ("1.5s", 1.5), (10, 10.0),
     (timedelta(minutes=2), 120)],
)
def test_parse_duration(value, seconds):
    assert parse_duration(value) == seconds


@pytest.mark.parametrize("value", ["", "h", "10", "10x", "1h 30m", "-1s", "0s", 0, True, None])
def test_parse_duration_rejects(value):
    with pytest.raises(ValueError):
        parse_duration(value)
