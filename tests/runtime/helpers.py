"""A runtime on in-memory adapters and a fake clock, with a few test machines."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from fsm.adapters import FakeClock, MemoryEventStore, MemoryTimerStore, SqliteEventStore, SqliteTimerStore
from fsm.config import RuntimeConfig
from fsm.core import Effect, StateDef, TransitionDef, action, build_definition
from fsm.modules import Registry
from fsm.runtime import Runtime
from tests.asyncsupport import add_cleanup

S = StateDef
T = TransitionDef
MACHINES = Path(__file__).resolve().parents[2] / "machines"
HOUR = 3600.0

# Set per test by tests/runtime/conftest.py.
BACKEND = "memory"
DATA_DIR: Path | None = None


@action
def ping_peer(ctx, event):
    return ctx, [Effect.send(ctx["peer"], "pong", {"from": event.instance_id})]


@action
def count_pong(ctx, event):
    return ctx | {"pongs": ctx.get("pongs", 0) + 1}, []


@action
def audit(ctx, event):
    return ctx, [Effect.call("audit", {"event": event.name, **event.payload})]


@action
def announce(ctx, event):
    return ctx, [Effect.notify("relay.announced", {"n": ctx.get("pongs", 0)})]


@action
def explode(ctx, event):
    raise RuntimeError("hook failed")


@action
def increment(ctx, event):
    return ctx | {"n": ctx.get("n", 0) + 1}, []


def relay_machine():
    return build_definition(
        machine="relay", version=1, initial="idle",
        states=[
            S("idle", on={
                "ping": T(actions=[ping_peer]),
                "pong": T(actions=[count_pong]),
                "audit": T(actions=[audit]),
                "announce": T(actions=[announce]),
                "explode": T(actions=[explode]),
                "stop": "stopped",
            }),
            S("stopped", final=True),
        ],
    )


def counter_machine():
    return build_definition(
        machine="counter", version=1, initial="on",
        states=[S("on", on={"inc": T(actions=[increment])})],
    )


def make_registry() -> Registry:
    registry = Registry([MACHINES], entry_point_group=None)
    report = registry.reload()
    assert not report.refused, report.refused
    registry.add(relay_machine())
    registry.add(counter_machine())
    return registry


class Harness:
    """Holds the stores and clock, so a second runtime can be started on the same state."""

    _count = 0

    def __init__(self, **config):
        self.store, self.timer_store = self.new_stores()
        self.clock = FakeClock()
        self.adapters: dict = {}
        self.config = replace(RuntimeConfig(), **config)

    @classmethod
    def new_stores(cls):
        if BACKEND == "sqlite":
            assert DATA_DIR is not None
            cls._count += 1
            store = SqliteEventStore(DATA_DIR / f"fsm-{cls._count}.db")
            add_cleanup(store.aclose)
            return store, SqliteTimerStore(store)
        return MemoryEventStore(), MemoryTimerStore()

    def runtime(self, *, store=None, registry=None) -> Runtime:
        return Runtime(
            registry or make_registry(),
            store=store or self.store,
            timer_store=self.timer_store,
            clock=self.clock,
            adapters=self.adapters,
            config=self.config,
        )


class RecordingAdapter:
    def __init__(self, failures: int = 0):
        self.calls: list[tuple[dict, str, str]] = []
        self.failures = failures

    async def call(self, payload, *, instance_id, idempotency_key):
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError("outside system unavailable")
        self.calls.append((dict(payload), instance_id, idempotency_key))
