"""NATS transport (optional extra ``[nats]``).

Pub/sub and request/reply map directly onto core NATS; the KV store is a JetStream
key-value bucket (the server must run with JetStream enabled: ``nats-server -js``).

JetStream KV on nats-server 2.10 has no per-key TTL for updates, so values are stored in
an envelope ``{"v": value, "exp": expiry_wall_time | None}``: expired entries read as
absent, and watchers report a deletion when an entry's expiry passes without renewal
(see ``docs/notes/decisions.md``, D12).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

import msgpack
import nats.errors as nerr
import nats.js.errors as jerr
from nats.aio.client import Client
from nats.aio.msg import Msg

from ..errors import (
    BusUnreachable,
    NoResponders,
    PayloadTooLarge,
    TransportClosed,
    TransportError,
    TransportTimeout,
)
from .base import (
    DEFAULT_BUCKET,
    ConnectionListener,
    Handler,
    KeyExists,
    KVEntry,
    KVHandler,
    RequestHandler,
    Subscription,
    Transport,
)

__all__ = ["NatsTransport"]

log = logging.getLogger("labfsm.transport.nats")

_CLOSED = (nerr.ConnectionClosedError, nerr.ConnectionDrainingError, nerr.OutboundBufferLimitError)


def _pack(value: bytes, ttl: float | None) -> bytes:
    exp = time.time() + ttl if ttl else None
    data: bytes = msgpack.packb({"v": value, "exp": exp}, use_bin_type=True)
    return data


def _unpack(raw: bytes) -> tuple[bytes, float | None]:
    d = msgpack.unpackb(raw, raw=False)
    return d["v"], d["exp"]


def _expired(exp: float | None) -> bool:
    return exp is not None and exp <= time.time()


class _NatsSub(Subscription):
    def __init__(self, sub: Any) -> None:
        self._sub = sub
        self._done = False

    async def unsubscribe(self) -> None:
        if self._done:
            return
        self._done = True
        with contextlib.suppress(Exception):
            await self._sub.unsubscribe()


class _NatsWatch(Subscription):
    def __init__(self, transport: NatsTransport, pattern: str, handler: KVHandler) -> None:
        self.transport = transport
        self.pattern = pattern
        self.handler = handler
        self.task: asyncio.Task[None] | None = None
        self.watcher: Any = None
        self.live: dict[str, int] = {}
        self.timers: dict[str, asyncio.TimerHandle] = {}
        self._queue: asyncio.Queue[tuple[str, bytes | None]] = asyncio.Queue()
        self._deliver_task: asyncio.Task[None] | None = None
        self.synced = asyncio.Event()

    async def start(self) -> None:
        kv = await self.transport._kv()
        self.watcher = await kv.watch(self.pattern)
        loop = asyncio.get_running_loop()
        self.task = loop.create_task(self._run())
        self._deliver_task = loop.create_task(self._deliver())

    async def _deliver(self) -> None:
        while True:
            key, value = await self._queue.get()
            if key == "":
                self.synced.set()
                continue
            try:
                await self.handler(key, value)
            except Exception:
                log.exception("KV watch handler failed for %s", key)

    def _expire(self, key: str, revision: int) -> None:
        if self.live.get(key) == revision:
            del self.live[key]
            self._queue.put_nowait((key, None))

    async def _run(self) -> None:
        async for entry in self.watcher:
            if entry is None:
                self._queue.put_nowait(("", None))  # end of the initial values
                continue
            key = entry.key
            timer = self.timers.pop(key, None)
            if timer is not None:
                timer.cancel()
            if entry.operation in ("DEL", "PURGE") or entry.value is None:
                if self.live.pop(key, None) is not None:
                    self._queue.put_nowait((key, None))
                continue
            try:
                value, exp = _unpack(entry.value)
            except Exception:
                log.warning("undecodable KV entry %s", key)
                continue
            if _expired(exp):
                if self.live.pop(key, None) is not None:
                    self._queue.put_nowait((key, None))
                continue
            self.live[key] = entry.revision
            self._queue.put_nowait((key, value))
            if exp is not None:
                delay = max(0.0, exp - time.time())
                self.timers[key] = asyncio.get_running_loop().call_later(
                    delay, self._expire, key, entry.revision
                )

    async def unsubscribe(self) -> None:
        for timer in self.timers.values():
            timer.cancel()
        for task in (self.task, self._deliver_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if self.watcher is not None:
            with contextlib.suppress(Exception):
                await self.watcher.stop()
        self.transport._watches.discard(self)


class NatsTransport(Transport):
    """Transport over a NATS server (``nats://host:4222``).

    Once connected, the transport reconnects forever after a server outage. The first
    connection also retries forever unless ``initial_connect_timeout`` is given: then
    :meth:`connect` raises :class:`~labfsm.errors.BusUnreachable` when no connection is
    made within that many seconds (what one-shot clients such as the CLI want; runtimes
    keep the default and wait for the server). ``connect_timeout`` bounds each attempt.
    """

    def __init__(
        self,
        url: str = "nats://127.0.0.1:4222",
        *,
        bucket: str = DEFAULT_BUCKET,
        name: str | None = None,
        reconnect_wait: float = 0.5,
        connect_timeout: float = 2.0,
        initial_connect_timeout: float | None = None,
    ) -> None:
        """
        Args:
            url: Server URL.
            bucket: JetStream KV bucket for leases and parent links (created if missing).
            name: Connection name shown by the server (default ``"labfsm"``).
            reconnect_wait: Seconds between reconnection attempts.
            connect_timeout: Seconds allowed for each connection attempt.
            initial_connect_timeout: Seconds to wait for the first connection before
                :meth:`connect` raises :class:`~labfsm.errors.BusUnreachable` (``None``: wait
                forever).
        """
        self.url = url
        self.bucket = bucket
        self.name = name
        self.reconnect_wait = reconnect_wait
        self.connect_timeout = connect_timeout
        self.initial_connect_timeout = initial_connect_timeout
        self._nc: Client | None = None
        self._kv_obj: Any = None
        self._kv_lock = asyncio.Lock()
        self._listeners: list[ConnectionListener] = []
        self._watches: set[_NatsWatch] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    # -- lifecycle --------------------------------------------------------------------

    async def connect(self) -> None:
        """Connect to the server. Idempotent.

        Raises:
            BusUnreachable: no connection within ``initial_connect_timeout``.
            TransportClosed: the transport was closed, or the connection failed outright.
        """
        if self._nc is not None:
            return
        if self._closed:
            raise TransportClosed("transport closed")
        nc = Client()
        options: dict[str, Any] = {  # nats-py annotates the times as int; floats work
            "name": self.name or "labfsm",
            "allow_reconnect": True,
            "max_reconnect_attempts": -1,
            "reconnect_time_wait": self.reconnect_wait,
            "connect_timeout": self.connect_timeout,
            "ping_interval": 2,
            "max_outstanding_pings": 2,
            "disconnected_cb": self._on_disconnected,
            "reconnected_cb": self._on_reconnected,
            "error_cb": self._on_error,
        }
        try:
            async with asyncio.timeout(self.initial_connect_timeout):
                await nc.connect(self.url, **options)
        except TimeoutError as err:
            with contextlib.suppress(Exception):
                await nc.close()
            raise BusUnreachable(self.url) from err
        except Exception as err:
            raise TransportClosed(f"cannot connect to {self.url}: {err}") from err
        self._nc = nc

    async def close(self) -> None:
        """Stop every KV watch and close the connection. Idempotent."""
        if self._closed:
            return
        self._closed = True
        for w in list(self._watches):
            await w.unsubscribe()
        for t in list(self._tasks):
            t.cancel()
        if self._nc is not None:
            with contextlib.suppress(Exception):
                await self._nc.close()

    @property
    def connected(self) -> bool:
        """Whether the connection to the server is up (not reconnecting, not closed)."""
        return self._nc is not None and self._nc.is_connected and not self._closed

    def add_connection_listener(self, listener: ConnectionListener) -> None:
        """Register a coroutine called on disconnection (``False``) and reconnection.

        Args:
            listener: Called with ``True`` or ``False``.
        """
        self._listeners.append(listener)

    @property
    def max_payload(self) -> int:
        """The server's ``max_payload`` (announced at connection)."""
        return int(self.nc.max_payload)

    def _check_size(self, data: bytes, what: str = "message") -> None:
        if len(data) > self.max_payload:
            raise PayloadTooLarge(len(data), self.max_payload, what)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _on_disconnected(self) -> None:
        if self._closed or self._nc is None:  # closed, or a first connection given up
            return
        log.warning("disconnected from %s", self.url)
        for listener in list(self._listeners):
            self._spawn(listener(False))

    async def _on_reconnected(self) -> None:
        log.info("reconnected to %s", self.url)
        for listener in list(self._listeners):
            self._spawn(listener(True))

    async def _on_error(self, err: Exception) -> None:
        if not self._closed:
            log.debug("nats error: %s", err)

    @property
    def nc(self) -> Client:
        """The underlying nats-py client.

        Raises:
            TransportClosed: not connected yet, or closed.
        """
        if self._nc is None or self._closed:
            raise TransportClosed("not connected")
        return self._nc

    # -- pub/sub ----------------------------------------------------------------------

    async def publish(self, subject: str, data: bytes) -> None:
        """Publish ``data`` on ``subject`` (fire and forget).

        Args:
            subject: Subject to publish on.
            data: The payload.

        Raises:
            PayloadTooLarge: ``data`` is larger than :attr:`max_payload`.
            TransportClosed: the connection is closed.
        """
        self._check_size(data)
        try:
            await self.nc.publish(subject, data)
        except _CLOSED as err:
            raise TransportClosed(str(err)) from err
        except nerr.Error as err:
            raise TransportError(str(err)) from err

    async def subscribe(self, pattern: str, handler: Handler) -> Subscription:
        """Deliver every message matching ``pattern`` to ``handler``, in order.

        Exceptions raised by ``handler`` are logged, not propagated.

        Args:
            pattern: Subject pattern.
            handler: Called with ``(subject, payload)``.
        """

        async def cb(msg: Msg) -> None:
            try:
                await handler(msg.subject, msg.data)
            except Exception:
                log.exception("subscription handler failed on %s", msg.subject)

        try:
            sub = await self.nc.subscribe(pattern, cb=cb, pending_msgs_limit=1_000_000)
        except nerr.Error as err:
            raise TransportError(str(err)) from err
        return _NatsSub(sub)

    # -- request/reply ----------------------------------------------------------------

    async def request(self, subject: str, data: bytes, timeout: float) -> bytes:
        """Send a request and wait for one reply.

        Args:
            subject: Subject of the service.
            data: The request payload.
            timeout: Seconds to wait for the reply.

        Raises:
            NoResponders: nobody serves ``subject``.
            TransportTimeout: no reply within ``timeout`` seconds.
            TransportClosed: the transport is not connected or is reconnecting.
        """
        self._check_size(data, "request")
        try:
            msg = await self.nc.request(subject, data, timeout=timeout)
        except nerr.NoRespondersError as err:
            raise NoResponders(subject) from err
        except nerr.TimeoutError as err:
            raise TransportTimeout(subject) from err
        except (*_CLOSED, nerr.ConnectionReconnectingError) as err:
            raise TransportClosed(str(err)) from err
        except nerr.Error as err:
            raise TransportError(str(err)) from err
        return bytes(msg.data)

    async def serve(self, subject: str, handler: RequestHandler) -> Subscription:
        """Answer requests on ``subject`` (in the ``fsm`` queue group).

        Each request runs in its own task, started in arrival order. A handler that raises
        or a reply larger than :attr:`max_payload` is logged and no reply is sent.

        Args:
            subject: Subject to serve (may be a pattern).
            handler: Called with ``(subject, payload)``; returns the reply.
        """

        async def respond(msg: Msg) -> None:
            try:
                reply = await handler(msg.subject, msg.data)
            except Exception:
                log.exception("request handler failed on %s", msg.subject)
                return
            if len(reply) > self.max_payload:
                log.error(
                    "reply on %s too large (%d > %d bytes): not sent",
                    msg.subject,
                    len(reply),
                    self.max_payload,
                )
                return
            with contextlib.suppress(nerr.Error):
                await msg.respond(reply)

        async def cb(msg: Msg) -> None:
            self._spawn(respond(msg))  # tasks start in arrival order

        try:
            sub = await self.nc.subscribe(subject, queue="fsm", cb=cb)
        except nerr.Error as err:
            raise TransportError(str(err)) from err
        return _NatsSub(sub)

    # -- KV ---------------------------------------------------------------------------

    async def _kv(self) -> Any:
        if self._kv_obj is not None:
            return self._kv_obj
        async with self._kv_lock:
            if self._kv_obj is None:
                js = self.nc.jetstream()
                try:
                    self._kv_obj = await js.key_value(self.bucket)
                except jerr.BucketNotFoundError:
                    self._kv_obj = await js.create_key_value(bucket=self.bucket, history=1)
                except (jerr.ServiceUnavailableError, nerr.NoRespondersError) as err:
                    raise TransportError(
                        "the NATS server has no JetStream: start it with `nats-server -js`"
                    ) from err
        return self._kv_obj

    async def _raw_get(self, key: str) -> tuple[bytes, float | None, int] | None:
        kv = await self._kv()
        try:
            entry = await kv.get(key)
        except (jerr.KeyNotFoundError, jerr.KeyDeletedError):
            return None
        if entry.value is None:
            return None
        value, exp = _unpack(entry.value)
        return value, exp, entry.revision

    async def kv_put(self, key: str, value: bytes, ttl: float | None = None) -> int:
        """Store ``value``; with ``ttl`` the key expires ``ttl`` s after this put.
        Returns the new revision.

        Args:
            key: KV key (dot-separated tokens).
            value: The value.
            ttl: Lifetime in seconds (``None``: no expiry).
        """
        self._check_size(value, "KV value")
        kv = await self._kv()
        try:
            rev: int = await kv.put(key, _pack(value, ttl))
        except nerr.Error as err:
            raise TransportError(str(err)) from err
        return rev

    async def kv_create(self, key: str, value: bytes, ttl: float | None = None) -> int:
        """Store ``value`` only if ``key`` is absent (or expired). Raises :class:`KeyExists`.

        Args:
            key: KV key (dot-separated tokens).
            value: The value.
            ttl: Lifetime in seconds (``None``: no expiry).
        """
        self._check_size(value, "KV value")
        kv = await self._kv()
        try:
            rev: int = await kv.create(key, _pack(value, ttl))
            return rev
        except jerr.KeyWrongLastSequenceError:
            pass
        except jerr.APIError as err:
            if "wrong last sequence" not in str(err).lower():
                raise TransportError(str(err)) from err
        current = await self._raw_get(key)
        if current is not None and not _expired(current[1]):
            raise KeyExists(key)
        if current is None:
            return await self.kv_create(key, value, ttl)
        return await self.kv_update(key, value, current[2], ttl, _allow_expired=True)

    async def kv_update(
        self,
        key: str,
        value: bytes,
        revision: int,
        ttl: float | None = None,
        _allow_expired: bool = False,
    ) -> int:
        """Store ``value`` only if the current revision is ``revision``.
        Raises :class:`KeyExists` otherwise.

        Args:
            key: KV key (dot-separated tokens).
            value: The value.
            revision: The revision the caller last read.
            ttl: Lifetime in seconds (``None``: no expiry).
        """
        self._check_size(value, "KV value")
        kv = await self._kv()
        if not _allow_expired:
            current = await self._raw_get(key)
            if current is None or _expired(current[1]):
                raise KeyExists(key)
        try:
            rev: int = await kv.update(key, _pack(value, ttl), last=revision)
        except (jerr.KeyWrongLastSequenceError, jerr.APIError) as err:
            raise KeyExists(key) from err
        return rev

    async def kv_get(self, key: str) -> KVEntry | None:
        """Return the live entry for ``key`` or ``None``.

        Args:
            key: KV key (dot-separated tokens).
        """
        current = await self._raw_get(key)
        if current is None or _expired(current[1]):
            return None
        return KVEntry(key, current[0], current[2])

    async def kv_delete(self, key: str, revision: int | None = None) -> None:
        """Delete ``key``; with ``revision``, only at that revision (else :class:`KeyExists`).

        A missing key is not an error.

        Args:
            key: KV key (dot-separated tokens).
            revision: Delete only if this is the current revision.
        """
        kv = await self._kv()
        if revision is not None:
            current = await self._raw_get(key)
            if current is None or _expired(current[1]):
                return
            try:
                await kv.delete(key, last=revision)
            except (jerr.KeyWrongLastSequenceError, jerr.APIError) as err:
                raise KeyExists(key) from err
            return
        if await self._raw_get(key) is None:
            return
        try:
            await kv.delete(key)
        except nerr.Error as err:
            raise TransportError(str(err)) from err

    async def kv_watch(self, pattern: str, handler: KVHandler) -> Subscription:
        """Call ``handler`` for every live key matching ``pattern`` now, then for every
        change (put, delete, expiry). Waits up to 5 s for the current entries, then
        returns anyway (with a warning).

        Args:
            pattern: Key pattern.
            handler: Called with ``(key, value)``; ``value`` is ``None`` for a deletion or expiry.
        """
        watch = _NatsWatch(self, pattern, handler)
        await watch.start()
        self._watches.add(watch)
        try:
            async with asyncio.timeout(5.0):
                await watch.synced.wait()
        except TimeoutError:
            log.warning("KV watch %s: initial values not received in time", pattern)
        return watch
