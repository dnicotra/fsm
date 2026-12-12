"""The runtime: wires the router, actors, timer service and dispatcher to the ports.

Use it as an async context manager::

    async with Runtime(registry) as runtime:
        view = await runtime.create("order", context={"id": "o-1", "items": ["book"]})
        await runtime.send(view.instance_id, "submit", wait=True)

Each subsystem runs in its own ``asyncio.TaskGroup``. On exit the timer
service stops first, then the dispatcher, then the actors drain their mailboxes
and write snapshots. Outbox items not yet dispatched stay in the store.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fsm.adapters import LocalPlacement, MemoryBus, MemoryEventStore, MemoryTimerStore, SystemClock
from fsm.config import RuntimeConfig
from fsm.core import ActiveTimer, Event, InstanceState, MachineDefinition, allowed_events
from fsm.ports import Clock, EffectAdapter, EventBus, EventStore, LogRecord, Placement, Subscription, TimerStore

from .actor import ActorDeps, rebuild
from .dispatcher import Dispatcher
from .observer import Observers
from .errors import UnknownInstance, UnknownRevision
from .router import Router
from .status import EventStatus, EventTracker
from .timers import TimerService
from .tracing import SpanIndex

if TYPE_CHECKING:
    from fsm.modules import Registry, ReloadReport

log = logging.getLogger("fsm.runtime")


@dataclass(frozen=True)
class InstanceView:
    instance_id: str
    machine_type: str
    machine_version: int
    revision: int
    configuration: frozenset[str]
    context: Mapping[str, Any]
    allowed_events: frozenset[str]
    final: bool
    timers: tuple[ActiveTimer, ...]

    @classmethod
    def of(cls, instance_id: str, definition: MachineDefinition, state: InstanceState) -> InstanceView:
        return cls(
            instance_id, definition.type, definition.version, state.revision, state.configuration,
            state.context, allowed_events(definition, state.configuration),
            definition.in_final_state(state.configuration), state.timers,
        )


class Runtime:
    def __init__(
        self,
        registry: Registry,
        *,
        store: EventStore | None = None,
        timer_store: TimerStore | None = None,
        bus: EventBus | None = None,
        clock: Clock | None = None,
        placement: Placement | None = None,
        adapters: Mapping[str, EffectAdapter] | None = None,
        config: RuntimeConfig | None = None,
        load_modules: bool = False,
        on_close: Sequence[Callable[[], Awaitable[None]]] = (),
    ) -> None:
        self.registry = registry
        self.store = store if store is not None else MemoryEventStore()
        self.timer_store = timer_store if timer_store is not None else MemoryTimerStore()
        self.bus = bus if bus is not None else MemoryBus()
        self.clock = clock if clock is not None else SystemClock()
        self.placement = placement if placement is not None else LocalPlacement()
        self.config = config if config is not None else RuntimeConfig()
        self.tracker = EventTracker(self.config.tracked_events)
        self._load_modules = load_modules
        self._on_close = list(on_close)  # e.g. closing stores this runtime created
        self.reload_report: ReloadReport | None = None
        self.metrics: Any = None  # set by fsm.observability when metrics are enabled
        self._stack: AsyncExitStack | None = None
        self.observers = Observers()
        spans = SpanIndex()

        deps = ActorDeps(
            registry=registry, store=self.store, tracker=self.tracker, config=self.config,
            on_commit=lambda: self.dispatcher.wake(),
            on_timer_outcome=lambda timer_id, done: self.timers.outcome(timer_id, done),
            forget=lambda actor: self.router.forget(actor),
            observer=self.observers,
            spans=spans,
        )
        self.router = Router(deps, self.placement, self._spawn_actor)
        self.timers = TimerService(self.timer_store, self.clock, self.router.send, self.config)
        self.dispatcher = Dispatcher(
            self.store, self.bus, self.router, self.timers, adapters or {}, self.clock, self.config,
            observer=self.observers, spans=spans,
        )
        self._actor_group: asyncio.TaskGroup | None = None

    # Lifecycle --------------------------------------------------------------------------------

    async def __aenter__(self) -> Runtime:
        if self._load_modules:
            self.reload_report = self.registry.reload()
            for refused in self.reload_report.refused:
                log.error("module refused: %s", refused)
        await self.timers.load()
        stack = AsyncExitStack()
        await stack.__aenter__()
        try:
            for close in self._on_close:
                stack.push_async_callback(close)
            self._actor_group = await stack.enter_async_context(asyncio.TaskGroup())
            stack.push_async_callback(self.router.stop)
            dispatch_group = await stack.enter_async_context(asyncio.TaskGroup())
            dispatcher_task = dispatch_group.create_task(self.dispatcher.run(), name="fsm-dispatcher")
            stack.callback(dispatcher_task.cancel)
            timer_group = await stack.enter_async_context(asyncio.TaskGroup())
            timer_task = timer_group.create_task(self.timers.run(), name="fsm-timers")
            stack.callback(timer_task.cancel)
            unique = {id(a): a for a in self.dispatcher.adapters.values()}.values()  # one object, several names
            for adapter in unique:
                if hasattr(adapter, "start"):
                    await adapter.start(self)
                if hasattr(adapter, "stop"):
                    stack.push_async_callback(adapter.stop)
        except BaseException:
            await stack.aclose()
            raise
        self._stack = stack
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        stack, self._stack = self._stack, None
        if stack is not None:
            await stack.__aexit__(*exc_info)

    def _spawn_actor(self, coro: Any) -> asyncio.Task[None]:
        if self._actor_group is None:
            coro.close()
            raise RuntimeError("the runtime is not running; use `async with Runtime(...)`")
        return self._actor_group.create_task(coro)

    # Instances ---------------------------------------------------------------------------------

    async def create(
        self,
        machine_type: str,
        *,
        instance_id: str | None = None,
        context: Mapping[str, Any] | None = None,
        version: int | None = None,
    ) -> InstanceView:
        definition = self.registry.get(machine_type, version)
        instance_id = instance_id or uuid.uuid4().hex
        await self.router.create(definition, instance_id, context, self.clock.now())
        return await self.get(instance_id)

    async def send(
        self,
        instance_id: str,
        event: str,
        payload: Mapping[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        wait: bool = False,
        timeout: float | None = 30.0,
    ) -> EventStatus:
        message = Event(event, dict(payload or {}), instance_id, idempotency_key=idempotency_key, ts=self.clock.now())
        return await self.router.send(message, wait=wait, timeout=timeout)

    async def get(self, instance_id: str) -> InstanceView:
        actor = await self.router.actor(instance_id)
        if actor.definition is None or actor.state is None:
            raise UnknownInstance(instance_id)
        return InstanceView.of(instance_id, actor.definition, actor.state)

    async def migrate(self, instance_id: str, version: int | None = None) -> InstanceView:
        """Move a live instance to ``version`` (default: the latest) with its migration hooks."""
        actor = await self.router.actor(instance_id)
        if actor.definition is None:
            raise UnknownInstance(instance_id)
        target = self.registry.get(actor.definition.type, version).version  # UnknownMachine if not loaded
        await self.router.migrate(instance_id, target, self.clock.now())
        return await self.get(instance_id)

    def event_status(self, event_id: str) -> EventStatus | None:
        return self.tracker.get(event_id)

    async def history(self, instance_id: str) -> list[LogRecord]:
        """The instance's log records, newest first."""
        records = [r async for r in self.store.read_log(instance_id)]
        if not records:
            raise UnknownInstance(instance_id)
        return records[::-1]

    async def at_revision(self, instance_id: str, revision: int) -> InstanceView:
        """The instance rebuilt from its log as it was at ``revision``."""
        records = [r async for r in self.store.read_log(instance_id) if r.revision <= revision]
        if not records:
            raise UnknownInstance(instance_id)
        if records[-1].revision != revision:
            raise UnknownRevision(f"{instance_id} has no revision {revision}")
        rebuilt = rebuild(self.registry, None, records)
        assert rebuilt is not None
        return InstanceView.of(instance_id, *rebuilt)

    def subscribe(
        self,
        *,
        topics: Collection[str] | None = None,
        instance_id: str | None = None,
        machine_type: str | None = None,
    ) -> Subscription:
        return self.bus.subscribe(topics=topics, instance_id=instance_id, machine_type=machine_type)

    # Introspection -------------------------------------------------------------------------------

    def live_actors(self) -> int:
        return self.router.live_actors()

    async def settle(self, timeout: float = 5.0) -> None:
        """Wait until no event, outbox item or due timer is left to process. For tests and tools.

        Adapters that do work of their own (simulated hardware, pollers) can
        take part by defining ``idle() -> bool``.
        """
        async with asyncio.timeout(timeout):
            quiet, busy = 0, False
            while quiet < 3:
                # Spinning would starve threads the work depends on (aiosqlite's
                # worker needs the GIL), so back off while anything is busy.
                await asyncio.sleep(0.002 if busy else 0)
                adapters_idle = all(a.idle() for a in self.dispatcher.adapters.values() if hasattr(a, "idle"))
                busy = not (adapters_idle and self.router.idle() and self.timers.idle() and await self.dispatcher.idle())
                quiet = 0 if busy else quiet + 1
