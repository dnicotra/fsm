"""Three-valued predicate logic: rules never fire on stale information.

Soundness property: whenever a predicate evaluates to a definite value while some
relationships are UNKNOWN (or some parameters stale), it has that same value for *every*
possible true state of the unknown parts.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
from statemachine import State

from statemachine_dist import Child, Children, DistributedStateMachine
from statemachine_dist.machine import binding
from statemachine_dist.messages import ParamValue
from statemachine_dist.proxies import UNKNOWN, ChildProxy, ChildrenProxy
from statemachine_dist.rules import Predicate

STATES = ["a", "b", "DEAD"]


class Holder(DistributedStateMachine, domain="T"):
    idle = State(initial=True)
    busy = State()
    go = idle.to(busy)
    back = busy.to(idle)
    x = Child("K::x")
    y = Child("K::y")
    kids = Children("K::k{0..2}")


def fake_remote(state: str, level: float | None, quality: str) -> Any:
    return SimpleNamespace(
        state=state,
        alive=state != "DEAD",
        synced=state not in ("DEAD", UNKNOWN),
        params={"level": ParamValue(value=level, quality=quality)},
        meta=None,
    )


def install(machine: Holder, world: dict[str, Any]) -> None:
    b = binding(machine)

    def child(name: str) -> ChildProxy:
        return ChildProxy(world[name], name, "T::Holder", lambda: None, lambda n: False)

    b._proxies = {
        "x": child("K::x"),
        "y": child("K::y"),
        "kids": ChildrenProxy([child(f"K::k{i}") for i in range(3)]),
    }


x, y, kids = (
    Holder.smd_relationships["x"],
    Holder.smd_relationships["y"],
    Holder.smd_relationships["kids"],
)

atoms: list[Predicate] = [
    x.is_("a"),
    y.is_("b"),
    x.is_dead(),
    y.is_dead(),
    kids.any("a"),
    kids.all("b"),
    kids.none("a"),
    kids.count("a") >= 2,
    x.params.level.above(5),
]


def trees() -> st.SearchStrategy[Predicate]:
    leaf = st.sampled_from(atoms)
    return st.recursive(
        leaf,
        lambda inner: st.one_of(
            st.tuples(inner, inner).map(lambda t: t[0] | t[1]),
            st.tuples(inner, inner).map(lambda t: t[0] & t[1]),
            inner.map(lambda p: ~p),
        ),
        max_leaves=6,
    )


names = ["K::x", "K::y", "K::k0", "K::k1", "K::k2"]


@settings(max_examples=300, deadline=None)
@given(
    trees(),
    st.lists(st.sampled_from([*STATES, UNKNOWN]), min_size=5, max_size=5),
    st.sampled_from(["ok", "stale"]),
    st.floats(0, 10),
)
def test_definite_answers_hold_for_every_completion(
    pred: Predicate, states: list[str], quality: str, level: float
) -> None:
    machine = Holder()
    world = {n: fake_remote(s, level, quality) for n, s in zip(names, states, strict=True)}
    install(machine, world)
    verdict = pred.evaluate(machine)
    if verdict is None:
        return
    unknown = [n for n in names if world[n].state == UNKNOWN]
    for combo in itertools.product(STATES, repeat=len(unknown)):
        for q, lv in [("ok", 0.0), ("ok", 10.0)] if quality != "ok" else [(quality, level)]:
            full = {n: fake_remote(world[n].state, lv, q) for n in names}
            for n, s in zip(unknown, combo, strict=True):
                full[n] = fake_remote(s, lv, q)
            install(machine, full)
            assert pred.evaluate(machine) is verdict, (pred.describe(), states, combo)
    install(machine, world)
    assert pred(machine) is (verdict is True)


def test_negation_of_stale_is_unknown() -> None:
    machine = Holder()
    world = {n: fake_remote(UNKNOWN, None, "stale") for n in names}
    install(machine, world)
    for p in atoms:
        assert p.evaluate(machine) is None or p.describe().endswith("is_dead()")
        assert (~p).evaluate(machine) is (
            None if p.evaluate(machine) is None else not p.evaluate(machine)
        )
        assert not (~p)(machine) or p.evaluate(machine) is False
