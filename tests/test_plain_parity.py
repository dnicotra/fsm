"""A DistributedStateMachine without domain features behaves exactly like StateMachine.

Each scenario is a representative example from python-statemachine's documentation,
built once on ``StateMachine`` and once on ``DistributedStateMachine``; both must produce
the same observable behaviour.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from statemachine import State, StateMachine
from statemachine.exceptions import TransitionNotAllowed

from statemachine_dist import DistributedStateMachine

BASES = [StateMachine, DistributedStateMachine]


def traffic_light(base: type) -> type:
    class TrafficLight(base):  # type: ignore[misc, valid-type]
        green = State(initial=True)
        yellow = State()
        red = State()

        cycle = green.to(yellow) | yellow.to(red) | red.to(green)
        slowdown = green.to(yellow)
        stop = yellow.to(red)
        go = red.to(green)

        def __init__(self) -> None:
            self.trace: list[str] = []
            super().__init__()

        def before_cycle(self, event: str, source: State, target: State) -> str:
            self.trace.append(f"before {event} {source.id}->{target.id}")
            return f"Running {event} from {source.id} to {target.id}"

        def on_enter_red(self) -> None:
            self.trace.append("don't move")

        def on_exit_red(self) -> None:
            self.trace.append("go ahead")

    return TrafficLight


def campaign(base: type) -> type:
    class Campaign(base):  # type: ignore[misc, valid-type]
        draft = State(initial=True)
        producing = State()
        closed = State(final=True)

        add_job = draft.to(draft) | producing.to(producing)
        produce = draft.to(producing, cond="has_budget")
        deliver = producing.to(closed, validators="check_quality")

        def __init__(self, budget: int = 0) -> None:
            self.budget = budget
            self.jobs = 0
            super().__init__()

        def has_budget(self) -> bool:
            return self.budget > 0

        def check_quality(self, quality: int = 0) -> None:
            if quality < 5:
                raise ValueError("quality too low")

        def on_add_job(self, n: int = 1) -> None:
            self.jobs += n

    return Campaign


def orders(base: type) -> type:
    class OrderControl(base):  # type: ignore[misc, valid-type]
        waiting_for_payment = State(initial=True)
        processing = State()
        shipping = State()
        completed = State(final=True)

        add_to_order = waiting_for_payment.to(waiting_for_payment)
        receive_payment = waiting_for_payment.to(
            processing, cond="payments_enough"
        ) | waiting_for_payment.to(waiting_for_payment, unless="payments_enough")
        process_order = processing.to(shipping, cond="payment_received")
        ship_order = shipping.to(completed)

        def __init__(self) -> None:
            self.order_total = 0
            self.payments: list[float] = []
            self.payment_received = False
            super().__init__()

        def payments_enough(self, amount: float) -> bool:
            return sum(self.payments) + amount >= self.order_total

        def before_add_to_order(self, amount: float) -> float:
            self.order_total += amount
            return self.order_total

        def before_receive_payment(self, amount: float) -> float:
            self.payments.append(amount)
            return amount

        def after_receive_payment(self) -> None:
            self.payment_received = True

    return OrderControl


@pytest.mark.parametrize("base", BASES)
def test_traffic_light_cycle_and_callbacks(base: type) -> None:
    sm = traffic_light(base)()
    assert sm.configuration_values == {"green"}
    assert sm.send("cycle") == "Running cycle from green to yellow"
    sm.cycle()
    assert "red" in sm.configuration_values
    sm.cycle()
    assert sm.green.is_active
    assert sm.trace == [
        "before cycle green->yellow",
        "before cycle yellow->red",
        "don't move",
        "before cycle red->green",
        "go ahead",
    ]
    assert sorted(e.id for e in sm.allowed_events) == ["cycle", "slowdown"]
    with pytest.raises(TransitionNotAllowed):
        sm.send("stop")
    with pytest.raises(sm.TransitionNotAllowed):
        sm.go()


@pytest.mark.parametrize("base", BASES)
def test_guards_validators_and_finals(base: type) -> None:
    poor = campaign(base)(budget=0)
    with pytest.raises(TransitionNotAllowed):
        poor.produce()
    sm = campaign(base)(budget=10)
    sm.add_job(n=3)
    assert sm.jobs == 3
    sm.produce()
    with pytest.raises(ValueError, match="quality"):
        sm.deliver(quality=1)
    assert sm.producing.is_active
    sm.deliver(quality=9)
    assert sm.closed.is_active and sm.is_terminated


@pytest.mark.parametrize("base", BASES)
def test_order_control_dependency_injection(base: type) -> None:
    sm = orders(base)()
    sm.add_to_order(3)
    sm.add_to_order(7)
    sm.receive_payment(4)
    assert sm.waiting_for_payment.is_active
    sm.receive_payment(6)
    assert sm.processing.is_active
    sm.process_order()
    sm.ship_order()
    assert sm.completed.is_active and sm.order_total == 10 and sm.payments == [4, 6]


@pytest.mark.parametrize("base", BASES)
def test_listeners(base: type) -> None:
    seen: list[tuple[str, str, str]] = []

    class Spy:
        def after_transition(self, event: str, source: State, target: State) -> None:
            seen.append((event, source.id, target.id))

    sm = traffic_light(base)()
    sm.add_listener(Spy())
    sm.cycle()
    sm.cycle()
    assert seen == [("cycle", "green", "yellow"), ("cycle", "yellow", "red")]


@pytest.mark.parametrize("base", BASES)
def test_async_callbacks(base: type) -> None:
    class AsyncMachine(base):  # type: ignore[misc, valid-type]
        idle = State(initial=True)
        busy = State()
        start = idle.to(busy)
        stop = busy.to(idle)

        async def on_start(self, job: str = "") -> str:
            await asyncio.sleep(0)
            return f"started {job}"

    async def run() -> list[Any]:
        sm = AsyncMachine()
        await sm.activate_initial_state()
        out = [await sm.send("start", job="x")]
        out.append(sorted(sm.configuration_values))
        try:
            await sm.send("start")
        except TransitionNotAllowed:
            out.append("rejected")
        return out

    assert asyncio.run(run()) == ["started x", ["busy"], "rejected"]


@pytest.mark.parametrize("base", BASES)
def test_diagrams_render_the_same(base: type) -> None:
    plain = format(traffic_light(StateMachine), "mermaid")
    dist = format(traffic_light(base), "mermaid")
    assert plain == dist
    sm = traffic_light(base)()
    sm.cycle()
    assert "yellow:::active" in format(sm, "mermaid")


def test_unknown_event_and_model() -> None:
    sm = traffic_light(DistributedStateMachine)()
    with pytest.raises(TransitionNotAllowed):
        sm.send("no_such_event")
    assert sm.model is not None
    assert "TrafficLight" in repr(sm)
