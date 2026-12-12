import pytest

from fsm.core import StateDef, TransitionDef, build_definition
from fsm.modules import reachable_states, validate_definition
from fsm.modules.validate import main

from ..core.helpers import order_machine
from .helpers import LAMP_HOOKS, LAMP_SPEC, write_module

S = StateDef
T = TransitionDef


def machine(states, initial=None, **kw):
    return build_definition(machine="m", version=kw.pop("version", 1), initial=initial or states[0].name,
                            states=states, **kw)


def problems(d):
    """Problems other than dead ends; most machines here are too small to avoid them."""
    return [p for p in validate_definition(d) if "dead end" not in p]


def test_order_machine_is_valid():
    d = order_machine()
    assert problems(d) == []
    assert reachable_states(d) == set(d.states) - {"#root"}


def test_unreachable_states_are_reported():
    d = machine([S("a", on={"go": "b"}), S("b"), S("island", on={"go": "a"})])
    assert problems(d) == ["state 'island' is unreachable from the initial state"]


def test_non_initial_children_need_a_transition():
    d = machine([S("p", initial="x", states=[S("x"), S("y")])])
    assert problems(d) == ["state 'y' is unreachable from the initial state"]


def test_targeting_a_parent_reaches_its_initial_child():
    # p becomes active first as the ancestor of y; later it is a target itself,
    # and its default entry reaches x.
    d = machine([
        S("start", on={"to_y": "y"}),
        S("p", initial="x", states=[S("x"), S("y", on={"back": "p"})]),
    ])
    assert problems(d) == []


def test_targeting_inside_a_parallel_state_reaches_the_other_regions():
    d = machine([
        S("start", on={"go": "r2b"}),
        S("par", type="parallel", states=[
            S("r1", initial="r1a", states=[S("r1a")]),
            S("r2", initial="r2a", states=[S("r2a"), S("r2b")]),
        ]),
    ])
    assert reachable_states(d) == {"start", "par", "r1", "r1a", "r2", "r2b"}
    assert problems(d) == ["state 'r2a' is unreachable from the initial state"]


def test_dead_ends_are_reported():
    d = machine([S("a", on={"go": "b"}), S("b"), S("c", final=True)], )
    assert "state 'b' is a dead end: it is not final, and no event leaves it" in validate_definition(d)


def test_a_transition_on_an_ancestor_is_a_way_out():
    d = machine([
        S("p", initial="x", on={"leave": "done"}, states=[S("x")]),
        S("done", final=True),
    ])
    assert validate_definition(d) == []


def test_timer_events_must_be_handled_by_the_state_or_an_ancestor():
    d = machine([
        S("p", initial="a", on={"tick": "p"}, states=[S("a", after={"1s": "tick"})]),
    ])
    assert problems(d) == []
    d = machine([S("a", after={"1s": "tock", "2s": "tick"}, on={"tick": "a"})])
    assert problems(d) == [
        "state 'a': timer 1s sends 'tock', which neither the state nor its ancestors handle"
    ]


def test_done_events_must_name_compound_or_parallel_states():
    d = machine([
        S("p", initial="f", on={"done.state.pp": "z", "done.state.f": "z", "done.state.p": "z"},
          states=[S("f", final=True)]),
        S("z"),
    ])
    assert problems(d) == [
        "state 'p' handles 'done.state.pp', but 'pp' is not a compound or parallel state",
        "state 'p' handles 'done.state.f', but 'f' is not a compound or parallel state",
    ]


def test_migrations_must_come_from_older_versions():
    d = machine([S("a")], version=2, migrations={1: lambda c, x: (c, x), 2: lambda c, x: (c, x)})
    assert problems(d) == ["migrate_from_2: migrations must start from an older version than 2"]


def test_initial_context_is_checked_against_the_validator():
    def validate(ctx):
        if "id" not in ctx:
            raise ValueError("id is required")

    d = machine([S("a")], validate_context=validate)
    assert problems(d) == ["initial_context does not match context_schema: id is required"]
    assert problems(machine([S("a")], validate_context=validate, initial_context={"id": 1})) == []


# fsm-lint ---------------------------------------------------------------------------------------


def test_lint_passes_on_the_repository_machines(capsys):
    assert main(["machines"]) == 0
    assert "ok    order v4" in capsys.readouterr().out


def test_lint_fails_on_a_bad_module(tmp_path, capsys):
    write_module(tmp_path, "good", LAMP_SPEC, LAMP_HOOKS)
    write_module(tmp_path, "bad", LAMP_SPEC.replace("version: 1", "version: 2"))  # no hooks.py
    assert main([str(tmp_path)]) == 1
    out = capsys.readouterr()
    assert "ok    lamp v1" in out.out
    assert "hooks module hooks.py not found" in out.err


def test_lint_rejects_the_same_version_twice(tmp_path, capsys):
    write_module(tmp_path, "lamp", LAMP_SPEC, LAMP_HOOKS)
    write_module(tmp_path, "lamp", LAMP_SPEC, spec_file="copy.yaml")
    assert main([str(tmp_path / "lamp")]) == 1
    assert "lamp v1 is also defined in" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["missing", "empty"])
def test_lint_fails_on_missing_or_empty_paths(tmp_path, capsys, name):
    (tmp_path / "empty").mkdir()
    assert main([str(tmp_path / name)]) == 1
