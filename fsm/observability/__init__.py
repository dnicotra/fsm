"""Observability: Prometheus metrics, OpenTelemetry tracing and structured JSON logs.

    from fsm.observability import configure_logging, configure_tracing, enable_observability

    configure_logging("info", json_format=True)
    configure_tracing("console")        # or your own SpanExporter
    metrics = enable_observability(runtime)
"""

from .logging import JsonFormatter, configure_logging
from .metrics import Metrics, enable_observability
from .tracing import configure_tracing

__all__ = ["JsonFormatter", "Metrics", "configure_logging", "configure_tracing", "enable_observability"]
