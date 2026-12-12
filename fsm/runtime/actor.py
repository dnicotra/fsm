"""Instance actor: one asyncio task with its own mailbox per live instance.

The actor takes one message at a time, so an instance never runs two steps at
once. For each event it checks the idempotency key, runs the pure engine step,
and appends the log record, the outbox entries and the key in one store
transaction. Only after that commit does it wake the dispatcher, which carries
out the effects. On a revision conflict it reloads from the store and retries
once.

An actor rebuilds its instance from the latest snapshot plus the log after it,
writes a snapshot every ``snapshot_every`` records and when it is evicted, and
reloads from the store if processing a message fails.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fsm.config import RuntimeConfig
from fsm.core import Event, InstanceState, MachineDefinition, Notify, StepResult, migrate_state, start, step
from fsm.ports import TRANSITION_TOPIC, Appended, Conflict, Duplicate, EventStore, LogRecord, Migration, Snapshot

from .errors import ReplayError
from .migration import MigrationError, migration_path, run_hooks
from .observer import Observer
from .tracing import SpanIndex, tracer
from .status import CONFLICT, ERROR, INSTANCE_EXISTS, EventState, EventStatus, EventTracker

if TYPE_CHECKING:
    from fsm.modules import Registry

log = logging.getLogger("fsm.runtime.actor")


@dataclass(frozen=True)
class Deliver:
    event_id: str
    event: Event
    queued_at: float = 0.0  # loop time, for latency
    span: Any = None  # the event's OpenTelemetry span


@dataclass(frozen=True)
class Create:
    event_id: str
    event: Event
    definition: MachineDefinition
    context: Mapping[str, Any]
    queued_at: float = 0.0
    span: Any = None


@dataclass(frozen=True)
class Migrate:
    event_id: str
    event: Event
    to_version: int
    queued_at: float = 0.0
    span: Any = None


class _Stop:
    pass


STOP = _Stop()
Message = Deliver | Create | Migrate | _Stop


@dataclass
class ActorDeps:
    registry: Registry
    store: EventStore
    tracker: EventTracker
    config: RuntimeConfig
    on_commit: Callable[[], None]  # wakes the dispatcher
    on_timer_outcome: Callable[[str, bool], None]  # (timer_id, done)
    forget: Callable[[InstanceActor], None]  # removes the actor from the router
    observer: Observer
    spans: SpanIndex


def rebuild(
    registry: Registry, snapshot: Snapshot | None, records: Iterable[LogRecord]
) -> tuple[MachineDefinition, InstanceState] | None:
    """Replay ``records`` on top of ``snapshot`` with each record's pinned machine version."""
    definition: MachineDefinition | None = None
    state: InstanceState | None = None
    if snapshot is not None:
        definition = registry.get(snapshot.machine_type, snapshot.machine_version)
        state = InstanceState(snapshot.configuration, snapshot.context, snapshot.revision, snapshot.timers)
    for record in records:
        if definition is None or (definition.type, definition.version) != (record.machine_type, record.machine_version):
            definition = registry.get(record.machine_type, record.machine_version)
        if record.migration is not None:
            m = record.migration
            state = InstanceState(m.configuration, m.context, record.revision, m.timers)
            continue
        if record.revision == 1:
            result = start(definition, record.event, record.initial_context)
        elif state is None:
            raise ReplayError(f"{record.instance_id}: log starts at revision {record.revision} without a snapshot")
        else:
            result = step(definition, state, record.event)
        if not result.committed or result.state.revision != record.revision or result.microsteps != record.microsteps:
            raise ReplayError(
                f"{record.instance_id}: replaying revision {record.revision} ({record.event.name!r}) "
                f"gave {result.status} {result.reason or ''}, not the committed transitions"
            )
        state = result.state
    if definition is None or state is None:
        return None
    return definition, state


def transition_notice(
    instance_id: str, definition: MachineDefinition, event_id: str, event: Event, result: StepResult
) -> Notify:
    state = result.state
    return Notify(
        TRANSITION_TOPIC,
        {
            "instance_id": instance_id,
            "machine_type": definition.type,
            "machine_version": definition.version,
            "revision": state.revision,
            "event_id": event_id,
            "event": event.name,
            "configuration": sorted(state.configuration),
            "final": definition.in_final_state(state.configuration),
            "microsteps": [
                {
                    "event": m.event,
                    "transitions": [list(t) for t in m.transitions],
                    "exited": list(m.exited),
                    "entered": list(m.entered),
                }
                for m in result.microsteps
            ],
        },
    )


