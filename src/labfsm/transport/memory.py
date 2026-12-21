"""In-process transport.

A :class:`MemoryBus` plays the role of the NATS server; each :class:`MemoryTransport` is
one client connection to it. Several runtimes in one process each get their own
connection, which lets tests disconnect one of them (:meth:`MemoryTransport.set_connected`)
exactly like a network drop. Payloads are bytes, as on the wire.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import time
from dataclasses import dataclass, field

from ..errors import NoResponders, PayloadTooLarge, TransportClosed, TransportTimeout
from .base import (
    DEFAULT_MAX_PAYLOAD,
    ConnectionListener,
    Handler,
    KeyExists,
    KVEntry,
    KVHandler,
    RequestHandler,
    Subscription,
    Transport,
    subject_matches,
)

__all__ = ["MemoryBus", "MemoryTransport"]

log = logging.getLogger("labfsm.transport.memory")


@dataclass
class _KVItem:
    value: bytes
    revision: int
    expires_at: float | None
    timer: asyncio.TimerHandle | None = None


class _Sub(Subscription):
    """An ordered delivery queue feeding one handler."""

    def __init__(self, owner: MemoryTransport, pattern: str, handler: Handler) -> None:
        self.owner = owner
        self.pattern = pattern
        self.handler = handler
        self.queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self.task = asyncio.get_running_loop().create_task(self._run())
        self.closed = False

    async def _run(self) -> None:
        while True:
            subject, data = await self.queue.get()
            try:
                await self.handler(subject, data)
            except Exception:  # a broken handler must not kill delivery
                log.exception("subscription handler failed on %s", subject)

    async def unsubscribe(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.owner._subs.discard(self)
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task


class _Server(Subscription):
    def __init__(self, owner: MemoryTransport, subject: str, handler: RequestHandler) -> None:
        self.owner = owner
        self.subject = subject
        self.handler = handler
        self.closed = False

    async def unsubscribe(self) -> None:
        self.closed = True
        self.owner._servers.discard(self)


class _Watch(Subscription):
    def __init__(self, owner: MemoryTransport, pattern: str, handler: KVHandler) -> None:
        self.owner = owner
        self.pattern = pattern
        self.inner = _Sub(owner, pattern, self._deliver)
        self.handler = handler
        self.synced: asyncio.Event | None = asyncio.Event()

    async def _deliver(self, key: str, data: bytes) -> None:
        if key == "" and self.synced is not None:
            self.synced.set()
            return
        await self.handler(key, data if data else None)

    def push(self, key: str, value: bytes | None) -> None:
        self.inner.queue.put_nowait((key, value or b""))

    async def unsubscribe(self) -> None:
        self.owner._watches.discard(self)
        await self.inner.unsubscribe()


@dataclass
class MemoryBus:
    """Shared in-process broker (the equivalent of one NATS server)."""

    max_payload: int = DEFAULT_MAX_PAYLOAD
    """Largest message accepted, like a NATS server's ``max_payload``."""
    clients: set[MemoryTransport] = field(default_factory=set)
    """Connections on the bus."""
    kv: dict[str, _KVItem] = field(default_factory=dict)
    """The key-value store."""
    _rev: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def transport(self) -> MemoryTransport:
        """Open a new client connection on this bus."""
        return MemoryTransport(self)

    # -- KV internals -----------------------------------------------------------------

    def _live(self, key: str) -> _KVItem | None:
        item = self.kv.get(key)
        if item is None:
            return None
        if item.expires_at is not None and item.expires_at <= time.monotonic():
            self._remove(key, notify=True)
            return None
        return item

    def _store(self, key: str, value: bytes, ttl: float | None) -> int:
        old = self.kv.get(key)
        if old is not None and old.timer is not None:
            old.timer.cancel()
        rev = next(self._rev)
        expires = time.monotonic() + ttl if ttl else None
        item = _KVItem(value, rev, expires)
        if ttl:
            loop = asyncio.get_running_loop()
            item.timer = loop.call_later(ttl, self._expire, key, rev)
        self.kv[key] = item
        self._notify(key, value)
        return rev

    def _expire(self, key: str, rev: int) -> None:
        item = self.kv.get(key)
        if item is not None and item.revision == rev:
            self._remove(key, notify=True)

    def _remove(self, key: str, notify: bool) -> None:
        item = self.kv.pop(key, None)
        if item is not None and item.timer is not None:
            item.timer.cancel()
        if notify and item is not None:
            self._notify(key, None)

    def _notify(self, key: str, value: bytes | None) -> None:
        for client in list(self.clients):
            if not client._connected:
                continue
            for w in list(client._watches):
                if subject_matches(w.pattern, key):
                    w.push(key, value)


