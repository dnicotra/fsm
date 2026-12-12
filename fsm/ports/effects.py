"""EffectAdapter port: carries out ``CallAdapter`` effects against outside systems."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol


class EffectAdapter(Protocol):
    async def call(self, payload: Mapping[str, Any], *, instance_id: str, idempotency_key: str) -> None:
        """Do the work, or raise to have the dispatcher retry with backoff.

        Delivery is at least once: the same ``idempotency_key`` can arrive again
        after a crash or a failed acknowledgement.
        """
        ...


class LifecycleAdapter(Protocol):
    """Optional methods an adapter may add; the runtime calls them if present.

    ``start`` runs once the runtime accepts events, so an adapter that listens
    to hardware (a serial port, GPIO interrupts, an MQTT topic) can feed what it
    hears back in with ``runtime.send``. ``stop`` runs first on shutdown.
    """

    async def start(self, runtime: Any) -> None: ...

    async def stop(self) -> None: ...
