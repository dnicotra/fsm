"""Event arguments: collected from the callbacks, published, checked before anything runs."""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal, Optional

import pytest
from pydantic import Field
from statemachine.exceptions import InvalidDefinition

from labfsm import (
    Arg,
    ArgumentRejected,
    CommandRejected,
    DistributedStateMachine,
    Monitored,
    State,
    TransitionNotAllowed,
    Tree,
)
from labfsm.runtime import build_meta

TreeFactory = Callable[..., Awaitable[Tree]]


class Mode(enum.Enum):
    FAST = "fast"
    SLOW = "slow"


class Recorder(DistributedStateMachine, domain="ARG", name="rec"):
    """An event whose arguments are spread over several callbacks."""

    idle = State(initial=True)
    running = State()
    start = idle.to(running, cond="gate_open")
    stop = running.to(idle).interrupts()
    pause = running.to.itself(internal=True)

    def __init__(self) -> None:
        self.calls: list[Any] = []
        super().__init__()

    def gate_open(self, gate: bool = True) -> bool:
        return gate

    def before_start(self) -> None:
        self.calls.append("before")

    def on_exit_idle(self) -> None:
        self.calls.append("exit")

    def on_start(
        self,
        run: Annotated[int, Arg(range=(1, 100), unit="#", description="Run number")],
        mode: Mode = Mode.FAST,
        comment: str = "",
    ) -> None:
        self.calls.append((run, mode, comment))

    def on_enter_running(self, run: int | None = None, source: Any = None) -> None:
        self.calls.append(("enter", run))

    async def after_start(self, hold: float = 0.0) -> None:
        await asyncio.sleep(hold)

    def on_stop(self, reason: Literal["done", "bad beam"] = "done") -> None:
        self.calls.append(reason)


async def test_metadata_describes_the_arguments() -> None:
    meta = build_meta("ARG::rec", Recorder)
    assert set(meta.event_args) == {"start", "stop"}  # `pause` runs no entry callback
    run, gate, mode, comment, hold = meta.event_args["start"]
    assert (run.name, run.type, run.required, run.nullable) == ("run", "int", True, False)
    assert (run.range, run.unit, run.description) == ((1, 100), "#", "Run number")
    assert (gate.type, gate.default) == ("bool", True)  # guards take arguments too
    assert (mode.choices, mode.default, mode.required) == (["fast", "slow"], "fast", False)
    assert (comment.type, comment.default) == ("str", "")
    assert (hold.type, hold.default) == ("float", 0.0)
    assert meta.signature("stop") == "stop(reason: 'done' | 'bad beam' = 'done')"
    assert meta.signature("pause") == "pause"


async def test_arguments_are_converted(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Recorder)
    rec = await tree.get("ARG::rec")
    calls = tree.machine("ARG::rec").calls  # type: ignore[attr-defined]
    assert await rec.send("start", run="7", mode="slow") == "running"
    assert calls == ["before", "exit", (7, Mode.SLOW, ""), ("enter", 7)]
    assert rec.meta is not None and rec.meta.signature("start").startswith("start(run: int, ")


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "missing argument 'run' (it takes: run: int, "),
        ({"run": "x"}, "run: input should be a valid integer"),
        ({"run": 0}, "run: 0 is outside range [1, 100]"),
        ({"run": None}, "run: input should be a valid integer"),
        ({"run": 1, "mode": "warp"}, "mode: input should be 'fast' or 'slow', not 'warp'"),
        ({"run": 1, "coment": "typo"}, "unknown argument 'coment'"),
        ({"run": 1, "source": "me"}, "'source' cannot be used"),
        ({"run": 1, "delay": 5}, "'delay' cannot be used"),
    ],
)
async def test_invalid_arguments_are_refused_before_anything_runs(
    tree_factory: TreeFactory, kwargs: dict[str, Any], message: str
) -> None:
    tree = await tree_factory(Recorder)
    rec = await tree.get("ARG::rec")
    with pytest.raises(ArgumentRejected) as err:
        await rec.send("start", **kwargs)
    assert message in str(err.value) and str(err.value).startswith("start: ")
    assert isinstance(err.value, CommandRejected) and isinstance(err.value, ValueError)
    assert tree.machine("ARG::rec").calls == []  # type: ignore[attr-defined]
    assert rec.state == "idle"