class MemoryTransport(Transport):
    """One client connection to a :class:`MemoryBus`."""

    def __init__(self, bus: MemoryBus | None = None) -> None:
        """
        Args:
            bus: The bus to join; a new private one if ``None``. Transports on the same bus
                reach each other.
        """
        self.bus = bus if bus is not None else MemoryBus()
        self._subs: set[_Sub] = set()
        self._servers: set[_Server] = set()
        self._watches: set[_Watch] = set()
        self._connected = False
        self._closed = False
        self._listeners: list[ConnectionListener] = []
        self._tasks: set[asyncio.Task[None]] = set()

    # -- lifecycle --------------------------------------------------------------------

    async def connect(self) -> None:
        """Join the bus. Idempotent.

        Raises:
            TransportClosed: the transport was closed.
        """
        if self._closed:
            raise TransportClosed("transport closed")
        self.bus.clients.add(self)
        self._connected = True

    async def close(self) -> None:
        """Leave the bus and stop every subscription, server and watch. Idempotent."""
        if self._closed:
            return
        self._closed = True
        self._connected = False
        self.bus.clients.discard(self)
        for s in list(self._subs):
            await s.unsubscribe()
        for w in list(self._watches):
            await w.unsubscribe()
        self._servers.clear()
        for t in list(self._tasks):
            t.cancel()

    @property
    def connected(self) -> bool:
        """Whether this connection is on the bus (see :meth:`set_connected`)."""
        return self._connected

    def add_connection_listener(self, listener: ConnectionListener) -> None:
        """Register a coroutine called by :meth:`set_connected` with the new state.

        Args:
            listener: Called with ``True`` or ``False``.
        """
        self._listeners.append(listener)

    @property
    def max_payload(self) -> int:
        """The bus's ``max_payload`` (1 MiB unless the bus was given another)."""
        return self.bus.max_payload

    def _check_size(self, data: bytes, what: str = "message") -> None:
        if len(data) > self.bus.max_payload:
            raise PayloadTooLarge(len(data), self.bus.max_payload, what)

    async def set_connected(self, connected: bool) -> None:
        """Simulate a network drop (``False``) or its recovery (``True``).

        While disconnected nothing is delivered to or from this connection, requests to it
        get no responders, and KV changes are missed; on reconnection KV watches replay the
        current contents (as a NATS watcher re-subscribing would).

        Args:
            connected: ``False`` to drop the connection, ``True`` to restore it.
        """
        if connected == self._connected or self._closed:
            return
        self._connected = connected
        if connected:
            for w in list(self._watches):
                for key, item in list(self.bus.kv.items()):
                    if subject_matches(w.pattern, key) and self.bus._live(key) is not None:
                        w.push(key, item.value)
        for listener in list(self._listeners):
            self._spawn(listener(connected))

    def _spawn(self, coro: object) -> None:
        task: asyncio.Task[None] = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _check(self) -> None:
        if not self._connected:
            raise TransportClosed("not connected")

    # -- pub/sub ----------------------------------------------------------------------

    async def publish(self, subject: str, data: bytes) -> None:
        """Publish ``data`` on ``subject``; dropped silently while disconnected.

        Args:
            subject: Subject to publish on.
            data: The payload.

        Raises:
            PayloadTooLarge: ``data`` is larger than :attr:`max_payload`.
        """
        self._check_size(data)
        if not self._connected:
            return  # dropped, like a publish during a network outage
        for client in list(self.bus.clients):
            if not client._connected:
                continue
            for sub in list(client._subs):
                if not sub.closed and subject_matches(sub.pattern, subject):
                    sub.queue.put_nowait((subject, data))

    async def subscribe(self, pattern: str, handler: Handler) -> Subscription:
        """Deliver every message matching ``pattern`` to ``handler``, in order.

        Args:
            pattern: Subject pattern.
            handler: Called with ``(subject, payload)``.
        """
        self._check()
        sub = _Sub(self, pattern, handler)
        self._subs.add(sub)
        return sub

    # -- request/reply ----------------------------------------------------------------

    async def request(self, subject: str, data: bytes, timeout: float) -> bytes:
        """Send a request to the first server of ``subject`` and wait for its reply.

        Like NATS, a plain subscription to ``subject`` with no server makes the request time
        out rather than fail fast, and a reply larger than :attr:`max_payload` is not sent.

        Args:
            subject: Subject of the service.
            data: The request payload.
            timeout: Seconds to wait for the reply.

        Raises:
            NoResponders: nobody serves or subscribes to ``subject``.
            TransportTimeout: no reply within ``timeout`` seconds.
            TransportClosed: the transport is not connected.
        """
        self._check()
        self._check_size(data, "request")
        server = None
        for client in self.bus.clients:
            if not client._connected:
                continue
            for s in client._servers:
                if not s.closed and subject_matches(s.subject, subject):
                    server = s
                    break
            if server:
                break
        if server is None:
            # As on NATS, a plain subscription matching the subject is a "responder" that
            # never answers: the request then times out instead of failing fast.
            listeners = [
                sub
                for client in self.bus.clients
                if client._connected
                for sub in client._subs
                if not sub.closed and subject_matches(sub.pattern, subject)
            ]
            if not listeners:
                raise NoResponders(subject)
            for sub in listeners:
                sub.queue.put_nowait((subject, data))
            await asyncio.sleep(timeout)
            raise TransportTimeout(subject)
        task: asyncio.Future[bytes] = asyncio.ensure_future(server.handler(subject, data))
        try:
            async with asyncio.timeout(timeout):
                reply = await asyncio.shield(task)
        except TimeoutError as err:
            raise TransportTimeout(subject) from err
        if len(reply) > self.bus.max_payload:
            # NATS refuses to send it: the responder logs, the requester times out
            log.error(
                "reply on %s too large (%d > %d bytes): not sent",
                subject,
                len(reply),
                self.bus.max_payload,
            )
            await asyncio.sleep(timeout)
            raise TransportTimeout(subject)
        if not server.owner._connected or not self._connected:
            raise TransportTimeout(subject)
        return reply

    async def serve(self, subject: str, handler: RequestHandler) -> Subscription:
        """Answer requests on ``subject`` with ``handler``.

        Args:
            subject: Subject to serve (may be a pattern).
            handler: Called with ``(subject, payload)``; returns the reply.
        """
        self._check()
        server = _Server(self, subject, handler)
        self._servers.add(server)
        return server

    # -- KV ---------------------------------------------------------------------------

    async def kv_put(self, key: str, value: bytes, ttl: float | None = None) -> int:
        """Store ``value``; with ``ttl`` the key expires ``ttl`` s after this put.
        Returns the new revision.

        Args:
            key: KV key (dot-separated tokens).
            value: The value.
            ttl: Lifetime in seconds (``None``: no expiry).
        """
        self._check()
        self._check_size(value, "KV value")
        return self.bus._store(key, value, ttl)

    async def kv_create(self, key: str, value: bytes, ttl: float | None = None) -> int:
        """Store ``value`` only if ``key`` is absent (or expired). Raises :class:`KeyExists`.

        Args:
            key: KV key (dot-separated tokens).
            value: The value.
            ttl: Lifetime in seconds (``None``: no expiry).
        """
        self._check()
        self._check_size(value, "KV value")
        if self.bus._live(key) is not None:
            raise KeyExists(key)
        return self.bus._store(key, value, ttl)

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
        self._check()
        self._check_size(value, "KV value")
        item = self.bus._live(key)
        if item is None or item.revision != revision:
            raise KeyExists(key)
        return self.bus._store(key, value, ttl)

    async def kv_get(self, key: str) -> KVEntry | None:
        """Return the live entry for ``key`` or ``None``.

        Args:
            key: KV key (dot-separated tokens).
        """
        self._check()
        item = self.bus._live(key)
        return None if item is None else KVEntry(key, item.value, item.revision)

    async def kv_delete(self, key: str, revision: int | None = None) -> None:
        """Delete ``key``; with ``revision``, only at that revision (else :class:`KeyExists`).

        A missing key is not an error.

        Args:
            key: KV key (dot-separated tokens).
            revision: Delete only if this is the current revision.
        """
        self._check()
        item = self.bus._live(key)
        if item is None:
            return
        if revision is not None and item.revision != revision:
            raise KeyExists(key)
        self.bus._remove(key, notify=True)

    async def kv_watch(self, pattern: str, handler: KVHandler) -> Subscription:
        """Call ``handler`` for every live key matching ``pattern`` now, then for every
        change (put, delete, expiry). Returns once the current entries are delivered.

        Args:
            pattern: Key pattern.
            handler: Called with ``(key, value)``; ``value`` is ``None`` for a deletion or expiry.
        """
        self._check()
        watch = _Watch(self, pattern, handler)
        self._watches.add(watch)
        for key in list(self.bus.kv):
            item = self.bus._live(key)
            if item is not None and subject_matches(pattern, key):
                watch.push(key, item.value)
        watch.inner.queue.put_nowait(("", b""))  # sentinel: initial entries delivered
        assert watch.synced is not None
        await watch.synced.wait()
        return watch
