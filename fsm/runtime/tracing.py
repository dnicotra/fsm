"""OpenTelemetry spans for events and effects.

The runtime uses only the OpenTelemetry API, which does nothing until an SDK
is configured (see ``fsm.observability.configure_tracing``). Each event gets
one span, ``fsm.event <name>``, from the moment it is queued until it is
committed or refused, with ``fsm.step`` and ``fsm.commit`` children. Effects
dispatched later get ``fsm.effect <kind>`` spans linked to the event's span.
"""

from __future__ import annotations

from collections import OrderedDict

from opentelemetry import trace
from opentelemetry.trace import SpanContext

tracer = trace.get_tracer("fsm")


class SpanIndex:
    """Remembers the span of recent commits, so effect spans can link back to them."""

    def __init__(self, max_size: int = 10_000) -> None:
        self.max_size = max_size
        self._spans: OrderedDict[tuple[str, int], SpanContext] = OrderedDict()

    def remember(self, instance_id: str, revision: int, context: SpanContext) -> None:
        if not context.is_valid:
            return
        self._spans[(instance_id, revision)] = context
        while len(self._spans) > self.max_size:
            self._spans.popitem(last=False)

    def get(self, instance_id: str, revision: int) -> SpanContext | None:
        return self._spans.get((instance_id, revision))
