"""The entry point for users: a :class:`Tree` of machines, local or distributed.

``Tree.local(...)`` hosts every machine in this process on the in-memory transport (one
runtime per domain, as if each domain were its own process). ``Tree.connect(url)`` joins
an existing distributed tree as a client. Both give the same API::

    tree = Tree.local(Measurement, PowerSupply, Chiller, Digitizer)
    lab = await tree.get("LAB::Measurement")
    await lab.send("prepare")
"""

from __future__ import annotations

import asyncio
import getpass
import logging
import socket
from collections.abc import Callable, Iterable
from typing import Any

from .errors import UnknownMachine
from .machine import DistributedStateMachine, MachineSpec, as_spec
from .ownership import Ownership
from .proxies import DEAD, Directory, MachineHandle
from .runtime import DomainRuntime, MachineHost
from .transport.base import Transport
from .transport.memory import MemoryBus, MemoryTransport

__all__ = ["Tree", "default_user"]

log = logging.getLogger("labfsm.tree")


def default_user() -> str:
    """``user@host`` of this process."""
    try:
        user = getpass.getuser()
    except Exception:  # pragma: no cover
        user = "user"
    return f"{user}@{socket.gethostname()}"


class Tree:
    """A view of (and, for local trees, the host of) a tree of machines."""

    def __init__(
        self,
        transport: Transport,
        *,
        runtimes: dict[str, DomainRuntime] | None = None,
        user: str | None = None,
        hb_interval: float = 1.0,
        lease_ttl: float = 10.0,
        bus: MemoryBus | None = None,
        specs: dict[str, list[MachineSpec]] | None = None,
        debug: bool = False,
    ) -> None:
        """Prefer :meth:`local` or :meth:`connect`.

        Args:
            transport: The bus connection.
            runtimes: Runtimes hosted by this tree, by domain (local trees).
            user: Name to act as (default: ``user@host``).
            hb_interval: Heartbeat period in seconds.
            lease_ttl: Seconds an ownership lease lives without renewal.
            bus: The in-memory bus of a local tree.
            specs: Machines of each domain, to rebuild a runtime after :meth:`kill`.
            debug: Run the runtimes' event-loop lag watchdog.
        """
        self.transport = transport
        self.runtimes: dict[str, DomainRuntime] = runtimes or {}
        self.user = user or default_user()
        self.hb_interval = hb_interval
        self.lease_ttl = lease_ttl
        self.bus = bus
        self.specs = specs or {}
        self.debug = debug
        self.directory = Directory(transport, hb_interval)
        self.ownership = Ownership(transport, lease_ttl=lease_ttl)
        self._started = False
        self._lock = asyncio.Lock()

    # -- construction ---------------------------------------------------------------------

    @classmethod
    def local(
        cls,
        *machines: MachineSpec | type[DistributedStateMachine],
        hb_interval: float = 1.0,
        user: str | None = None,
        lease_ttl: float = 10.0,
        debug: bool = False,
        max_payload: int | None = None,
    ) -> Tree:
        """Host ``machines`` in this process on an in-memory bus, one runtime per domain.

        Args:
            *machines: Machine classes (default instance) or :func:`~labfsm.instance` specs.
            hb_interval: Heartbeat period in seconds.
            user: Name to act as (default: ``user@host``).
            lease_ttl: Seconds an ownership lease lives without renewal.
            debug: Run the runtimes' event-loop lag watchdog.
            max_payload: Largest message the bus accepts, like the NATS server's limit
                (default 1 MiB).
        """
        bus = MemoryBus() if max_payload is None else MemoryBus(max_payload=max_payload)
        by_domain: dict[str, list[MachineSpec]] = {}
        for m in machines:
            spec = as_spec(m)
            by_domain.setdefault(spec.domain_name, []).append(spec)
        tree = cls(
            bus.transport(),
            user=user,
            hb_interval=hb_interval,
            lease_ttl=lease_ttl,
            bus=bus,
            specs=by_domain,
            debug=debug,
        )
        for domain, specs in by_domain.items():
            tree.runtimes[domain] = tree._make_runtime(specs)
        return tree

    @classmethod
    def connect(
        cls,
        url: str,
        *,
        user: str | None = None,
        hb_interval: float = 1.0,
        lease_ttl: float = 10.0,
        initial_connect_timeout: float | None = None,
    ) -> Tree:
        """Join a distributed tree (``nats://host:4222``) as a client.

        By default :meth:`start` waits until the server answers. With
        ``initial_connect_timeout`` it raises :class:`~labfsm.errors.BusUnreachable` when
        the first connection is not made within that many seconds. Either way, a tree that
        did connect reconnects by itself after a server outage.

        Args:
            url: Bus URL (``nats://host:4222``, or ``memory://`` for a private bus).
            user: Name to act as (default: ``user@host``).
            hb_interval: Heartbeat period assumed for domains that do not announce one.
            lease_ttl: Seconds an ownership lease lives without renewal.
            initial_connect_timeout: Seconds to wait for the first connection (``None``: wait
                forever).
        """
        from .transport import make_transport

        transport = make_transport(url, initial_connect_timeout=initial_connect_timeout)
        return cls(transport, user=user, hb_interval=hb_interval, lease_ttl=lease_ttl)

    def _make_runtime(self, specs: Iterable[MachineSpec]) -> DomainRuntime:
        assert self.bus is not None
        return DomainRuntime(
            self.bus.transport(),
            list(specs),
            hb_interval=self.hb_interval,
            lease_ttl=self.lease_ttl,
            debug=self.debug,
        )

    # -- lifecycle ------------------------------------------------------------------------

    async def start(self) -> Tree:
        """Start hosted runtimes and connect the client side. Idempotent."""
        async with self._lock:
            if self._started:
                return self
            for rt in self.runtimes.values():
                await rt.start(connect=False)
            for rt in self.runtimes.values():
                rt.connect_relationships()
            await self.transport.connect()
            await self.directory.start()
            await self.ownership.start()
            self._started = True
            for rt in self.runtimes.values():
                for name in rt.hosts:
                    self.directory.get(name)
            for name in list(self.directory.remotes):
                await self.directory.remotes[name].wait_ready()
        return self

    async def close(self) -> None:
        """Stop everything this tree started: the hosted machines first (gracefully: their
        running commands are interrupted, their ``fsm_shutdown()`` hooks called, and the
        tree's own pending commands get their replies), then the tree's client side."""
        for rt in self.runtimes.values():
            if rt.started:
                await rt.stop()
        await self.ownership.close()
        await self.directory.close()
        await self.transport.close()
        self._started = False

    async def __aenter__(self) -> Tree:
        """``async with tree:`` starts the tree and returns it."""
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        """Close the tree at the end of the ``async with`` block.

        Args:
            *exc: The exception details, if any (not suppressed).
        """
        await self.close()

    # -- access ---------------------------------------------------------------------------

    def _token(self) -> str | None:
        return self.user

    async def get(self, name: str) -> MachineHandle:
        """A handle on machine ``"DOMAIN::Name"``: state, parameters, commands.

        Args:
            name: Full machine name, ``"DOMAIN::name"``.
        """
        await self.start()
        if self.bus is not None and not any(name in s for s in self._local_names()):
            raise UnknownMachine(name)
        remote = await self.directory.ensure(name)
        return MachineHandle(remote, self.user, self._token)

    def _local_names(self) -> list[set[str]]:
        return [{s.full_name for s in specs} for specs in self.specs.values()]

    async def names(self, wait: float | None = None) -> list[str]:
        """Every machine known on the bus (waits one heartbeat for announcements).

        Args:
            wait: Seconds to listen for heartbeats first (default: 1.2 heartbeat periods).
        """
        await self.start()
        await asyncio.sleep(self.hb_interval * 1.2 if wait is None else wait)
        return self.directory.known_machines()

    def host(self, name: str) -> MachineHost:
        """The local host of ``name`` (local trees only).

        Args:
            name: Full machine name, ``"DOMAIN::name"``.
        """
        for rt in self.runtimes.values():
            if name in rt.hosts:
                return rt.hosts[name]
        raise UnknownMachine(name)

    def machine(self, name: str) -> DistributedStateMachine:
        """The local machine object ``name`` (local trees only; for tests and debugging).

        Args:
            name: Full machine name, ``"DOMAIN::name"``.
        """
        m = self.host(name).machine
        assert m is not None
        return m

    # -- ownership ------------------------------------------------------------------------

    async def take(
        self, name: str, user: str | None = None, *, force: bool = False, wait: float = 2.0
    ) -> None:
        """Take ownership of ``name`` (and, through it, its children).

        The lease is renewed while this tree runs. Raises ``NotOwner`` if somebody else
        owns it, unless ``force`` (logged).

        Args:
            name: Full machine name, ``"DOMAIN::name"``.
            user: Owner to record (default: the tree's user).
            force: Take it even from another owner.
            wait: Most seconds to wait for the machine to publish its new owner.
        """
        await self.start()
        user = user or self.user
        await self.ownership.take(name, user, force=force)
        await self._wait_owner(name, lambda owner: owner == user, wait)

    async def release(
        self, name: str, user: str | None = None, *, force: bool = False, wait: float = 2.0
    ) -> None:
        """Release ownership of ``name``.

        Args:
            name: Full machine name, ``"DOMAIN::name"``.
            user: The owner releasing it (default: the tree's user).
            force: Release it even if another user owns it.
            wait: Most seconds to wait for the machine to publish its new owner.
        """
        await self.start()
        user = user or self.user
        await self.ownership.release(name, user, force=force)
        expected = self.ownership.effective_owner(name)
        await self._wait_owner(name, lambda owner: owner == expected, wait)

    async def _wait_owner(self, name: str, ok: Callable[[str | None], bool], wait: float) -> None:
        """Wait until the machine publishes an owner satisfying ``ok`` (or is DEAD)."""
        remote = self.directory.get(name)
        deadline = asyncio.get_running_loop().time() + wait
        while asyncio.get_running_loop().time() < deadline:
            if remote.state == DEAD or ok(remote.owner):
                return
            await asyncio.sleep(0.01)

    async def exclude(self, parent: str, child: str) -> None:
        """Exclude ``child`` from ``parent``: ignored by its rules, gets no commands.

        Args:
            parent: Full name of the parent.
            child: Full name of one of its children.
        """
        handle = await self.get(parent)
        await handle.control("exclude", child=child)

    async def include(self, parent: str, child: str) -> None:
        """Undo :meth:`exclude`.

        Args:
            parent: Full name of the parent.
            child: Full name of one of its children.
        """
        handle = await self.get(parent)
        await handle.control("include", child=child)

    async def set_manual(self, name: str, on: bool = True) -> None:
        """Put ``name`` in (or out of) manual mode: it ignores its parent's commands.

        Args:
            name: Full machine name, ``"DOMAIN::name"``.
            on: ``True`` to enter manual mode, ``False`` to leave it.
        """
        handle = await self.get(name)
        await handle.control("manual", on=on)

    # -- local fault injection (testing) ----------------------------------------------------

    def _runtime_for(self, target: str) -> DomainRuntime:
        domain = target.split("::", 1)[0]
        rt = self.runtimes.get(domain)
        if rt is None:
            raise UnknownMachine(f"no local runtime for {target!r}")
        return rt

    async def kill(self, target: str) -> None:
        """Simulate a crash of the process hosting ``target`` (a domain or a machine).

        Args:
            target: A domain (``"PSU"``) or a machine of it.
        """
        rt = self._runtime_for(target)
        log.warning("killing runtime of domain %s", rt.domains)
        await rt.stop(graceful=False)  # a crash: no fsm_shutdown()

    async def revive(self, target: str) -> None:
        """Restart the runtime of ``target`` after :meth:`kill` (fresh machines, new epoch).

        Args:
            target: A domain or a machine of it.
        """
        domain = target.split("::", 1)[0]
        rt = self._runtime_for(domain)
        if rt.started:
            return
        new = self._make_runtime(self.specs[domain])
        self.runtimes[domain] = new
        await new.start()
        log.warning("revived runtime of domain %s", domain)

    async def disconnect(self, target: str) -> None:
        """Simulate a network drop between ``target``'s runtime and the bus.

        Args:
            target: A domain or a machine of it.
        """
        rt = self._runtime_for(target)
        assert isinstance(rt.transport, MemoryTransport)
        await rt.transport.set_connected(False)

    async def reconnect(self, target: str) -> None:
        """Undo :meth:`disconnect`.

        Args:
            target: A domain or a machine of it.
        """
        rt = self._runtime_for(target)
        assert isinstance(rt.transport, MemoryTransport)
        await rt.transport.set_connected(True)

    async def settle(self, timeout: float = 5.0, quiet: float = 0.05) -> None:
        """Wait until no hosted machine has pending work and nothing changed for ``quiet``
        seconds (quiescence). Local trees only.

        Args:
            timeout: Most seconds to wait.
            quiet: Seconds without change that count as settled.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        changes = 0

        def bump(*_: Any) -> None:
            nonlocal changes
            changes += 1

        self.directory.add_listener(bump)
        try:
            while loop.time() < deadline:
                before = changes
                busy = any(
                    h.busy for rt in self.runtimes.values() if rt.started for h in rt.hosts.values()
                )
                await asyncio.sleep(quiet)
                if not busy and changes == before:
                    return
            raise TimeoutError("tree did not settle")
        finally:
            self.directory.remove_listener(bump)
