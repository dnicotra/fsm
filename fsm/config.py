"""Server configuration: runtime settings and which adapter fills each port.

Adapters are chosen here and nowhere else, so swapping the store changes no
code outside the adapter. A config file is TOML::

    machines = ["machines"]
    store = "sqlite"            # or "memory"
    database = "fsm.db"         # the SQLite file, when store = "sqlite"

    [runtime]
    mailbox_size = 1000
    snapshot_every = 100

    [observability]
    metrics = true                   # serve Prometheus metrics on /metrics
    tracing = "none"                 # or "console"

    [adapters.email]                 # an effect adapter named "email"
    factory = "myapp.adapters:Email" # module:callable, called with the other keys
    host = "smtp.example.com"
"""

from __future__ import annotations

import importlib
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from fsm.ports import Clock, EffectAdapter
    from fsm.runtime import Runtime


@dataclass(frozen=True)
class RuntimeConfig:
    #: Events queued per instance before ``send`` answers 429.
    mailbox_size: int = 1000
    #: Seconds without events before a live actor is evicted (and snapshotted).
    idle_timeout: float = 300.0
    #: Live actors kept in memory; the least recently used idle one is evicted beyond this.
    max_actors: int = 10_000
    #: Write a snapshot every this many log records.
    snapshot_every: int = 100
    #: Upper bound on microsteps per event (see ``fsm.core.engine``).
    max_microsteps: int = 100
    #: Outbox items read per batch, and how often to look when nothing woke the dispatcher.
    outbox_batch: int = 100
    outbox_poll_interval: float = 1.0
    #: Backoff for failed effects: initial * 2**attempts, capped.
    retry_initial: float = 1.0
    retry_max: float = 300.0
    #: Delay before a timer whose event could not be queued fires again.
    timer_retry: float = 1.0
    #: Event statuses kept for ``GET /events/{id}``.
    tracked_events: int = 100_000

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RuntimeConfig:
        known = {f.name for f in fields(cls)}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"unknown runtime settings: {', '.join(sorted(unknown))}")
        return cls(**data)


@dataclass(frozen=True)
class AdapterConfig:
    """An effect adapter built from ``factory`` (``"module:callable"``) called with ``options``."""

    factory: str
    options: Mapping[str, Any] = field(default_factory=dict)

    def build(self) -> Any:
        module_name, _, attr = self.factory.partition(":")
        if not module_name or not attr:
            raise ValueError(f"adapter factory must look like 'module:callable', not {self.factory!r}")
        factory = getattr(importlib.import_module(module_name), attr)
        return factory(**self.options)


@dataclass(frozen=True)
class ObservabilityConfig:
    metrics: bool = True
    tracing: Literal["none", "console"] = "none"

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ObservabilityConfig:
        unknown = set(data) - {"metrics", "tracing"}
        if unknown:
            raise ValueError(f"unknown observability settings: {', '.join(sorted(unknown))}")
        tracing = data.get("tracing", "none")
        if tracing not in ("none", "console"):
            raise ValueError(f"tracing must be 'none' or 'console', not {tracing!r}")
        return cls(metrics=bool(data.get("metrics", True)), tracing=tracing)


@dataclass(frozen=True)
class Config:
    machines: tuple[str, ...] = ("machines",)
    store: Literal["memory", "sqlite"] = "memory"
    database: str = "fsm.db"
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    adapters: Mapping[str, AdapterConfig] = field(default_factory=dict)
    observability: ObservabilityConfig = field(default_factory=ObservabilityConfig)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        unknown = set(data) - {"machines", "store", "database", "runtime", "adapters", "observability"}
        if unknown:
            raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
        store = data.get("store", "memory")
        if store not in ("memory", "sqlite"):
            raise ValueError(f"unknown store {store!r}")
        return cls(
            machines=tuple(data.get("machines", ("machines",))),
            store=store,
            database=str(data.get("database", "fsm.db")),
            runtime=RuntimeConfig.from_mapping(data.get("runtime", {})),
            adapters={name: _adapter(name, spec) for name, spec in data.get("adapters", {}).items()},
            observability=ObservabilityConfig.from_mapping(data.get("observability", {})),
        )

    @classmethod
    def from_toml(cls, path: Path | str) -> Config:
        with open(path, "rb") as f:
            return cls.from_mapping(tomllib.load(f))


def _adapter(name: str, spec: Any) -> AdapterConfig:
    if not isinstance(spec, Mapping) or not isinstance(spec.get("factory"), str):
        raise ValueError(f"adapter {name!r} needs a 'factory' string")
    options = {k: v for k, v in spec.items() if k != "factory"}
    return AdapterConfig(spec["factory"], options)


def build_runtime(
    config: Config,
    *,
    adapters: Mapping[str, EffectAdapter] | None = None,
    clock: Clock | None = None,
) -> Runtime:
    """Wire the adapters named in ``config`` into a runtime; modules are loaded on start.

    ``adapters`` are added to (and override) the ones the config file declares.
    """
    from fsm.adapters import MemoryBus, MemoryEventStore, MemoryTimerStore, SqliteEventStore, SqliteTimerStore
    from fsm.modules import Registry
    from fsm.runtime import Runtime

    registry = Registry(config.machines)
    on_close = []
    if config.store == "sqlite":
        store = SqliteEventStore(config.database)
        timer_store = SqliteTimerStore(store)
        on_close.append(store.aclose)
    else:
        store, timer_store = MemoryEventStore(), MemoryTimerStore()
    return Runtime(
        registry,
        store=store,
        timer_store=timer_store,
        bus=MemoryBus(),
        clock=clock,
        adapters={**{name: spec.build() for name, spec in config.adapters.items()}, **(adapters or {})},
        config=config.runtime,
        load_modules=True,
        on_close=on_close,
    )
