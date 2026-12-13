"""Property test: whatever the children do, once the tree is quiet the parent is in the
state its rules demand and no automatic transition is still enabled."""

from __future__ import annotations

import asyncio

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from statemachine import State

from statemachine_dist import (
    Children,
    DistributedStateMachine,
    TransitionNotAllowed,
    Tree,
    instance,
)

N_KIDS = 3


class Kid(DistributedStateMachine, domain="SW"):
    a = State(initial=True)
    b = State()
    c = State()
    to_a = b.to(a) | c.to(a)
    to_b = a.to(b) | c.to(b)
    to_c = a.to(c) | b.to(c)


class Monitor(DistributedStateMachine, domain="MON"):
    ok = State(initial=True)
    warn = State()
    alarm = State()
    kids = Children(f"SW::k{{0..{N_KIDS - 1}}}")
    to_alarm = (ok.to(alarm) | warn.to(alarm)).when(kids.any("c"))
    to_warn = (ok.to(warn) | alarm.to(warn)).when(kids.any("b") & ~kids.any("c"))
    to_ok = (warn.to(ok) | alarm.to(ok)).when(kids.all("a"))


def expected(states: list[str]) -> str:
    if "c" in states:
        return "alarm"
    if "b" in states:
        return "warn"
    return "ok"


steps = st.lists(
    st.tuples(
        st.integers(0, N_KIDS - 1),
        st.sampled_from(["to_a", "to_b", "to_c"]),
        st.sampled_from(["none", "yield", "settle"]),
    ),
    min_size=1,
    max_size=25,
)


async def scenario(moves: list[tuple[int, str, str]]) -> None:
    tree = Tree.local(
        Monitor, *[instance(Kid, name=f"k{i}") for i in range(N_KIDS)], hb_interval=0.5
    )
    async with tree:
        kids = [await tree.get(f"SW::k{i}") for i in range(N_KIDS)]
        monitor = await tree.get("MON::Monitor")
        pending = []
        for idx, event, pause in moves:
            fut = asyncio.ensure_future(kids[idx].send(event))
            pending.append(fut)
            # interleave: fire back to back, yield once, or let the tree react fully
            if pause == "yield":
                await asyncio.sleep(0)
            elif pause == "settle":
                await asyncio.gather(*pending, return_exceptions=True)
                await tree.settle(quiet=0.02)
        for fut in pending:
            try:
                await fut
            except TransitionNotAllowed:
                pass
        await tree.settle(quiet=0.03)
        truth = [tree.machine(f"SW::k{i}").state_name for i in range(N_KIDS)]  # type: ignore[attr-defined]
        host = tree.host("MON::Monitor")
        machine = tree.machine("MON::Monitor")
        assert monitor.state == expected(truth), (truth, monitor.state)
        assert host.rules.enabled(machine, machine.active_state_ids) is None  # type: ignore[attr-defined]
        assert host.rule_errors == []


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(steps)
def test_parent_consistent_with_rules_after_quiescence(moves: list[tuple[int, str, str]]) -> None:
    asyncio.run(scenario(moves))
