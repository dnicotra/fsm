"""Effect dispatcher: drains the outbox after commit and carries out each effect at least once.

- ``Notify`` is published on the event bus, wrapped with the instance id,
  machine type and revision.
- ``SendEvent`` goes back through the router, with an idempotency key derived
  from the outbox item, so a redelivery is dropped by the target.
- ``StartTimer`` and ``CancelTimer`` go to the timer service.
- ``CallAdapter`` goes to the effect adapter of that name.

An item is acknowledged only after its effect succeeded. A failure is retried
with exponential backoff; an effect that can never succeed (an event for an
instance that does not exist) is dropped and logged.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping

from fsm.config import RuntimeConfig
from fsm.core import CallAdapter, CancelTimer, Event, Notify, SendEvent, StartTimer
from fsm.ports import BusMessage, Clock, EffectAdapter, EventBus, EventStore, OutboxItem, TimerRow

from ._aio import wait_first
from opentelemetry.trace import Link

from .errors import UnknownInstance
from .observer import Observer
from .router import Router
from .timers import TimerService
from .tracing import SpanIndex, tracer

log = logging.getLogger("fsm.runtime.dispatcher")


class PermanentFailure(Exception):
    """Retrying will not help; the item is acknowledged and dropped."""


class Dispatcher:
    def __init__(
        self,
        store: EventStore,
        bus: EventBus,
        router: Router,
        timers: TimerService,
        adapters: Mapping[str, EffectAdapter],
        clock: Clock,
        config: RuntimeConfig,
        observer: Observer | None = None,
        spans: SpanIndex | None = None,
    ) -> None:
        self.observer = observer or Observer()
        self.spans = spans or SpanIndex()
        self.store = store
        self.bus = bus
        self.router = router
        self.timers = timers
        self.adapters = dict(adapters)
        self.clock = clock
        self.config = config
        self._wake = asyncio.Event()
        self._busy = False

    def wake(self) -> None:
        self._wake.set()

    async def idle(self) -> bool:
        return not self._busy and not await self.store.pending_outbox(1, self.clock.now())

    async def run(self) -> None:
        while True:
            self._wake.clear()
            try:
                count = await self.dispatch_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - e.g. the store is unavailable; try again later
                log.exception("outbox dispatch failed")
                count = 0
            if count < self.config.outbox_batch:
                deadline = self.clock.now() + self.config.outbox_poll_interval
                await wait_first(self._wake.wait(), self.clock.sleep_until(deadline))

    async def dispatch_once(self) -> int:
        self._busy = True
        try:
            items = await self.store.pending_outbox(self.config.outbox_batch, self.clock.now())
            for item in items:
                await self._dispatch(item)
            return len(items)
        finally:
            self._busy = False

    async def _dispatch(self, item: OutboxItem) -> None:
        kind = item.effect.kind
        origin = self.spans.get(item.instance_id, item.revision)
        extra = {"instance_id": item.instance_id, "machine_type": item.machine_type, "revision": item.revision,
                 "effect": kind}
        with tracer.start_as_current_span(
            f"fsm.effect {kind}",
            links=[Link(origin)] if origin is not None else None,
            attributes={"fsm.instance_id": item.instance_id, "fsm.revision": item.revision,
                        "fsm.effect": kind, "fsm.attempt": item.attempts + 1},
        ) as span:
            try:
                await self._execute(item)
            except PermanentFailure as exc:
                log.error("dropping %s effect from %s: %s", kind, item.idempotency_key, exc, extra=extra)
                span.set_attribute("fsm.result", "dropped")
                self.observer.effect_done(kind, "dropped")
            except Exception as exc:  # noqa: BLE001 - retried with backoff
                delay = min(self.config.retry_max, self.config.retry_initial * 2**item.attempts)
                log.warning("%s effect from %s failed (%s); retrying in %.1fs",
                            kind, item.idempotency_key, exc, delay, extra=extra)
                span.set_attribute("fsm.result", "retry")
                self.observer.effect_done(kind, "retry")
                await self.store.retry_outbox(item.id, self.clock.now() + delay, f"{type(exc).__name__}: {exc}")
                return
            else:
                span.set_attribute("fsm.result", "ok")
                self.observer.effect_done(kind, "ok")
        await self.store.ack_outbox([item.id])

    async def _execute(self, item: OutboxItem) -> None:
        effect = item.effect
        if isinstance(effect, Notify):
            await self.bus.publish(
                BusMessage(effect.topic, effect.payload, item.instance_id, item.machine_type, item.revision,
                           self.clock.now())
            )
        elif isinstance(effect, SendEvent):
            event = Event(effect.event, dict(effect.payload), effect.instance_id,
                          idempotency_key=item.idempotency_key, ts=self.clock.now())
            try:
                await self.router.send(event)
            except UnknownInstance as exc:
                raise PermanentFailure(f"no instance {effect.instance_id!r}") from exc
        elif isinstance(effect, StartTimer):
            await self.timers.schedule(TimerRow.from_effect(effect))
        elif isinstance(effect, CancelTimer):
            await self.timers.cancel(effect.timer_id)
        elif isinstance(effect, CallAdapter):
            adapter = self.adapters.get(effect.adapter)
            if adapter is None:
                raise LookupError(f"no effect adapter named {effect.adapter!r}")
            await adapter.call(effect.payload, instance_id=item.instance_id, idempotency_key=item.idempotency_key)
        else:
            raise PermanentFailure(f"unknown effect {effect!r}")
