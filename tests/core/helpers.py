"""Test helpers: the order machine from DESIGN.md built in Python, and invariant checks."""

from __future__ import annotations

from fsm.core import (
    ROOT,
    Effect,
    Event,
    InstanceState,
    MachineDefinition,
    StateDef,
    StateKind,
    StepResult,
    TransitionDef,
    action,
    build_definition,
    guard,
    start,
    step,
)

S = StateDef
T = TransitionDef

ORDER_ID = "order-1"
T0 = 1_700_000_000.0  # a fixed event timestamp


# Hooks, as in DESIGN.md (machines/order/hooks.py) ------------------------------------


@guard
def has_items(ctx, event) -> bool:
    return len(ctx.get("items", [])) > 0


@action
def stamp_submitted(ctx, event):
    return ctx | {"submitted_at": event.ts}, []


@action
def notify_customer(ctx, event):
    return ctx, [Effect.notify("order.completed", {"id": ctx["id"]})]


def order_machine(on_unhandled: str = "reject") -> MachineDefinition:
    """The order machine from DESIGN.md, state for state."""
    return build_definition(
        machine="order",
        version=4,
        initial="open",
        on_unhandled=on_unhandled,  # type: ignore[arg-type]
        initial_context={"id": ORDER_ID, "items": []},
        states=[
            S(
                "open",
                initial="draft",
                on={"cancel": "cancelled"},
                states=[
                    S("draft", on={"submit": T("submitted", guard=has_items, actions=[stamp_submitted])}),
                    S(
                        "submitted",
                        after={"48h": "expire"},
                        on={"approve": "fulfilment", "reject": "rejected", "expire": "expired"},
                    ),
                ],
            ),
            S(
                "fulfilment",
                type="parallel",
                on={"done.state.fulfilment": T("completed", actions=[notify_customer])},
                states=[
                    S(
                        "payment",
                        initial="pending",
                        states=[S("pending", on={"paid": "settled"}), S("settled", final=True)],
                    ),
                    S(
                        "shipping",
                        initial="packing",
                        states=[
                            S("packing", on={"shipped": "in_transit"}),
                            S("in_transit", on={"delivered": "delivered"}),
                            S("delivered", final=True),
                        ],
                    ),
                ],
            ),
            S("completed", final=True),
            S("rejected", final=True),
            S("cancelled", final=True),
            S("expired", final=True),
        ],
    )


# Driving a machine -------------------------------------------------------------------


def ev(name: str, payload=None, *, ts: float = T0, timer_id: str | None = None, instance_id: str = ORDER_ID) -> Event:
    return Event(name=name, payload=payload or {}, instance_id=instance_id, ts=ts, timer_id=timer_id)


def started(definition: MachineDefinition, context=None, *, ts: float = T0) -> InstanceState:
    result = start(definition, ev("fsm.start", ts=ts), context)
    assert result.committed, result
    assert_valid_configuration(definition, result.state.configuration)
    return result.state


def send(definition: MachineDefinition, state: InstanceState, name: str, payload=None, **kw) -> StepResult:
    result = step(definition, state, ev(name, payload, **kw))
    if result.committed:
        assert_valid_configuration(definition, result.state.configuration)
    return result


def run(definition: MachineDefinition, state: InstanceState, *names: str) -> InstanceState:
    for name in names:
        result = send(definition, state, name)
        assert result.committed, result
        state = result.state
    return state


def assert_valid_configuration(definition: MachineDefinition, configuration: frozenset[str]) -> None:
    """Every active state's parent is active, an active compound state has exactly one
    active child, and an active parallel state has every region active."""
    assert ROOT not in configuration
    states = definition.states
    for name in configuration:
        parent = states[name].parent
        assert parent == ROOT or parent in configuration, f"{name} active without its parent {parent}"
    for name in (ROOT, *configuration):
        node = states[name]
        active = [c for c in node.children if c in configuration]
        if node.kind is StateKind.COMPOUND:
            assert len(active) == 1, f"compound {name} has active children {active}"
        elif node.kind is StateKind.PARALLEL:
            assert active == list(node.children), f"parallel {name} has active regions {active}"