async def test_a_disallowed_event_says_so_whatever_its_arguments(
    tree_factory: TreeFactory,
) -> None:
    tree = await tree_factory(Recorder)
    rec = await tree.get("ARG::rec")
    await rec.send("start", run=1)
    with pytest.raises(TransitionNotAllowed):
        await rec.send("start")
    with pytest.raises(TransitionNotAllowed):
        await rec.send("nonsense", x=1)


async def test_a_refused_interrupting_event_interrupts_nothing(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Recorder)
    rec = await tree.get("ARG::rec")
    start = asyncio.create_task(rec.send("start", run=1, hold=0.3))
    await rec.wait_for("running")
    with pytest.raises(ArgumentRejected, match="reason"):
        await rec.send("stop", reason="bored")
    assert not start.done()
    assert await start == "running"
    assert await rec.send("stop", reason="bad beam") == "idle"


async def test_required_depends_on_the_source_state(tree_factory: TreeFactory) -> None:
    class Two(DistributedStateMachine, domain="ARG"):
        a = State(initial=True)
        b = State()
        c = State(final=True)
        go = a.to(b, on="load") | b.to(c)

        def load(self, file: str) -> None: ...

    tree = await tree_factory(Two)
    two = await tree.get("ARG::Two")
    with pytest.raises(ArgumentRejected, match="missing argument 'file'"):
        await two.send("go")
    await two.send("go", file="x")
    assert await two.send("go") == "c"  # not needed from b


async def test_only_the_callbacks_of_the_event_sent_count() -> None:
    class Shared(DistributedStateMachine, domain="ARG"):
        a = State(initial=True)
        b = State()
        one = a.to(b, event="one two")
        back = b.to(a)

        def on_one(self, x: int) -> None: ...

        def on_two(self, y: int) -> None: ...

        def on_exit_b(self, z: int = 0) -> None: ...

    args = build_meta("ARG::Shared", Shared).event_args
    names = {event: [a.name for a in metas] for event, metas in args.items()}
    assert names == {"one": ["x"], "two": ["y"], "back": ["z"]}


async def test_nested_states() -> None:
    class Nested(DistributedStateMachine, domain="ARG"):
        class on(State.Compound):  # type: ignore[name-defined, misc]
            low = State(initial=True)
            high = State()
            up = low.to(high)

            def on_enter_low(self, level: int) -> None: ...

        off = State(initial=True)
        switch_on = off.to(on)
        switch_off = on.to(off)

        def on_enter_on(self, who: str = "") -> None: ...

        def on_exit_high(self, ramp: float) -> None: ...

    sig = Nested.fsm_event_args
    assert sig["switch_on"].required == {"off": {"level"}}  # enters the initial child
    assert list(sig["switch_on"].args) == ["who", "level"]
    # `high` may not be the active child: accepted, not demanded
    assert sig["switch_off"].required == {"on": set()}
    assert list(sig["switch_off"].args) == ["ramp"]
    assert not sig["up"].args


async def test_callbacks_that_take_anything(tree_factory: TreeFactory) -> None:
    class Loose(DistributedStateMachine, domain="ARG"):
        a = State(initial=True)
        go = a.to.itself()
        seen: dict[str, Any] = {}

        def on_go(self, n: int = 0, **kwargs: Any) -> None:
            self.seen = {"n": n, "extra": kwargs["extra"]}

    tree = await tree_factory(Loose)
    loose = await tree.get("ARG::Loose")
    await loose.send("go", n="3", extra=[1])
    assert tree.machine("ARG::Loose").seen == {"n": 3, "extra": [1]}  # type: ignore[attr-defined]
    with pytest.raises(ArgumentRejected, match="n: "):
        await loose.send("go", n="x", extra=1)


