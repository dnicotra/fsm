"""Prometheus metrics for one runtime.

Counters and histograms are updated as work happens (through the runtime's
observer hooks); gauges such as mailbox depth, outbox lag and timer lag are
measured when ``/metrics`` is scraped.

========================================  =========  ==================================================
Metric                                    Type       Meaning
========================================  =========  ==================================================
fsm_events_total{machine,status}          counter    events by final status (committed, rejected, ...)
fsm_events_rejected_total{machine,reason} counter    refused events by reason (guards_failed, ...)
fsm_event_latency_seconds{machine}        histogram  from queued to committed or refused
fsm_step_seconds{machine}                 histogram  time in the pure engine step
fsm_commit_seconds                        histogram  time in the store append
fsm_effects_total{kind,result}            counter    outbox items by effect kind and ok/retry/dropped
fsm_active_actors                         gauge      live instance actors
fsm_mailbox_depth{stat}                   gauge      queued events: total, and the deepest mailbox
fsm_outbox_pending                        gauge      outbox items not yet delivered
fsm_outbox_lag_seconds                    gauge      age of the oldest undelivered outbox item
fsm_timers_pending                        gauge      timers waiting to fire
fsm_timer_lag_seconds                     gauge      how overdue the most overdue timer is
fsm_machines_loaded                       gauge      loaded (type, version) pairs
========================================  =========  ==================================================
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from fsm.runtime.observer import Observer

if TYPE_CHECKING:
    from fsm.runtime import Runtime

_FAST = (0.0001, 0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0)
_LATENCY = (0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 30.0)


class Metrics(Observer):
    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        r = self.registry
        self.events = Counter("fsm_events_total", "Events by final status", ["machine", "status"], registry=r)
        self.rejected = Counter("fsm_events_rejected_total", "Refused events by reason", ["machine", "reason"],
                                registry=r)
        self.latency = Histogram("fsm_event_latency_seconds", "Queued to final status", ["machine"],
                                 buckets=_LATENCY, registry=r)
        self.step = Histogram("fsm_step_seconds", "Engine step duration", ["machine"], buckets=_FAST, registry=r)
        self.commit = Histogram("fsm_commit_seconds", "Store append duration", buckets=_FAST, registry=r)
        self.effects = Counter("fsm_effects_total", "Dispatched outbox items", ["kind", "result"], registry=r)
        self.actors = Gauge("fsm_active_actors", "Live instance actors", registry=r)
        self.mailbox = Gauge("fsm_mailbox_depth", "Queued events", ["stat"], registry=r)
        self.outbox_pending = Gauge("fsm_outbox_pending", "Undelivered outbox items", registry=r)
        self.outbox_lag = Gauge("fsm_outbox_lag_seconds", "Age of the oldest undelivered outbox item", registry=r)
        self.timers_pending = Gauge("fsm_timers_pending", "Timers waiting to fire", registry=r)
        self.timer_lag = Gauge("fsm_timer_lag_seconds", "How overdue the most overdue timer is", registry=r)
        self.machines = Gauge("fsm_machines_loaded", "Loaded machine versions", registry=r)

    # Observer hooks ----------------------------------------------------------------------------

    def event_finished(self, machine_type: str | None, status: str, reason: str | None, seconds: float) -> None:
        machine = machine_type or "unknown"
        self.events.labels(machine, status).inc()
        if reason is not None and status == "rejected":
            self.rejected.labels(machine, reason).inc()
        self.latency.labels(machine).observe(seconds)

    def step_timed(self, machine_type: str, seconds: float) -> None:
        self.step.labels(machine_type).observe(seconds)

    def commit_timed(self, seconds: float) -> None:
        self.commit.observe(seconds)

    def effect_done(self, kind: str, result: str) -> None:
        self.effects.labels(kind, result).inc()

    # Scrape ---------------------------------------------------------------------------------------

    async def measure(self, runtime: Runtime) -> None:
        """Refresh the gauges that are read from the runtime's current state."""
        now = runtime.clock.now()
        depths = runtime.router.mailbox_depths()
        self.actors.set(runtime.live_actors())
        self.mailbox.labels("total").set(sum(depths))
        self.mailbox.labels("max").set(max(depths, default=0))
        oldest = await runtime.store.pending_outbox(1, now=float("inf"))
        self.outbox_lag.set(max(0.0, now - oldest[0].created_at) if oldest else 0.0)
        outbox_size = getattr(runtime.store, "outbox_size", None)
        if outbox_size is not None:
            self.outbox_pending.set(await outbox_size())
        pending = runtime.timers.pending()
        self.timers_pending.set(len(pending))
        overdue = [now - row.due_at for row in pending if row.due_at <= now]
        self.timer_lag.set(max(overdue, default=0.0))
        self.machines.set(len(runtime.registry))

    async def render(self, runtime: Runtime) -> tuple[bytes, str]:
        await self.measure(runtime)
        return generate_latest(self.registry), CONTENT_TYPE_LATEST


def enable_observability(runtime: Runtime, metrics: Metrics | None = None) -> Metrics:
    """Collect Prometheus metrics for ``runtime`` and serve them on ``/metrics``."""
    metrics = metrics or Metrics()
    runtime.observers.add(metrics)
    runtime.metrics = metrics
    return metrics
