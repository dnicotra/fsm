"""An event queued by a callback (``self.send(...)`` in an ``after_`` hook) that fails: the
transition that queued it happened, so its state is published, and the error names the
queued event."""

from __future__ import annotations

import pytest
from statemachine import State

from labfsm import (
    Child,
    CommandRejected,
    DistributedStateMachine,
    RemoteError,
    Setting,
    TransitionNotAllowed,
    Tree,
    predicate,
)
from labfsm.messages import StateMsg
from labfsm.testing import TreeFactory


class Board(DistributedStateMachine, domain="BRD"):
    absent = State(initial=True)
    found = State()
    ready = State()

    present = Setting(bool, default=False)
    follow_up = Setting(str, default="read_firmware")

    board_found = absent.to(found).when(predicate(lambda m: bool(m.present), "present"))
    find = absent.to(found)
    read_firmware = found.to(ready)
    check = found.to(ready)
    guarded = found.to(ready, cond="never")
    ask_helper = found.to(ready)
    lost = found.to(absent) | ready.to(absent)

    helper = Child("HLP::Helper")

    def never(self) -> bool:
        return False

    def after_board_found(self) -> None:
        self.send(self.follow_up)

    async def after_find(self) -> None:
        await self.send(self.follow_up)

    def on_read_firmware(self) -> None:
        raise RuntimeError("no firmware")

    def after_check(self) -> None:
        raise RuntimeError("bad checksum")

    async def on_ask_helper(self) -> None:
        await self.helper.send("stop")


class Helper(DistributedStateMachine, domain="HLP"):
    idle = State(initial=True)
    busy = State()
    start = idle.to(busy)
    stop = busy.to(idle)


def record(tree: Tree, domain: str) -> list[StateMsg]:
    """Every state publication of a domain."""
    seen: list[StateMsg] = []
    tree.runtimes[domain].on_state_change(seen.append)
    return seen


def errors(tree: Tree, name: str) -> list[str]:
    return [r.message for r in tree.host(name).local_log if r.level == "error"]


FAILURES = [
    # queued event, state it leaves the machine in, what the error says
    ("read_firmware", "found", "RuntimeError: no firmware"),
    ("check", "ready", "RuntimeError: bad checksum"),  # fails after entering its target
    ("guarded", "found", "TransitionNotAllowed: Can't Guarded when in Found."),
    ("board_found", "found", "TransitionNotAllowed: Can't Board found when in Found."),
    ("ask_helper", "found", "TransitionNotAllowed: Can't Stop when in Idle."),
]


@pytest.mark.parametrize(("queued", "state", "error"), FAILURES)
async def test_after_a_rule(tree_factory: TreeFactory, queued: str, state: str, error: str) -> None:
    tree = await tree_factory(Board, Helper, user="alice")
    board = await tree.get("BRD::Board")
    await board.params.follow_up.set(queued)
    seen = record(tree, "BRD")
    await board.params.present.set(True)
    await board.wait_for(state)
    await tree.settle()
    assert seen[-1].state == state
    assert (seen[0].event, seen[0].source, seen[0].sender) == ("board_found", "absent", "rule")
    assert errors(tree, "BRD::Board") == [
        f"event {queued!r} (queued during automatic 'board_found') failed: {error}"
    ]
    assert not tree.host("BRD::Board").rules_halted


@pytest.mark.parametrize(("queued", "state", "error"), FAILURES)
async def test_after_a_command(
    tree_factory: TreeFactory, queued: str, state: str, error: str
) -> None:
    tree = await tree_factory(Board, Helper, user="alice")
    board = await tree.get("BRD::Board")
    await board.params.follow_up.set(queued)
    seen = record(tree, "BRD")
    kind, text = error.split(": ", 1)
    expected = TransitionNotAllowed if kind == "TransitionNotAllowed" else RemoteError
    with pytest.raises(expected) as info:
        await board.send("find")
    assert f"queued event {queued!r} failed: {text}" in str(info.value)
    await board.wait_for(state)
    assert seen[-1].state == state
    assert (seen[0].event, seen[0].source, seen[0].sender) == ("find", "absent", "alice")
    assert errors(tree, "BRD::Board") == [
        f"event {queued!r} (queued during event 'find') failed: {error}"
    ]


async def test_state_is_published_before_the_next_rule(tree_factory: TreeFactory) -> None:
    """Nothing here yields to the event loop (decorated callbacks are not offloaded), so the
    scheduler cannot publish the first state on its own before the second rule fires."""

    class Chain(DistributedStateMachine, domain="CHN"):
        absent = State(initial=True)
        found = State()
        ready = State()
        fault = State()
        present = Setting(bool, default=False)
        board_found = absent.to(found).when(predicate(lambda m: bool(m.present), "present"))
        read_firmware = found.to(ready)
        trip = found.to(fault).when(predicate(lambda m: bool(m.present), "present"))
        clear = fault.to(absent) | ready.to(absent)

        @board_found.after
        def queue_read(self) -> None:
            self.send("read_firmware")

        @read_firmware.on
        def fail(self) -> None:
            raise RuntimeError("no firmware")

    tree = await tree_factory(Chain)
    chain = await tree.get("CHN::Chain")
    seen = record(tree, "CHN")
    await chain.params.present.set(True)
    await chain.wait_for("fault")
    await tree.settle()
    assert [(m.event, m.state) for m in seen] == [("board_found", "found"), ("trip", "fault")]


async def test_errors_of_the_sent_event_keep_its_name(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Board, Helper)
    board = await tree.get("BRD::Board")
    with pytest.raises(TransitionNotAllowed) as refused:
        await board.send("lost")
    assert "queued" not in str(refused.value)
    with pytest.raises(RemoteError):
        await board.send("find")  # leaves the machine in found
    with pytest.raises(RemoteError) as failed:
        await board.send("read_firmware")
    assert failed.value.error_msg == "no firmware"
    assert errors(tree, "BRD::Board")[-1] == (
        "event 'read_firmware' failed: RuntimeError: no firmware"
    )


async def test_rejection_type_reaches_the_caller(tree_factory: TreeFactory) -> None:
    """The reply keeps the type of the queued event's error, not only its text."""

    class Picky(DistributedStateMachine, domain="PCK"):
        a = State(initial=True)
        b = State()
        go = a.to(b)
        back = b.to(a)

        def after_go(self) -> None:
            self.send("back")

        def on_back(self) -> None:
            raise CommandRejected("not now")

    tree = await tree_factory(Picky)
    picky = await tree.get("PCK::Picky")
    with pytest.raises(CommandRejected, match="queued event 'back' failed: not now"):
        await picky.send("go")
    await picky.wait_for("b")