async def test_arguments_supplied_by_the_machine_or_taken_by_a_listener(
    tree_factory: TreeFactory,
) -> None:
    class Prepared(DistributedStateMachine, domain="ARG"):
        a = State(initial=True)
        go = a.to.itself()
        user = ""

        def prepare_event(self) -> dict[str, Any]:
            return {"user": "alice"}

        def on_go(self, user: str) -> None:
            self.user = user

    class Listener:
        note = ""

        def on_go(self, note: str) -> None:
            self.note = note

    class Listened(DistributedStateMachine, domain="ARG"):
        a = State(initial=True)
        go = a.to.itself()

        def __init__(self) -> None:
            self.ear = Listener()
            super().__init__(listeners=[self.ear])

    class ClassListened(DistributedStateMachine, domain="ARG"):
        listeners = [Listener]
        a = State(initial=True)
        go = a.to.itself()

        def on_go(self, n: int) -> None: ...

    tree = await tree_factory(Prepared, Listened, ClassListened)
    both = await tree.get("ARG::ClassListened")
    await both.send("go", n=1, note="hi")
    with pytest.raises(ArgumentRejected, match="missing argument 'n'"):
        await both.send("go", note="hi")
    await (await tree.get("ARG::Prepared")).send("go")
    assert tree.machine("ARG::Prepared").user == "alice"  # type: ignore[attr-defined]
    await (await tree.get("ARG::Listened")).send("go", note="hi")
    assert tree.machine("ARG::Listened").ear.note == "hi"  # type: ignore[attr-defined]


async def test_annotations(tree_factory: TreeFactory, caplog: pytest.LogCaptureFixture) -> None:
    class Typed(DistributedStateMachine, domain="ARG"):
        a = State(initial=True)
        go = a.to.itself()

        def on_go(
            self,
            old: Optional[int] = 3,  # noqa: UP045
            values: list[float] = [],  # noqa: B006
            field: Annotated[int, Field(ge=5)] | None = None,
            either: int | str = 0,
            plain=object,  # type: ignore[no-untyped-def]
            limit: float = float("inf"),
        ) -> None: ...

        def after_go(self, later: Missing = 0) -> None: ...  # type: ignore[name-defined]  # noqa: F821

    with caplog.at_level(logging.WARNING, "labfsm"):
        metas = {a.name: a for a in build_meta("ARG::Typed", Typed).event_args["go"]}
    assert (metas["old"].type, metas["old"].nullable, metas["old"].default) == ("int", True, 3)
    assert metas["values"].type == "list"
    assert (metas["field"].type, metas["field"].nullable) == ("int", True)
    assert metas["plain"].type == "any" and isinstance(metas["plain"].default, str)
    assert metas["limit"].default == "inf"
    assert metas["later"].type == "any" and "Missing" in caplog.text  # accepted, unchecked

    tree = await tree_factory(Typed)
    typed = await tree.get("ARG::Typed")
    await typed.send("go", old=None, values=[1, "2"], field=5, either="x", plain={}, later="y")
    for bad in ({"field": 4}, {"values": [1, "x"]}, {"values": 1}, {"limit": None}):
        with pytest.raises(ArgumentRejected, match=next(iter(bad))):
            await typed.send("go", **bad)
    with pytest.raises(ArgumentRejected, match=r"values\[1\]: "):
        await typed.send("go", values=[1, "x"])


def test_rules_cannot_need_arguments() -> None:
    with pytest.raises(InvalidDefinition, match=r"Bad.trip: a .when\(\) rule .* needs 'why'"):

        class Bad(DistributedStateMachine, domain="ARG"):
            on = State(initial=True)
            off = State()
            x = Monitored(float)
            trip = on.to(off).when(x.above(1))
            back = off.to(on)

            def on_trip(self, why: str) -> None: ...

    class Good(DistributedStateMachine, domain="ARG"):
        on = State(initial=True)
        off = State()
        x = Monitored(float)
        trip = on.to(off).when(x.above(1))
        back = off.to(on)

        def on_trip(self, why: str = "rule") -> None: ...


@pytest.mark.parametrize("name", ["timeout", "delay", "send_id", "internal"])
def test_names_that_never_reach_a_callback_are_refused(name: str) -> None:
    scope: dict[str, Any] = {}
    exec(f"def on_go(self, {name}=1): ...", scope)
    with pytest.raises(InvalidDefinition, match=f"argument called '{name}'"):

        class Bad(DistributedStateMachine, domain="ARG"):
            a = State(initial=True)
            go = a.to.itself()
            on_go = scope["on_go"]


async def test_a_subclass_changes_the_arguments() -> None:
    class Child(Recorder, domain="ARG", name="child"):
        def on_start(self, shot: int) -> None: ...  # type: ignore[override]

    names = [a.name for a in build_meta("ARG::child", Child).event_args["start"]]
    assert "shot" in names and "comment" not in names
    assert "comment" in Recorder.fsm_event_args["start"].args
