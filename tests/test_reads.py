"""``@reads``: one method that reads several parameters."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from statemachine import State
from statemachine.exceptions import InvalidDefinition

from labfsm import (
    Child,
    CommandRejected,
    DistributedStateMachine,
    DomainRuntime,
    MachineHandle,
    Monitored,
    Setting,
    predicate,
    reads,
)
from labfsm.messages import LARGE_VALUE, ParamMsg, decode, pack_value
from labfsm.readers import ReaderState, reader_state
from labfsm.testing import TreeFactory

from .conftest import NatsServer
from .helpers import eventually

FAST = 0.02


class Board(DistributedStateMachine, domain="BRD"):
    """``result`` is what the hardware call yields; an exception in it is raised."""

    idle = State(initial=True)
    busy = State()
    go = idle.to(busy)
    back = busy.to(idle)

    online = Monitored(bool)
    label = Monitored(str | None)
    temp = Monitored(float, deadband=0.5)
    alone = Monitored(float, every=FAST, default=0.0)

    def __init__(self) -> None:
        self.result: Any = (True, "b0", 20.0)
        super().__init__()

    @reads(online, label, "temp", every=FAST)
    def read_board(self) -> Any:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def read_alone(self) -> float:
        return 1.0


async def board(tree_factory: TreeFactory) -> tuple[MachineHandle, Any, Any]:
    """A hosted Board after its first read: handle, machine, host."""
    tree = await tree_factory(Board, hb_interval=0.1)
    handle = await tree.get("BRD::Board")
    await handle.wait_param("temp", lambda v: v == 20.0)
    return handle, tree.machine("BRD::Board"), tree.host("BRD::Board")


def stats(machine: Any, reader: str = "read_board") -> ReaderState:
    return reader_state(machine, reader)


async def next_polls(machine: Any, n: int = 2, reader: str = "read_board") -> None:
    """Wait until ``n`` more reads are done (the first may have started before the call)."""
    target = stats(machine, reader).polls + n
    await eventually(lambda: stats(machine, reader).polls >= target)


def values(handle: MachineHandle) -> dict[str, Any]:
    return {n: handle.params[n].value for n in ("online", "label", "temp")}


def qualities(handle: MachineHandle) -> dict[str, str]:
    return {n: handle.params[n].quality for n in ("online", "label", "temp")}


# -- what the method returns --------------------------------------------------------------


async def test_tuple_list_and_dict_in_any_order(tree_factory: TreeFactory) -> None:
    handle, machine, _ = await board(tree_factory)
    assert values(handle) == {"online": True, "label": "b0", "temp": 20.0}
    machine.result = [False, None, 25]
    await eventually(lambda: values(handle) == {"online": False, "label": None, "temp": 25.0})
    machine.result = {"temp": 30, "label": "b1", "online": True}
    await eventually(lambda: values(handle) == {"online": True, "label": "b1", "temp": 30.0})
    machine.result = (True, "b2", 30.2)  # temp is inside its own deadband, label changed
    await eventually(lambda: handle.params.label.value == "b2")
    assert handle.params.temp.value == 30.0
    assert set(qualities(handle).values()) == {"ok"}
    assert stats(machine).errors == 0


async def test_missing_key_keeps_value_and_quality(tree_factory: TreeFactory) -> None:
    handle, machine, _ = await board(tree_factory)
    machine.result = {"online": False}
    await eventually(lambda: handle.params.online.value is False)
    await next_polls(machine)
    assert values(handle) == {"online": False, "label": "b0", "temp": 20.0}
    assert set(qualities(handle).values()) == {"ok"}

    machine.result = OSError("gone")
    await eventually(lambda: set(qualities(handle).values()) == {"error"})
    machine.result = {"online": True}  # the others were not read: still in error
    await eventually(lambda: handle.params.online.quality == "ok")
    await next_polls(machine)
    assert qualities(handle) == {"online": "ok", "label": "error", "temp": "error"}
    assert "gone" in (handle.params.label.error or "")


@pytest.mark.parametrize(
    ("result", "message"),
    [
        ((True, "b1"), "returned 2 values, expected 3"),
        ({"online": False, "nope": 1}, "unknown keys ['nope']"),
        ("abc", "must return a tuple, a list or a dict"),
        (None, "must return a tuple, a list or a dict"),
    ],
)
async def test_any_other_return_is_an_error_of_the_whole_read(
    tree_factory: TreeFactory, result: Any, message: str
) -> None:
    handle, machine, _ = await board(tree_factory)
    machine.result = result
    await eventually(lambda: set(qualities(handle).values()) == {"error"})
    assert all(message in (handle.params[n].error or "") for n in qualities(handle))
    assert values(handle) == {"online": True, "label": "b0", "temp": 20.0}


# -- errors -------------------------------------------------------------------------------


class Guarded(Board, domain="BRD"):
    """A Board with a fail-safe predicate for each output."""

    unreliable = {
        "online": Board.online.unreliable(),
        "label": Board.label.unreliable(),
        "temp": Board.temp.unreliable(),
    }


async def test_a_raising_reader_makes_every_output_unreliable(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Guarded, hb_interval=0.1)
    handle, machine = await tree.get("BRD::Guarded"), tree.machine("BRD::Guarded")
    await handle.wait_param("temp", lambda v: v == 20.0)
    preds = Guarded.unreliable
    assert [p.evaluate(machine) for p in preds.values()] == [False, False, False]

    machine.result = OSError("USB gone")  # type: ignore[attr-defined]
    await eventually(lambda: set(qualities(handle).values()) == {"error"})
    assert {handle.params[n].error for n in preds} == {"OSError: USB gone"}
    assert values(handle) == {"online": True, "label": "b0", "temp": 20.0}  # last good ones
    assert [p.evaluate(machine) for p in preds.values()] == [True, True, True]
    assert handle.params.alone.quality == "ok"  # another reader
    await next_polls(machine)
    log = [r.message for r in tree.host("BRD::Guarded").local_log]
    assert log.count("read_board failed: OSError: USB gone") == 1  # once, not per output/poll

    machine.result = (True, "b0", 20.0)  # type: ignore[attr-defined]
    await eventually(lambda: set(qualities(handle).values()) == {"ok"})
    assert [p.evaluate(machine) for p in preds.values()] == [False, False, False]


async def test_a_coercion_failure_stays_on_its_output(tree_factory: TreeFactory) -> None:
    handle, machine, host = await board(tree_factory)
    machine.result = (False, "b1", "warm")
    await eventually(lambda: handle.params.temp.quality == "error")
    await eventually(lambda: handle.params.label.value == "b1")
    assert qualities(handle) == {"online": "ok", "label": "ok", "temp": "error"}
    assert values(handle) == {"online": False, "label": "b1", "temp": 20.0}
    assert "not a valid float" in (handle.params.temp.error or "")
    assert any("read_board failed" in r.message for r in host.local_log)
    assert stats(machine).errors >= 1


# -- published together -------------------------------------------------------------------


async def test_rules_see_all_the_outputs_of_a_read(tree_factory: TreeFactory) -> None:
    seen: list[tuple[int, int]] = []

    def look(machine: Any) -> bool:
        if machine.first is not None:
            seen.append((machine.first, machine.second))
        return bool(machine.first == 20)

    class Pair(DistributedStateMachine, domain="PAIR"):
        watching = State(initial=True)
        done = State(final=True)
        first = Monitored(int)
        second = Monitored(int)
        finish = watching.to(done).when(predicate(look))

        def __init__(self) -> None:
            self.count = 0
            super().__init__()

        @reads(first, second, every=0.005)
        def read_pair(self) -> tuple[int, int]:
            self.count += 1
            return self.count, self.count

    tree = await tree_factory(Pair, hb_interval=0.1)
    await (await tree.get("PAIR::Pair")).wait_for("done")
    assert len(seen) >= 10
    assert all(a == b for a, b in seen), seen


# -- the interval belongs to the reader ---------------------------------------------------


async def test_set_poll_interval_on_any_output_retimes_the_reader(
    tree_factory: TreeFactory,
) -> None:
    handle, machine, host = await board(tree_factory)
    await handle.control("set_poll", param="label", every=None)
    await handle.control("set_poll", param="alone", every=0.01)
    polls = stats(machine).polls
    await next_polls(machine, 5, "read_alone")
    assert stats(machine).polls == polls and stats(machine).every is None
    await handle.control("set_poll", param="temp", every=0.01)
    await next_polls(machine)
    assert stats(machine).every == 0.01
    assert any("temp set to 0.01 (reader read_board" in r.message for r in host.local_log)


async def test_set_poll_interval_without_a_reader_is_refused(tree_factory: TreeFactory) -> None:
    class Computed(DistributedStateMachine, domain="BRD"):
        idle = State(initial=True, final=True)
        total = Monitored(int, every=None)

    tree = await tree_factory(Computed, hb_interval=0.1)
    handle = await tree.get("BRD::Computed")
    with pytest.raises(CommandRejected, match="has no reader"):
        await handle.control("set_poll", param="total", every=1.0)


async def test_metadata_names_the_reader(tree_factory: TreeFactory) -> None:
    handle, _, _ = await board(tree_factory)
    assert handle.meta is not None
    meta = {p.name: (p.reader, p.every) for p in handle.meta.params}
    group = ("read_board", FAST)
    assert meta == {
        "online": group,
        "label": group,
        "temp": group,
        "alone": ("read_alone", FAST),
    }


# -- async readers, settings, large values ------------------------------------------------


class Mixed(DistributedStateMachine, domain="MIX"):
    idle = State(initial=True)
    busy = State()
    go = idle.to(busy)
    back = busy.to(idle)

    target = Setting(float, range=(0, 100), default=0.0)
    actual = Monitored(float)
    trace = Monitored(list[float])

    def __init__(self) -> None:
        self.hw = 5.0
        self.size = 3
        super().__init__()

    @reads(target, actual, trace, every=FAST)
    async def read_all(self) -> dict[str, Any]:
        return {
            "target": self.hw,
            "actual": self.hw / 2,
            "trace": [self.hw] * self.size,
        }

    def write_target(self, value: float) -> None:
        self.hw = value


async def test_async_reader_with_a_setting_read_back(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Mixed, hb_interval=0.1)
    handle, machine = await tree.get("MIX::Mixed"), tree.machine("MIX::Mixed")
    await handle.wait_param("target", lambda v: v == 5.0)  # read back, not the default
    assert await handle.params.target.set(8) == 8.0
    await handle.wait_param("actual", lambda v: v == 4.0)  # write_target() was called
    machine.hw = 6.0  # type: ignore[attr-defined]  # changed on the front panel
    await handle.wait_param("target", lambda v: v == 6.0)


async def test_a_large_output_next_to_small_ones(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Mixed, hb_interval=0.1)
    handle, machine = await tree.get("MIX::Mixed"), tree.machine("MIX::Mixed")
    await handle.wait_param("trace", lambda v: v == [5.0] * 3)
    machine.size = LARGE_VALUE // 4  # type: ignore[attr-defined]
    machine.hw = 7.0  # type: ignore[attr-defined]
    await eventually(lambda: machine.__dict__["_fsm_params"]["trace"].packed_only)
    await handle.wait_param("trace", lambda v: v == [7.0] * (LARGE_VALUE // 4))
    assert handle.params.actual.value == 3.5
    assert stats(machine, "read_all").errors == 0


# -- class definition ---------------------------------------------------------------------


def define(**body: Any) -> type[DistributedStateMachine]:
    """A machine class with parameters ``a`` and ``b`` and the given attributes."""

    class Base(DistributedStateMachine):
        idle = State(initial=True, final=True)
        a = Monitored(int)
        b = Monitored(int)

    return type(Base)("Sub", (Base,), body)


def method(*params: str) -> Callable[[Any], Any]:
    return reads(*params)(lambda self: (1,) * len(params))


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"a": Monitored(int, every=1.0), "read_ab": method("a", "b")}, "every= belongs"),
        ({"a": Monitored(int, every=None), "read_ab": method("a", "b")}, "every= belongs"),
        ({"a": Setting(int, every=2.0), "read_ab": method("a", "b")}, "every= belongs"),
        ({"read_x": method("a", "b"), "read_y": method("b")}, "read by both"),
        ({"read_ab": method("a", "b"), "read_b": lambda self: 1}, "read by both"),
        ({"read_ab": method("a", "nope")}, "'nope', which is not a parameter"),
        ({"read_aa": method("a", "a")}, "names a parameter twice"),
        ({"read_a": method("b")}, "rename the method"),
    ],
)
def test_wrong_definitions(body: dict[str, Any], message: str) -> None:
    with pytest.raises(InvalidDefinition, match=message):
        define(**body)


def test_wrong_decorator_arguments() -> None:
    with pytest.raises(TypeError, match="at least one"):
        reads()
    with pytest.raises(TypeError, match="parameters or their names"):
        reads(lambda self: None)  # type: ignore[arg-type]  # @reads without arguments


def test_readers_are_inherited_and_overridden() -> None:
    parent = define(read_ab=method("a", "b"))
    assert parent.fsm_readers["read_ab"].outputs == ("a", "b")

    def simulated(self: Any) -> tuple[int, int]:
        return 7, 8

    child = type(parent)("Child", (parent,), {"read_ab": simulated})
    assert child.fsm_readers == parent.fsm_readers  # the declaration is kept
    assert child.fsm_readers["read_ab"].bind(child())() == (7, 8)

    removed = type(parent)("Removed", (parent,), {"read_ab": None, "read_a": lambda self: 1})
    assert list(removed.fsm_readers) == ["read_a"]


def test_the_method_stays_callable() -> None:
    assert Board().read_board() == (True, "b0", 20.0)


# -- seen from other machines -------------------------------------------------------------


async def published(tree_factory: TreeFactory, result: Any) -> list[ParamMsg]:
    """What a Board that had read (True, "b0", 20.0) publishes on reading ``result`` once."""
    tree = await tree_factory(Board, hb_interval=0.1)
    handle, machine = await tree.get("BRD::Board"), tree.machine("BRD::Board")
    await handle.wait_param("temp", lambda v: v == 20.0)
    await handle.wait_param("alone", lambda v: v == 1.0)
    await tree.settle()
    got: list[ParamMsg] = []

    async def record(subject: str, data: bytes) -> None:
        got.append(decode(ParamMsg, data))

    await tree.directory.transport.subscribe("fsm.BRD.Board.param.*", record)
    machine.result = result  # type: ignore[attr-defined]
    await eventually(lambda: bool(got))
    await tree.settle()
    return got


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ((False, "b1", 30.0), [("online", True), ("label", True), ("temp", False)]),
        ((False, "b1", 20.0), [("online", True), ("label", False)]),  # temp did not change
        ((True, "b1", 20.0), [("label", False)]),
        ((True, "b1", "warm"), [("label", True), ("temp", False)]),
        ((True, "x" * 2_000_000, 30.0), [("label", True), ("temp", False)]),  # too large
        (OSError("gone"), [("online", True), ("label", True), ("temp", False)]),
    ],
)
async def test_the_messages_of_a_read_are_marked(
    tree_factory: TreeFactory, result: Any, expected: list[tuple[str, bool]]
) -> None:
    got = await published(tree_factory, result)
    assert [(m.param, m.more) for m in got] == expected
    assert [m.seq for m in got] == list(range(got[0].seq, got[0].seq + len(got)))


async def test_a_proxy_applies_a_group_at_once(tree_factory: TreeFactory) -> None:
    tree = await tree_factory(Board, hb_interval=0.1)
    handle = await tree.get("BRD::Board")
    await handle.wait_param("alone", lambda v: v == 1.0)
    for name in ("online", "alone"):
        await handle.control("set_poll", param=name, every=None)
    await tree.settle()
    remote = handle.remote
    before = values(handle)
    seen: list[tuple[str, dict[str, Any]]] = []
    remote.add_listener(lambda r, kind: seen.append((kind, values(handle))))

    def update(param: str, value: Any, *, more: bool, skip: int = 0) -> None:
        remote._handle(
            ParamMsg(
                machine=remote.name,
                param=param,
                packed=pack_value(value),
                seq=remote.seq + 1 + skip,
                epoch=remote.epoch,
                more=more,
            )
        )

    update("online", False, more=True)
    update("label", "b1", more=True)
    assert values(handle) == before and seen == []
    update("temp", 30.0, more=False)
    after = {"online": False, "label": "b1", "temp": 30.0}
    assert seen == [("param", after)]  # one notification, with all of it

    # the end of a group is lost: the snapshot replaces what was held
    update("online", False, more=True)
    update("label", "b2", more=False, skip=1)
    await eventually(lambda: seen[-1][0] == "resync")
    assert values(handle) == before  # what the machine really has
    host = tree.host("BRD::Board")
    remote.seq = host.seq
    update("temp", 40.0, more=False)
    assert values(handle) == {**before, "temp": 40.0}


@pytest.mark.nats
async def test_a_parent_never_sees_half_a_read(fresh_nats_server: NatsServer) -> None:
    """A large value in the middle makes the messages arrive apart on a real bus."""
    from labfsm.transport.nats import NatsTransport

    seen: list[tuple[int, int]] = []

    def look(machine: Any) -> bool:
        p = machine.child.params
        if p.first.value is not None:
            seen.append((p.first.value, p.second.value))
        return False

    class Source(DistributedStateMachine, domain="SRC"):
        idle = State(initial=True, final=True)
        first = Monitored(int)
        blob = Monitored(list[float])
        second = Monitored(int)

        def __init__(self) -> None:
            self.count = 0
            super().__init__()

        @reads(first, blob, second, every=0.03)
        def read_all(self) -> tuple[int, list[float], int]:
            self.count += 1
            return self.count, [float(self.count)] * 50_000, self.count

    class Parent(DistributedStateMachine, domain="PAR"):
        ok = State(initial=True)
        bad = State(final=True)
        child = Child("SRC::Source")
        trip = ok.to(bad).when(predicate(look))

    source = DomainRuntime(NatsTransport(fresh_nats_server.url), [Source], hb_interval=0.2)
    parent = DomainRuntime(NatsTransport(fresh_nats_server.url), [Parent], hb_interval=0.2)
    await source.start()
    await parent.start()
    try:
        await eventually(lambda: len(seen) >= 30, timeout=20)
    finally:
        await parent.stop()
        await source.stop()
    assert all(a == b for a, b in seen), seen