class InstanceActor:
    def __init__(self, instance_id: str, deps: ActorDeps) -> None:
        self.instance_id = instance_id
        self.deps = deps
        self.queue: asyncio.Queue[Message] = asyncio.Queue()
        self.ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.definition: MachineDefinition | None = None
        self.state: InstanceState | None = None
        self.busy = False
        self.stopping = False
        self.done = False
        self._snapshot_revision = 0

    @property
    def exists(self) -> bool:
        return self.state is not None

    @property
    def accepting(self) -> bool:
        """True while messages put in the queue are certain to be processed."""
        return self.ready.done() and not self.ready.exception() and not self.stopping and not self.done

    def stop(self) -> None:
        """Process what is queued, write a snapshot, then exit."""
        if not self.stopping:
            self.stopping = True
            self.queue.put_nowait(STOP)

    # Lifecycle ----------------------------------------------------------------------------

    async def run(self) -> None:
        try:
            await self._load()
        except Exception as exc:  # noqa: BLE001 - reported to whoever waits on `ready`
            self.done = True
            self.deps.forget(self)
            self.ready.set_exception(exc)
            return
        self.ready.set_result(None)
        try:
            await self._loop()
        finally:
            self.done = True
            self.deps.forget(self)
            self._fail_queued("the instance actor stopped")

    async def _loop(self) -> None:
        idle_timeout = self.deps.config.idle_timeout
        while True:
            try:
                async with asyncio.timeout(idle_timeout):
                    message = await self.queue.get()
            except TimeoutError:
                await self._snapshot_if_behind()
                if self.queue.empty():
                    return  # evicted; no await between this check and leaving the router
                continue
            if isinstance(message, _Stop):
                await self._snapshot_if_behind()
                return
            self.busy = True
            try:
                await self._handle(message)
            except Exception as exc:  # noqa: BLE001 - the actor restarts from stored state
                log.exception("instance %s failed processing %s", self.instance_id, type(message).__name__)
                self._fail(message, exc)
                try:
                    await self._load()
                except Exception:  # noqa: BLE001
                    log.exception("instance %s could not reload; stopping its actor", self.instance_id)
                    return
            finally:
                self.busy = False

    async def _load(self) -> None:
        snapshot, records = await self.deps.store.load(self.instance_id)
        rebuilt = rebuild(self.deps.registry, snapshot, records)
        self.definition, self.state = rebuilt if rebuilt else (None, None)
        self._snapshot_revision = snapshot.revision if snapshot else 0

    async def _snapshot_if_behind(self) -> None:
        if self.state is not None and self.state.revision > self._snapshot_revision:
            await self._save_snapshot()

    async def _save_snapshot(self) -> None:
        assert self.definition is not None and self.state is not None
        state = self.state
        await self.deps.store.save_snapshot(
            Snapshot(
                self.instance_id, self.definition.type, self.definition.version,
                state.revision, state.configuration, state.context, state.timers,
            )
        )
        self._snapshot_revision = state.revision

    # Timed, traced primitives ------------------------------------------------------------------

    def _step(self, definition: MachineDefinition, run: Callable[..., StepResult], *args: Any) -> StepResult:
        started = time.perf_counter()
        with tracer.start_as_current_span("fsm.step"):
            result = run(definition, *args, max_microsteps=self.deps.config.max_microsteps)
        self.deps.observer.step_timed(definition.type, time.perf_counter() - started)
        return result

    async def _append(self, message: Deliver | Create | Migrate, record: LogRecord, expected: int,
                      outbox: list[Any], key: str | None) -> Any:
        started = time.perf_counter()
        with tracer.start_as_current_span("fsm.commit", attributes={"fsm.revision": record.revision}):
            result = await self.deps.store.append(self.instance_id, [record], expected, outbox, key)
        self.deps.observer.commit_timed(time.perf_counter() - started)
        if isinstance(result, Appended) and message.span is not None:
            self.deps.spans.remember(self.instance_id, result.revision, message.span.get_span_context())
        return result

    # Messages --------------------------------------------------------------------------------

    async def _handle(self, message: Deliver | Create | Migrate) -> None:
        if message.span is not None:
            with trace_context(message.span):
                await self._dispatch_message(message)
        else:
            await self._dispatch_message(message)

    async def _dispatch_message(self, message: Deliver | Create | Migrate) -> None:
        if isinstance(message, Create):
            await self._create(message)
        elif isinstance(message, Migrate):
            await self._migrate(message)
        else:
            await self._deliver(message)

    async def _migrate(self, message: Migrate) -> None:
        if self.state is None or self.definition is None:
            self._finish(message, EventState.REJECTED, reason="unknown_instance", detail=self.instance_id)
            return
        source = self.definition
        try:
            path = migration_path(self.deps.registry, source.type, source.version, message.to_version)
            if not path:
                self._finish(message, EventState.IGNORED, reason="same_version", revision=self.state.revision,
                             detail=f"already at v{source.version}")
                return
            configuration, context = run_hooks(path, source.version, self.state.configuration, self.state.context)
        except MigrationError as exc:
            self._finish(message, EventState.REJECTED, reason=exc.reason, detail=exc.detail)
            return
        target = path[-1]
        result = migrate_state(target, self.state, configuration, context, message.event)
        if not result.committed:
            self._finish(message, EventState.REJECTED, reason=result.reason, detail=result.detail)
            return
        new = result.state
        record = LogRecord(
            self.instance_id, new.revision, message.event_id, message.event, target.type, target.version, (),
            migration=Migration(source.version, new.configuration, new.context, new.timers),
        )
        notice = transition_notice(self.instance_id, target, message.event_id, message.event, result)
        appended = await self._append(message, record, self.state.revision, [*result.effects, notice], None)
        if not isinstance(appended, Appended):
            await self._load()
            self._finish(message, EventState.REJECTED, reason=CONFLICT, detail="the instance changed while migrating")
            return
        self.definition, self.state = target, new
        self.deps.on_commit()
        self._finish(message, EventState.COMMITTED, revision=new.revision)
        await self._save_snapshot()  # a snapshot pins the new version for loading

    async def _create(self, message: Create) -> None:
        if self.exists:
            self._finish(message, EventState.REJECTED, reason=INSTANCE_EXISTS, detail=f"{self.instance_id} exists")
            return
        definition = message.definition
        result = self._step(definition, start, message.event, message.context)
        if not result.committed:
            self._finish(message, result.status.value, reason=result.reason, detail=result.detail)
            return
        record = LogRecord(
            self.instance_id, 1, message.event_id, message.event, definition.type, definition.version,
            result.microsteps, initial_context=message.context,
        )
        outbox = [*result.effects, transition_notice(self.instance_id, definition, message.event_id, message.event, result)]
        appended = await self._append(message, record, 0, outbox, None)
        if not isinstance(appended, Appended):
            await self._load()  # created concurrently elsewhere
            self._finish(message, EventState.REJECTED, reason=INSTANCE_EXISTS, detail=f"{self.instance_id} exists")
            return
        self.definition, self.state = definition, result.state
        self.deps.on_commit()
        self._finish(message, EventState.COMMITTED, revision=1)
        await self._snapshot_if_due()

    async def _deliver(self, message: Deliver) -> None:
        event = message.event
        if self.state is None or self.definition is None:
            self._finish(message, EventState.REJECTED, reason="unknown_instance", detail=self.instance_id)
            self._timer_outcome(event, done=True)
            return
        if event.idempotency_key is not None:
            duplicate = await self.deps.store.find_dedup(self.instance_id, event.idempotency_key)
            if duplicate is not None:
                self._finish_duplicate(message, duplicate)
                self._timer_outcome(event, done=True)
                return

        for attempt in (1, 2):
            assert self.state is not None and self.definition is not None
            result = self._step(self.definition, step, self.state, event)
            if not result.committed:
                self._finish(message, result.status.value, reason=result.reason, detail=result.detail)
                self._timer_outcome(event, done=True)
                return
            record = LogRecord(
                self.instance_id, result.state.revision, message.event_id, event,
                self.definition.type, self.definition.version, result.microsteps,
            )
            outbox = [*result.effects, transition_notice(self.instance_id, self.definition, message.event_id, event, result)]
            appended = await self._append(message, record, self.state.revision, outbox, event.idempotency_key)
            if isinstance(appended, Appended):
                self.state = result.state
                self.deps.on_commit()
                self._finish(message, EventState.COMMITTED, revision=appended.revision)
                self._timer_outcome(event, done=True)
                await self._snapshot_if_due()
                return
            if isinstance(appended, Duplicate):
                self._finish_duplicate(message, appended)
                self._timer_outcome(event, done=True)
                return
            assert isinstance(appended, Conflict)
            log.warning("instance %s: revision conflict on attempt %d; reloading", self.instance_id, attempt)
            await self._load()
            if self.state is None:
                break
        self._finish(message, EventState.REJECTED, reason=CONFLICT, detail="the instance changed while committing")
        self._timer_outcome(event, done=True)

    async def _snapshot_if_due(self) -> None:
        assert self.state is not None
        if self.state.revision - self._snapshot_revision >= self.deps.config.snapshot_every:
            await self._save_snapshot()

    # Outcomes --------------------------------------------------------------------------------

    def _finish(self, message: Deliver | Create | Migrate, state: EventState | str, **fields: Any) -> None:
        reason = fields.pop("reason", None)
        status = self.deps.tracker.record(
            EventStatus(
                message.event_id, self.instance_id, message.event.name, EventState(state),
                reason=str(reason) if reason is not None else None, **fields,
            )
        )
        self._report(message, status)

    def _report(self, message: Deliver | Create | Migrate, status: EventStatus) -> None:
        if self.definition is not None:
            machine: str | None = self.definition.type
        elif isinstance(message, Create):
            machine = message.definition.type
        else:
            machine = None
        elapsed = asyncio.get_running_loop().time() - message.queued_at if message.queued_at else 0.0
        self.deps.observer.event_finished(machine, status.state.value, status.reason, elapsed)
        extra = {"instance_id": self.instance_id, "machine_type": machine, "event": status.event,
                 "revision": status.revision, "status": status.state.value}
        if status.state is EventState.COMMITTED:
            log.debug("event %s committed", status.event, extra=extra)
        else:
            log.info("event %s %s: %s", status.event, status.state.value, status.reason, extra=extra | {
                "reason": status.reason, "detail": status.detail})
        span = message.span
        if span is not None:
            span.set_attribute("fsm.status", status.state.value)
            if status.revision is not None:
                span.set_attribute("fsm.revision", status.revision)
            if status.reason is not None:
                span.set_attribute("fsm.reason", status.reason)
            if machine:
                span.set_attribute("fsm.machine", machine)
            span.end()

    def _finish_duplicate(self, message: Deliver, duplicate: Duplicate) -> None:
        original = self.deps.tracker.get(duplicate.event_id)
        status = self.deps.tracker.record(
            EventStatus(
                message.event_id, self.instance_id, message.event.name, EventState.COMMITTED,
                revision=duplicate.revision,
                detail=f"duplicate of {duplicate.event_id}" if original is None else original.detail,
                duplicate=True,
            )
        )
        self._report(message, status)

    def _timer_outcome(self, event: Event, *, done: bool) -> None:
        if event.timer_id is not None:
            self.deps.on_timer_outcome(event.timer_id, done)

    def _fail(self, message: Message, exc: Exception) -> None:
        if isinstance(message, (Deliver, Create, Migrate)):
            self._finish(message, EventState.FAILED, reason=ERROR, detail=f"{type(exc).__name__}: {exc}")
            self._timer_outcome(message.event, done=False)

    def _fail_queued(self, detail: str) -> None:
        while not self.queue.empty():
            message = self.queue.get_nowait()
            if isinstance(message, (Deliver, Create, Migrate)):
                self._finish(message, EventState.FAILED, reason=ERROR, detail=detail)
                self._timer_outcome(message.event, done=False)


class trace_context:  # noqa: N801 - used like a function
    """Make ``span`` the current span (without ending it) for the ``with`` block."""

    def __init__(self, span: Any) -> None:
        from opentelemetry import trace

        self._cm = trace.use_span(span, end_on_exit=False)

    def __enter__(self) -> None:
        self._cm.__enter__()

    def __exit__(self, *exc: object) -> None:
        self._cm.__exit__(*exc)


def copy_context(context: Mapping[str, Any]) -> dict[str, Any]:
    """A plain, independent copy of a context, as the log will store it."""
    return copy.deepcopy(dict(context))
