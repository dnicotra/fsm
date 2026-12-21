"""Ownership and partitioning, SMI++ style.

* A user *takes* a machine: a lease ``owner.<domain>.<name>`` is stored in the KV bucket
  with a TTL and renewed by the holder; if the holder dies the lease expires.
* Ownership propagates down ``Child`` links: the effective owner of a machine is its own
  lease, else its (non-excluding) parent's effective owner, recursively. Parent links are
  stored as ``parent.<domain>.<name>`` by the parent's runtime.
* Commands and Setting writes from anyone but the effective owner are rejected with
  :class:`~labfsm.errors.NotOwner`, unless the machine is unowned.
* A parent may *exclude* a child: the child then leaves the parent's ownership tree, is
  ignored by the parent's rules and ``Children`` aggregates, and gets no commands from it.

User identities are plain names (no authentication: the UI's local view is
localhost-only by design).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable

from .errors import NotOwner, TransportError
from .messages import CommandMsg, Lease, ParentLink, decode, encode
from .proxies import split_name
from .transport.base import KeyExists, Subscription, Transport

__all__ = ["LeaseHolder", "Ownership", "lease_key", "parent_key"]

log = logging.getLogger("labfsm.ownership")


def lease_key(machine: str) -> str:
    """KV key of a machine's ownership lease.

    Args:
        machine: Full machine name.
    """
    domain, name = split_name(machine)
    return f"owner.{domain}.{name}"


def parent_key(machine: str) -> str:
    """KV key of a machine's parent link.

    Args:
        machine: Full machine name.
    """
    domain, name = split_name(machine)
    return f"parent.{domain}.{name}"


def _machine_from_key(key: str) -> str:
    _, domain, name = key.split(".", 2)
    return f"{domain}::{name}"


class Ownership:
    """Live view of the ownership table, fed by KV watches."""

    def __init__(self, transport: Transport, lease_ttl: float = 10.0) -> None:
        """
        Args:
            transport: The bus whose KV store holds the leases and parent links.
            lease_ttl: Seconds a lease lives without renewal.
        """
        self.transport = transport
        self.lease_ttl = lease_ttl
        self.leases: dict[str, Lease] = {}
        self.links: dict[str, ParentLink] = {}
        self.on_change: Callable[[set[str] | None], None] | None = None
        self._subs: list[Subscription] = []
        self._holders: dict[str, LeaseHolder] = {}

    async def start(self) -> None:
        """Start watching leases and parent links."""
        self._subs.append(await self.transport.kv_watch("owner.>", self._on_lease))
        self._subs.append(await self.transport.kv_watch("parent.>", self._on_link))

    async def close(self) -> None:
        """Stop watching and stop renewing leases held through this object."""
        for holder in list(self._holders.values()):
            holder.stop()
        for sub in self._subs:
            with contextlib.suppress(TransportError):
                await sub.unsubscribe()
        self._subs.clear()

    async def _on_lease(self, key: str, value: bytes | None) -> None:
        machine = _machine_from_key(key)
        old = self.leases.get(machine)
        if value is None:
            self.leases.pop(machine, None)
            if old is not None:
                log.info("%s released (was owned by %s)", machine, old.user)
        else:
            lease = decode(Lease, value)
            self.leases[machine] = lease
            if old is None or old.user != lease.user:
                log.info(
                    "%s taken by %s%s", machine, lease.user, " (forced)" if lease.forced else ""
                )
        if self.on_change:
            self.on_change(None)

    async def _on_link(self, key: str, value: bytes | None) -> None:
        machine = _machine_from_key(key)
        if value is None:
            self.links.pop(machine, None)
        else:
            self.links[machine] = decode(ParentLink, value)
        if self.on_change:
            self.on_change(None)

    # -- queries --------------------------------------------------------------------------

    def direct_owner(self, machine: str) -> str | None:
        """Holder of the machine's own lease.

        Args:
            machine: Full machine name.
        """
        lease = self.leases.get(machine)
        return None if lease is None else lease.user

    def effective_owner(self, machine: str) -> str | None:
        """Own lease, else the effective owner of the (non-excluding) parent.

        Args:
            machine: Full machine name.
        """
        seen: set[str] = set()
        current: str | None = machine
        while current is not None and current not in seen:
            seen.add(current)
            lease = self.leases.get(current)
            if lease is not None:
                return lease.user
            link = self.links.get(current)
            if link is None or link.excluded:
                return None
            current = link.parent
        return None

    async def fresh_effective_owner(self, machine: str) -> str | None:
        """Like :meth:`effective_owner`, but reading the KV store instead of the cached
        table (used before taking a lease).

        Args:
            machine: Full machine name.
        """
        seen: set[str] = set()
        current: str | None = machine
        while current is not None and current not in seen:
            seen.add(current)
            entry = await self.transport.kv_get(lease_key(current))
            if entry is not None:
                return decode(Lease, entry.value).user
            link_entry = await self.transport.kv_get(parent_key(current))
            if link_entry is None:
                return None
            link = decode(ParentLink, link_entry.value)
            if link.excluded:
                return None
            current = link.parent
        return None

    def parent_of(self, machine: str) -> str | None:
        """Parent machine name, if any.

        Args:
            machine: Full machine name.
        """
        link = self.links.get(machine)
        return None if link is None else link.parent

    def check(self, machine: str, cmd: CommandMsg) -> None:
        """Raise :class:`NotOwner` unless ``cmd`` may act on ``machine``.

        Args:
            machine: Full machine name.
            cmd: The command; its ``owner_token`` must match the effective owner.
        """
        owner = self.effective_owner(machine)
        if owner is None or cmd.owner_token == owner:
            return
        raise NotOwner(
            f"{machine} is owned by {owner}; {cmd.sender or 'anonymous'} may not "
            f"{'send ' + repr(cmd.event) if cmd.kind == 'event' else cmd.kind + ' ' + cmd.event}"
        )

    # -- writes ---------------------------------------------------------------------------

    async def set_parent_link(
        self, child: str, parent: str, excluded: bool, only_if_missing: bool = False
    ) -> None:
        """Store ``child``'s parent link.

        Args:
            child: Full name of the child.
            parent: Full name of the parent.
            excluded: Whether the parent excludes the child.
            only_if_missing: Leave an existing link as it is.
        """
        data = encode(ParentLink(parent=parent, excluded=excluded))
        try:
            if only_if_missing:
                existing = await self.transport.kv_get(parent_key(child))
                if existing is not None:
                    link = decode(ParentLink, existing.value)
                    if link.parent == parent and not link.excluded:
                        return
            await self.transport.kv_put(parent_key(child), data)
        except TransportError as err:
            log.warning("could not store parent link of %s: %s", child, err)

    async def take(
        self,
        machine: str,
        user: str,
        *,
        force: bool = False,
        renew: bool = True,
        ttl: float | None = None,
    ) -> LeaseHolder | None:
        """Take ``machine`` for ``user``.

        Fails with :class:`NotOwner` if someone else owns it (directly or through a parent)
        unless ``force``. With ``renew`` the lease is renewed in the background until
        :meth:`release`; otherwise it simply expires after ``ttl``.

        Args:
            machine: Full machine name.
            user: The new owner.
            force: Take it even from another owner.
            renew: Renew the lease until :meth:`release`.
            ttl: Lease lifetime in seconds (default: ``lease_ttl``).
        """
        ttl = ttl or self.lease_ttl
        current = await self.fresh_effective_owner(machine)
        if current is not None and current != user and not force:
            raise NotOwner(f"{machine} is owned by {current}")
        key = lease_key(machine)
        data = encode(Lease(user=user, forced=force))
        if force:
            await self.transport.kv_put(key, data, ttl=ttl)
            log.warning("%s force-taken by %s (previous owner: %s)", machine, user, current)
        else:
            try:
                await self.transport.kv_create(key, data, ttl=ttl)
            except KeyExists:
                entry = await self.transport.kv_get(key)
                if entry is not None and decode(Lease, entry.value).user != user:
                    raise NotOwner(
                        f"{machine} is owned by {decode(Lease, entry.value).user}"
                    ) from None
                await self.transport.kv_put(key, data, ttl=ttl)
        self.leases[machine] = Lease(user=user, forced=force)
        if not renew:
            return None
        old = self._holders.pop(machine, None)
        if old is not None:
            old.stop()
        holder = LeaseHolder(self.transport, key, data, ttl)
        self._holders[machine] = holder
        holder.start()
        return holder

    async def release(self, machine: str, user: str, *, force: bool = False) -> None:
        """Release ``user``'s lease on ``machine`` (any lease with ``force``).

        Args:
            machine: Full machine name.
            user: The owner releasing it.
            force: Delete the lease whoever holds it.
        """
        holder = self._holders.pop(machine, None)
        if holder is not None:
            holder.stop()
        key = lease_key(machine)
        entry = await self.transport.kv_get(key)
        if entry is None:
            return
        owner = decode(Lease, entry.value).user
        if owner != user and not force:
            raise NotOwner(f"{machine} is owned by {owner}, not {user}")
        with contextlib.suppress(KeyExists):
            await self.transport.kv_delete(key, revision=entry.revision)
        self.leases.pop(machine, None)


class LeaseHolder:
    """Renews one lease every ``ttl / 3`` seconds until stopped."""

    def __init__(self, transport: Transport, key: str, data: bytes, ttl: float) -> None:
        """
        Args:
            transport: The bus whose KV store holds the lease.
            key: KV key of the lease (see :func:`lease_key`).
            data: Encoded lease value written at each renewal.
            ttl: Seconds the lease lives without renewal.
        """
        self.transport = transport
        self.key = key
        self.data = data
        self.ttl = ttl
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start renewing."""
        self._task = asyncio.get_running_loop().create_task(self._run())

    def stop(self) -> None:
        """Stop renewing (the lease then expires unless deleted)."""
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.ttl / 3)
            try:
                await self.transport.kv_put(self.key, self.data, ttl=self.ttl)
            except TransportError as err:
                log.warning("lease renewal of %s failed: %s", self.key, err)
