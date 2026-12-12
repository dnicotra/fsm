"""OpenTelemetry setup. The runtime emits spans through the API; this installs an SDK to record them."""

from __future__ import annotations

from typing import Any

from opentelemetry import trace


def configure_tracing(exporter: Any = "console", *, service_name: str = "fsm-server") -> Any:
    """Install a tracer provider that sends spans to ``exporter``.

    ``exporter`` is ``"console"`` (print spans), ``"none"``, or any OpenTelemetry
    ``SpanExporter`` (for example ``OTLPSpanExporter()`` from
    ``opentelemetry-exporter-otlp``). Returns the provider, or None.
    """
    if exporter == "none":
        return None
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter() if exporter == "console" else exporter))
    trace.set_tracer_provider(provider)
    return provider
