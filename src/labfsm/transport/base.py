"""The transport protocol.

A transport moves opaque ``bytes`` between runtimes: publish/subscribe with NATS-style
subject wildcards, request/reply, and a small key-value store with per-key TTL used for
ownership leases. Users never touch a transport directly; the runtime, proxies and tree
do. Every implementation must pass ``tests/transport_conformance.py``.

Subjects are dot-separated tokens. In a pattern, ``*`` matches exactly one token and
``>`` (last token only) matches one or more tokens. KV keys follow the same rules, and
:meth:`Transport.kv_watch` takes a pattern.
"""

from __future__ import annotations

import abc
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

Handler = Callable[[str, bytes], Awaitable[None]]
"""Called with ``(subject, payload)`` for each message on a subscription."""

RequestHandler = Callable[[str, bytes], Awaitable[bytes]]
"""Called with ``(subject, payload)``; returns the reply payload."""

KVHandler = Callable[[str, "bytes | None"], Awaitable[None]]
"""Called with ``(key, value)``; ``value`` is ``None`` when the key was deleted or expired."""

ConnectionListener = Callable[[bool], Awaitable[None]]
"""Called with ``True`` on (re)connection and ``False`` on disconnection."""

DEFAULT_BUCKET = "fsm_owners"

DEFAULT_MAX_PAYLOAD = 1024 * 1024
"""NATS's default maximum message size; the in-memory bus uses the same by default."""


class KeyExists(Exception):
    """``kv_create`` found the key already present, or ``kv_update`` lost a race."""


@dataclass(frozen=True)
class KVEntry:
    """A value read from the KV store."""

    key: str
    """The key."""
    value: bytes
    """The stored value."""
    revision: int
    """Revision of this value, for :meth:`Transport.kv_update` and ``kv_delete``."""


class Subscription(abc.ABC):
    """Handle returned by ``subscribe``, ``serve`` and ``kv_watch``."""

    @abc.abstractmethod
    async def unsubscribe(self) -> None:
        """Stop delivery. Idempotent."""


def subject_matches(pattern: str, subject: str) -> bool:
    """Return whether ``subject`` matches the NATS-style ``pattern``.

    Args:
        pattern: A subject pattern, with ``*`` and ``>`` wildcards.
        subject: A concrete subject.
    """
    p_tokens = pattern.split(".")
    s_tokens = subject.split(".")
    for i, tok in enumerate(p_tokens):
        if tok == ">":
            return len(s_tokens) > i
        if i >= len(s_tokens):
            return False
        if tok != "*" and tok != s_tokens[i]:
            return False
    return len(p_tokens) == len(s_tokens)


class Transport(abc.ABC):
    """Abstract async transport. See the module docstring for subject rules."""

    @abc.abstractmethod
    async def connect(self) -> None:
        """Connect. Must be called before any other method; idempotent."""

    @abc.abstractmethod
    async def close(self) -> None:
        """Close the connection and stop every subscription. Idempotent."""

    @property
    @abc.abstractmethod
    def connected(self) -> bool:
        """Whether the transport currently has a working connection."""

    @property
    @abc.abstractmethod
    def max_payload(self) -> int:
        """Largest message (bytes) this transport accepts. Larger publishes, requests,
        replies and KV values raise :class:`~labfsm.errors.PayloadTooLarge`."""

    @abc.abstractmethod
    def add_connection_listener(self, listener: ConnectionListener) -> None:
        """Register a coroutine called on disconnection (``False``) and reconnection.

        Args:
            listener: See :data:`ConnectionListener`.
        """

    # -- pub/sub ---------------------------------------------------------------------

    @abc.abstractmethod
    async def publish(self, subject: str, data: bytes) -> None:
        """Publish ``data`` on ``subject`` (fire and forget).

        Args:
            subject: Subject to publish on.
            data: The payload.
        """

    @abc.abstractmethod
    async def subscribe(self, pattern: str, handler: Handler) -> Subscription:
        """Deliver every message matching ``pattern`` to ``handler``, in order.

        Args:
            pattern: Subject pattern.
            handler: See :data:`Handler`.
        """

    # -- request/reply -----------------------------------------------------------------

    @abc.abstractmethod
    async def request(self, subject: str, data: bytes, timeout: float) -> bytes:
        """Send a request and wait for one reply.

        Args:
            subject: Subject of the service.
            data: The request payload.
            timeout: Seconds to wait for the reply.

        Raises:
            NoResponders: nobody serves ``subject``.
            TransportTimeout: no reply within ``timeout`` seconds.
            TransportClosed: the transport is not connected.
        """

    @abc.abstractmethod
    async def serve(self, subject: str, handler: RequestHandler) -> Subscription:
        """Answer requests on ``subject``. Requests are handled concurrently, but each
        handler is *started* in arrival order. A reply larger than :attr:`max_payload` is
        not sent (it is logged); the requester then times out, as on NATS.

        Args:
            subject: Subject to serve (may be a pattern).
            handler: See :data:`RequestHandler`.
        """

    # -- key/value -------------------------------------------------------------------

    @abc.abstractmethod
    async def kv_put(self, key: str, value: bytes, ttl: float | None = None) -> int:
        """Store ``value``; with ``ttl`` the key expires ``ttl`` s after this put.
        Returns the new revision.

        Args:
            key: KV key (dot-separated tokens).
            value: The value.
            ttl: Lifetime in seconds (``None``: no expiry).
        """

    @abc.abstractmethod
    async def kv_create(self, key: str, value: bytes, ttl: float | None = None) -> int:
        """Store ``value`` only if ``key`` is absent (or expired). Raises :class:`KeyExists`.

        Args:
            key: KV key (dot-separated tokens).
            value: The value.
            ttl: Lifetime in seconds (``None``: no expiry).
        """

    @abc.abstractmethod
    async def kv_update(
        self, key: str, value: bytes, revision: int, ttl: float | None = None
    ) -> int:
        """Store ``value`` only if the current revision is ``revision``.
        Raises :class:`KeyExists` otherwise.

        Args:
            key: KV key (dot-separated tokens).
            value: The value.
            revision: The revision the caller last read.
            ttl: Lifetime in seconds (``None``: no expiry).
        """

    @abc.abstractmethod
    async def kv_get(self, key: str) -> KVEntry | None:
        """Return the live entry for ``key`` or ``None``.

        Args:
            key: KV key (dot-separated tokens).
        """

    @abc.abstractmethod
    async def kv_delete(self, key: str, revision: int | None = None) -> None:
        """Delete ``key`` (only at ``revision`` if given; otherwise unconditionally).

        Args:
            key: KV key (dot-separated tokens).
            revision: Delete only if this is the current revision.
        """

    @abc.abstractmethod
    async def kv_watch(self, pattern: str, handler: KVHandler) -> Subscription:
        """Call ``handler`` for every live key matching ``pattern`` now, then for every
        change (put, delete, expiry). Returns only once the current entries have been
        delivered to ``handler``.

        Args:
            pattern: Key pattern.
            handler: See :data:`KVHandler`.
        """
