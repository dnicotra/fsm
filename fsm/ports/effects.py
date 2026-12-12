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
