"""Transports: ``memory`` (in-process) and ``nats`` (optional extra ``[nats]``)."""

from __future__ import annotations

from .base import KeyExists, KVEntry, Subscription, Transport, subject_matches
from .memory import MemoryBus, MemoryTransport

__all__ = [
    "KVEntry",
    "KeyExists",
    "MemoryBus",
    "MemoryTransport",
    "Subscription",
    "Transport",
    "make_transport",
    "subject_matches",
]


def make_transport(url: str) -> Transport:
    """Build a transport from a URL: ``nats://host:4222`` or ``memory://`` (a new private
    in-process bus)."""
    if url.startswith("memory://"):
        return MemoryBus().transport()
    if url.startswith(("nats://", "tls://", "ws://", "wss://")):
        try:
            from .nats import NatsTransport
        except ImportError as err:  # pragma: no cover - depends on extras
            raise ImportError(
                "the NATS transport needs the 'nats' extra: pip install statemachine-dist[nats]"
            ) from err
        return NatsTransport(url)
    raise ValueError(f"unsupported bus URL {url!r} (use nats://host:port or memory://)")
