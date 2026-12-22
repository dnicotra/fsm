"""Proxies: how a machine (or a client) sees other machines.

* :class:`Directory` tracks remote machines over a transport: it subscribes to their
  publications and to domain heartbeats, resynchronises from snapshots, and marks machines
  ``DEAD``/``UNKNOWN``. Users never see it.
* :class:`RemoteMachine` is the directory's cached view of one machine.
* :class:`Child`, :class:`Children` and :class:`Peer` are class-level relationship
  descriptors; on an instance they return :class:`ChildProxy`, :class:`ChildrenProxy` and
  :class:`PeerProxy`.
* :class:`MachineHandle` is what ``Tree.get()`` returns.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable, Iterator, Sequence
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from .errors import (
    ArgumentRejected,
    CommandInterrupted,
    CommandRejected,
    CommandTimeout,
    MachineDead,
    NoResponders,
    NotOwner,
    RemoteError,
    RuleLoopError,
    SettingRejected,
    TransitionNotAllowed,
    TransportClosed,
    TransportError,
    TransportTimeout,
)
from .messages import (
    CommandMsg,
    CommandReply,
    Heartbeat,
    MachineMeta,
    ParamMsg,
    ParamReply,
    ParamRequest,
    ParamValue,
    SnapshotReply,
    SnapshotRequest,
    StateMsg,
    decode,
    encode,
)
from .rules import ChildrenPredicate, CountExpr, IsDead, ParamPredicates, Predicate, StateIs

if TYPE_CHECKING:
    from .transport.base import Subscription, Transport

__all__ = [
    "DEAD",
    "UNKNOWN",
    "Child",
    "ChildProxy",
    "Children",
    "ChildrenProxy",
    "Directory",
    "MachineHandle",
    "Peer",
    "PeerProxy",
    "RemoteMachine",
    "expand_names",
    "split_name",
]

log = logging.getLogger("labfsm.proxies")

UNKNOWN = "UNKNOWN"
"""Pseudo-state: no trusted information yet (waiting for a snapshot)."""
DEAD = "DEAD"
"""Pseudo-state: the machine's domain stopped sending heartbeats or is unreachable."""

DEFAULT_TIMEOUT = 5.0
SNAPSHOT_TIMEOUT = 2.0


# -- names ----------------------------------------------------------------------------------


def split_name(full: str) -> tuple[str, str]:
    """``"PSU::ps1"`` -> ``("PSU", "ps1")``.

    Args:
        full: Full machine name.
    """
    if "::" not in full:
        raise ValueError(f"machine names look like 'DOMAIN::Name', got {full!r}")
    domain, name = full.split("::", 1)
    return domain, name


_BRACE = re.compile(r"\{([^{}]*)\}")


def expand_names(pattern: str) -> list[str]:
    """Brace expansion: ``"HV::ch{00..03}"`` -> ``HV::ch00 .. HV::ch03``;
    ``"X::{a,b}"`` -> ``X::a, X::b``. Zero padding follows the start bound.

    Args:
        pattern: A machine name, possibly with one brace group.
    """
    m = _BRACE.search(pattern)
    if not m:
        return [pattern]
    body = m.group(1)
    head, tail = pattern[: m.start()], pattern[m.end() :]
    rng = re.fullmatch(r"(-?\d+)\.\.(-?\d+)", body)
    if rng:
        a, b = rng.group(1), rng.group(2)
        width = len(a) if a.startswith("0") and len(a) > 1 else 0
        lo, hi = int(a), int(b)
        step = 1 if hi >= lo else -1
        items = [str(i).zfill(width) for i in range(lo, hi + step, step)]
    else:
        items = body.split(",")
    out: list[str] = []
    for item in items:
        out.extend(expand_names(head + item + tail))
    return out


def subject_base(full: str) -> str:
    """Internal subject prefix of a machine's publications (never shown to users).

    Args:
        full: Full machine name.
    """
    domain, name = split_name(full)
    return f"fsm.{domain}.{name}"


def rpc_subject(full: str, kind: str) -> str:
    """Subject of a machine's ``cmd`` / ``snapshot`` service.

    Kept outside ``fsm.<domain>.<name>.>`` so that a proxy's subscription to the
    publications never counts as a responder (see decisions.md, D14).

    Args:
        full: Full machine name.
        kind: ``"cmd"`` or ``"snapshot"``.
    """
    domain, name = split_name(full)
    return f"fsm.{domain}._rpc.{name}.{kind}"


def state_matches(state: str, wanted: str) -> bool:
    """Whether published ``state`` (comma-joined configuration) contains ``wanted``.

    Args:
        state: The published state, e.g. ``"on,ramping"`` for a compound state.
        wanted: One state id.
    """
    return wanted in state.split(",")


# -- error mapping -------------------------------------------------------------------------


def raise_for_reply(reply: CommandReply, cmd: CommandMsg) -> None:
    """Re-raise a failed reply as the same exception type the owner side raised.

    Args:
        reply: The owner side's reply.
        cmd: The command it answers (for the error messages).
    """
    if reply.ok:
        return
    etype, emsg = reply.error_type or "RemoteError", reply.error_msg or ""
    if etype == "TransitionNotAllowed":
        event = reply.failed_event or cmd.event
        exc = TransitionNotAllowed(
            SimpleNamespace(name=event, id=event),  # type: ignore[arg-type]
            [SimpleNamespace(name=reply.new_state or "?")],  # type: ignore[arg-type]
        )
        exc.args = (emsg,)
        raise exc
    mapping: dict[str, type[Exception]] = {
        "ArgumentRejected": ArgumentRejected,
        "NotOwner": NotOwner,
        "SettingRejected": SettingRejected,
        "RuleLoopError": RuleLoopError,
        "CommandRejected": CommandRejected,
        "CommandInterrupted": CommandInterrupted,
        "MachineDead": MachineDead,
    }
    cls = mapping.get(etype)
    if cls is not None:
        raise cls(emsg)
    raise RemoteError(etype, emsg)


# -- remote machine ---------------------------------------------------------------------------

ChangeListener = Callable[["RemoteMachine", str], None]
"""Called with ``(remote, kind)``; kind is ``state``, ``param``, ``dead``, ``unknown`` or
``resync``. Must not block."""


class RemoteMachine:
    """The directory's live view of one machine."""

    def __init__(self, directory: Directory, name: str) -> None:
        """
        Args:
            directory: The directory that tracks this machine.
            name: Full machine name (``"DOMAIN::name"``).
        """
        self.directory = directory
        self.name = name
        self.domain, self.short = split_name(name)
        self.state: str = UNKNOWN
        self.seq = 0
        self.epoch = ""
        self.owner: str | None = None
        self.excluded: list[str] = []
        self.manual = False
        self.allowed_events: list[str] = []
        self.params: dict[str, ParamValue] = {}
        self.param_seq: dict[str, int] = {}
        """Sequence number of the last update applied to each parameter."""
        self.meta: MachineMeta | None = None
        self.synced = False
        self.alive = False
        self.synced_at = 0.0
        self.last_transition: StateMsg | None = None
        self._listeners: list[ChangeListener] = []
        self._sub: Subscription | None = None
        self._buffer: list[StateMsg | ParamMsg] = []
        self._held: list[ParamMsg] = []
        """Updates of a read whose last one has not arrived yet (``ParamMsg.more``)."""
        self._resyncing = False
        self._resync_again = False
        self._ready = asyncio.Event()
        self._resync_task: asyncio.Task[None] | None = None

    # -- listeners ------------------------------------------------------------------------

    def add_listener(self, fn: ChangeListener) -> None:
        """Register ``fn(remote, kind)`` called on every change.

        Args:
            fn: See :data:`ChangeListener`.
        """
        self._listeners.append(fn)

    def remove_listener(self, fn: ChangeListener) -> None:
        """Unregister a listener.

        Args:
            fn: A listener given to :meth:`add_listener`; unknown ones are ignored.
        """
        with contextlib.suppress(ValueError):
            self._listeners.remove(fn)

    def _notify(self, kind: str) -> None:
        for fn in list(self._listeners):
            try:
                fn(self, kind)
            except Exception:
                log.exception("listener failed for %s", self.name)
        self.directory._notify(self, kind)

    # -- lifecycle ------------------------------------------------------------------------

    async def _start(self) -> None:
        self._sub = await self.directory.transport.subscribe(
            subject_base(self.name) + ".>", self._on_message
        )
        self.schedule_resync()

    async def _stop(self) -> None:
        if self._sub is not None:
            with contextlib.suppress(TransportError):
                await self._sub.unsubscribe()
        if self._resync_task is not None:
            self._resync_task.cancel()

    async def wait_ready(self, timeout: float = SNAPSHOT_TIMEOUT * 2) -> None:
        """Wait until the first snapshot (or a DEAD verdict) is in.

        Args:
            timeout: Most seconds to wait; returns anyway after it.
        """
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timeout):  # not wait_for: see MachineHost._worker
                await self._ready.wait()

    # -- resync -------------------------------------------------------------------------

    def schedule_resync(self) -> None:
        """Request a snapshot (coalesced). State is UNKNOWN until it arrives."""
        if self._resyncing:
            self._resync_again = True
            return
        self._resyncing = True
        self._buffer.clear()
        if self.state != UNKNOWN:
            self.state = UNKNOWN
            self._notify("unknown")
        self._resync_task = asyncio.get_running_loop().create_task(self._resync())

    async def _resync(self) -> None:
        try:
            while True:
                self._resync_again = False
                try:
                    data = await self.directory.transport.request(
                        rpc_subject(self.name, "snapshot"),
                        encode(SnapshotRequest(machine=self.name, with_meta=self.meta is None)),
                        timeout=SNAPSHOT_TIMEOUT,
                    )
                    snap = decode(SnapshotReply, data)
                except (TransportError, ValueError) as err:
                    log.debug("snapshot of %s failed: %s", self.name, err)
                    self._resyncing = False
                    self.mark_dead(f"snapshot failed: {type(err).__name__}")
                    return
                self._apply_snapshot(snap)
                if not self._resync_again:
                    break
        finally:
            self._resyncing = False
            self._ready.set()

    def _apply_snapshot(self, snap: SnapshotReply) -> None:
        self.state = snap.state
        self.seq = snap.seq
        self.epoch = snap.epoch
        self.owner = snap.owner
        self.excluded = list(snap.excluded)
        self.manual = snap.manual
        self.allowed_events = list(snap.allowed_events)
        self.params = dict(snap.params)
        self.param_seq = {}
        self._held.clear()  # the snapshot is newer
        omitted = [n for n, p in snap.params.items() if p.omitted]
        if snap.meta is not None:
            self.meta = snap.meta
        was_alive = self.alive
        self.alive = True
        self.synced = True
        self.synced_at = time.monotonic()
        buffered, self._buffer = self._buffer, []
        self._resyncing = False
        if not was_alive:
            log.info("%s is alive (state %s)", self.name, self.state)
        self._notify("resync")
        for msg in buffered:
            self._handle(msg)
        if omitted:
            self.directory._spawn(self._fetch_params(omitted, snap.seq, snap.epoch))

    async def _fetch_params(self, names: list[str], since: int, epoch: str) -> None:
        """Fetch, one request each, the parameters a snapshot had to leave out."""
        for name in names:
            try:
                data = await self.directory.transport.request(
                    rpc_subject(self.name, "param"),
                    encode(ParamRequest(machine=self.name, param=name)),
                    timeout=SNAPSHOT_TIMEOUT,
                )
                reply = decode(ParamReply, data)
            except (TransportError, ValueError) as err:
                log.warning("%s: could not fetch %s: %s", self.name, name, err)
                continue
            if reply.epoch != self.epoch or epoch != self.epoch or not self.synced:
                return  # a newer incarnation or resync superseded this fetch
            if self.param_seq.get(name, since) > since:
                continue  # an update newer than the snapshot already arrived
            self.params[name] = reply.value
            self.param_seq[name] = reply.seq
            self._notify("param")

    def mark_dead(self, reason: str) -> None:
        """Switch to the DEAD pseudo-state; parameters become stale.

        Args:
            reason: Why, for the logs.
        """
        if self.state == DEAD and not self.alive:
            self._ready.set()
            return
        was = self.state
        self.alive = False
        self.synced = False
        self.state = DEAD
        for pv in self.params.values():
            pv.quality = "stale"
        self._ready.set()
        log.warning("%s is DEAD (%s; was %s)", self.name, reason, was)
        self._notify("dead")

    # -- incoming publications ----------------------------------------------------------

    async def _on_message(self, subject: str, data: bytes) -> None:
        tail = subject.rsplit(".", 2)
        msg: StateMsg | ParamMsg
        try:
            if subject.endswith(".state"):
                msg = decode(StateMsg, data)
            elif len(tail) == 3 and tail[1] == "param":
                msg = decode(ParamMsg, data)
            else:
                return  # command/snapshot requests share the prefix
        except ValueError:
            log.warning("undecodable message on %s", subject)
            return
        if self._resyncing:
            self._buffer.append(msg)
            return
        self._handle(msg)

    def _handle(self, msg: StateMsg | ParamMsg) -> None:
        if not self.synced:
            return
        if msg.epoch != self.epoch:
            self.schedule_resync()
            return
        if msg.seq <= self.seq:
            return  # duplicate or out of order
        if msg.seq != self.seq + 1:
            log.info("%s: seq gap (%d -> %d), resync", self.name, self.seq, msg.seq)
            self.schedule_resync()
            return
        self.seq = msg.seq
        if isinstance(msg, StateMsg):
            self.state = msg.state
            self.owner = msg.owner
            self.excluded = list(msg.excluded)
            self.manual = msg.manual
            self.allowed_events = list(msg.allowed_events)
            self.last_transition = msg
            self._notify("state")
        else:
            self._held.append(msg)
            if msg.more:
                return  # applied together with the rest of the same read
            for m in self._held:
                self.params[m.param] = ParamValue(
                    packed=m.packed, quality=m.quality, ts=m.ts, error=m.error
                )
                self.param_seq[m.param] = m.seq
            self._held.clear()
            self._notify("param")

    # -- commands -----------------------------------------------------------------------

    async def command(self, cmd: CommandMsg, timeout: float = DEFAULT_TIMEOUT) -> CommandReply:
        """Send ``cmd`` to the owner side and return its (successful) reply.

        Args:
            cmd: The command message.
            timeout: Seconds to wait for the owner side's reply.

        Raises:
            MachineDead, CommandTimeout, TransitionNotAllowed, NotOwner, SettingRejected,
            RemoteError.
        """
        if self.state == DEAD:
            raise MachineDead(f"{self.name} is DEAD")
        try:
            data = await self.directory.transport.request(
                rpc_subject(self.name, "cmd"), encode(cmd), timeout=timeout
            )
        except (NoResponders, TransportClosed) as err:
            self.mark_dead(f"command failed: {type(err).__name__}")
            raise MachineDead(f"{self.name} is unreachable") from err
        except TransportTimeout as err:
            raise CommandTimeout(
                f"{self.name} did not answer {cmd.event!r} within {timeout} s"
            ) from err
        reply = decode(CommandReply, data)
        raise_for_reply(reply, cmd)
        return reply


# -- directory --------------------------------------------------------------------------------


class _DomainWatch:
    def __init__(self, domain: str) -> None:
        self.domain = domain
        self.last = 0.0
        self.interval = 1.0
        self.machines: set[str] = set()
        self.epoch = ""
        self.host = ""


class Directory:
    """Tracks remote machines over a transport (one per runtime or client)."""

    def __init__(self, transport: Transport, hb_interval: float = 1.0) -> None:
        """
        Args:
            transport: The bus to listen on.
            hb_interval: Heartbeat period assumed for a domain until its own heartbeat
                announces one; a domain silent for 3 periods is DEAD.
        """
        self.transport = transport
        self.hb_interval = hb_interval
        self.remotes: dict[str, RemoteMachine] = {}
        self.domains: dict[str, _DomainWatch] = {}
        self._hb_sub: Subscription | None = None
        self._watchdog: asyncio.Task[None] | None = None
        self._listeners: list[ChangeListener] = []
        self._started = False
        self._pending: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        """Start listening to heartbeats and run the liveness watchdog."""
        if self._started:
            return
        self._started = True
        self._hb_sub = await self.transport.subscribe("fsm.*._hb", self._on_heartbeat)
        self._watchdog = asyncio.get_running_loop().create_task(self._watch())
        self.transport.add_connection_listener(self._on_connection)

    async def close(self) -> None:
        """Stop tracking everything."""
        if self._watchdog is not None:
            self._watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watchdog
        for t in list(self._pending):
            t.cancel()
        for r in list(self.remotes.values()):
            await r._stop()
        if self._hb_sub is not None:
            with contextlib.suppress(TransportError):
                await self._hb_sub.unsubscribe()
        self._started = False

    def add_listener(self, fn: ChangeListener) -> None:
        """Called for every change of every tracked machine.

        Args:
            fn: See :data:`ChangeListener`.
        """
        self._listeners.append(fn)

    def remove_listener(self, fn: ChangeListener) -> None:
        """Unregister a directory-wide listener.

        Args:
            fn: A listener given to :meth:`add_listener`; unknown ones are ignored.
        """
        with contextlib.suppress(ValueError):
            self._listeners.remove(fn)

    def _notify(self, remote: RemoteMachine, kind: str) -> None:
        for fn in list(self._listeners):
            try:
                fn(remote, kind)
            except Exception:
                log.exception("directory listener failed")

    def get(self, name: str) -> RemoteMachine:
        """Return the tracked view of ``name``, starting to track it if needed.

        Args:
            name: Full machine name.
        """
        remote = self.remotes.get(name)
        if remote is None:
            remote = RemoteMachine(self, name)
            self.remotes[name] = remote
            self._spawn(remote._start())
        return remote

    async def ensure(self, name: str) -> RemoteMachine:
        """Like :meth:`get`, then wait for the first snapshot (or DEAD).

        Args:
            name: Full machine name.
        """
        remote = self.get(name)
        await remote.wait_ready()
        return remote

    def known_machines(self) -> list[str]:
        """Every machine announced by a live heartbeat, plus every tracked machine."""
        names = set(self.remotes)
        for w in self.domains.values():
            names |= w.machines
        return sorted(names)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _on_connection(self, connected: bool) -> None:
        if connected:
            log.info("transport reconnected: resynchronising %d machines", len(self.remotes))
            for r in self.remotes.values():
                r.schedule_resync()
        else:
            log.warning("transport disconnected")

    async def _on_heartbeat(self, subject: str, data: bytes) -> None:
        try:
            hb = decode(Heartbeat, data)
        except ValueError:
            return
        w = self.domains.get(hb.domain)
        if w is None:
            w = self.domains[hb.domain] = _DomainWatch(hb.domain)
        epoch_changed = bool(w.epoch) and w.epoch != hb.epoch
        w.last = time.monotonic()
        w.interval = hb.interval
        w.machines = set(hb.machines)
        w.epoch = hb.epoch
        w.host = hb.host
        for r in list(self.remotes.values()):
            if r.domain != hb.domain:
                continue
            if r.name not in w.machines:
                if r.alive:
                    r.mark_dead("no longer hosted")
                continue
            if not r.alive and not r._resyncing:
                log.info("%s: heartbeat back, resynchronising", r.name)
                r.schedule_resync()
            elif epoch_changed or (r.synced and r.epoch and r.epoch != hb.epoch):
                r.schedule_resync()

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(min(0.05, self.hb_interval / 4))
            now = time.monotonic()
            for r in list(self.remotes.values()):
                if not r.alive:
                    continue
                w = self.domains.get(r.domain)
                interval = w.interval if w else self.hb_interval
                last = max(w.last if w else 0.0, r.synced_at)
                if now - last > 3 * interval:
                    r.mark_dead(f"no heartbeat for {now - last:.1f} s")


# -- relationship descriptors -----------------------------------------------------------------


class _RelParamRef(ParamPredicates):
    def __init__(self, rel: Relationship, name: str) -> None:
        self.rel = rel
        self.name = name
        self.label = f"{rel.attr}.params.{name}"

    def _read(self, machine: Any) -> tuple[Any, str, tuple[float, float] | None]:
        proxy = self.rel.__get__(machine, type(machine))
        if getattr(proxy, "excluded", False):
            return None, "stale", None
        p = proxy.params[self.name]
        return p.value, p.quality, p.limits

    def _unreliable(self, machine: Any) -> bool | None:
        proxy = self.rel.__get__(machine, type(machine))
        if getattr(proxy, "excluded", False):
            return False  # left out of the parent's rules, like is_dead()
        if proxy.state == UNKNOWN:
            return None  # resynchronising: neither trust nor distrust yet
        if proxy.is_dead():
            return True
        p = proxy.params[self.name]
        pv = p._pv
        if pv is None:
            return True  # no such parameter on that machine: nothing to trust
        if pv.omitted:
            return None  # too large for the snapshot, being fetched
        return pv.quality not in ("ok", "inactive")


class _ClassParams:
    """``rel.params``: parameter references of a related machine, for predicates."""

    def __init__(self, rel: Relationship) -> None:
        """
        Args:
            rel: The relationship.
        """
        self._rel = rel

    def __getattr__(self, name: str) -> _RelParamRef:
        """``rel.params.<name>``: a reference that builds predicates (``.above(x)``...).

        Args:
            name: Parameter name (not checked).
        """
        if name.startswith("_"):
            raise AttributeError(name)
        return _RelParamRef(self._rel, name)

    def __getitem__(self, name: str) -> _RelParamRef:
        """``rel.params["name"]``: like attribute access.

        Args:
            name: Parameter name (not checked).
        """
        return _RelParamRef(self._rel, name)


class Relationship:
    """Base of :class:`Child`, :class:`Children` and :class:`Peer` descriptors."""

    kind = "relationship"
    can_command = False

    def __init__(self, target: str) -> None:
        """
        Args:
            target: Full machine name (``"DOMAIN::name"``); brace ranges such as
                ``"HV::ch{00..15}"`` expand to several machines.
        """
        self.target = target
        self.names = expand_names(target)
        for n in self.names:
            split_name(n)
        self.attr = ""

    def __set_name__(self, owner: type, name: str) -> None:
        """Take the attribute name as the relationship name.

        Args:
            owner: The machine class.
            name: The attribute name.
        """
        self.attr = name

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        """The proxy of the related machine(s) on a machine; the relationship itself on the
        class (to build predicates).

        Args:
            instance: The machine, or ``None`` on class access.
            owner: The machine class.
        """
        if instance is None:
            return self
        from .machine import binding

        return binding(instance).proxy(self)

    # class-level predicates
    def is_(self, *states: str) -> Predicate:
        """Predicate: the related machine is in one of ``states``.

        Args:
            *states: State ids.
        """
        return StateIs(self, states)

    def is_dead(self) -> Predicate:
        """Predicate: the related machine is DEAD."""
        return IsDead(self)

    @property
    def params(self) -> _ClassParams:
        """``rel.params.<name>.above(x)`` etc. build parameter predicates."""
        return _ClassParams(self)

    def __repr__(self) -> str:
        """``Child('PSU::ps1')``."""
        return f"{type(self).__name__}({self.target!r})"


class Child(Relationship):
    """Parent→child relationship: the parent may command the child; ownership propagates
    down to it."""

    kind = "child"
    can_command = True

    def __init__(self, target: str) -> None:
        """
        Args:
            target: Full name of the child machine (``"DOMAIN::name"``).

        Raises:
            ValueError: ``target`` names more than one machine.
        """
        super().__init__(target)
        if len(self.names) != 1:
            raise ValueError(f"Child() takes one machine; use Children() for {target!r}")


class Peer(Relationship):
    """Read-only view of another machine (state and parameters), for interlocks."""

    kind = "peer"

    def __init__(self, target: str) -> None:
        """
        Args:
            target: Full name of the peer machine (``"DOMAIN::name"``).

        Raises:
            ValueError: ``target`` names more than one machine.
        """
        super().__init__(target)
        if len(self.names) != 1:
            raise ValueError(f"Peer() takes one machine, got {target!r}")


class Children(Relationship):
    """A group of child machines, e.g. ``Children("HV::ch{00..15}")``.

    Args:
        target: Full machine names, with brace ranges (``"HV::ch{00..15}"``) or lists
            (``"PSU::{a,b}"``).
    """

    kind = "children"
    can_command = True

    def any(self, *states: str) -> Predicate:
        """Predicate: at least one non-excluded child is in one of ``states``.

        Args:
            *states: State ids.
        """
        return ChildrenPredicate(self, "any", states)

    def all(self, *states: str) -> Predicate:
        """Predicate: every non-excluded child is in one of ``states``.

        Args:
            *states: State ids.
        """
        return ChildrenPredicate(self, "all", states)

    def none(self, *states: str) -> Predicate:
        """Predicate: no non-excluded child is in one of ``states``.

        Args:
            *states: State ids.
        """
        return ChildrenPredicate(self, "none", states)

    def count(self, *states: str) -> CountExpr:
        """Compare to an int to build a predicate: ``chans.count("on") >= 3``.

        Args:
            *states: State ids a child is counted in.
        """
        return CountExpr(self, states)

    def any_dead(self) -> Predicate:
        """Predicate: at least one non-excluded child is DEAD."""
        return ChildrenPredicate(self, "any", (DEAD,))


# -- instance-level proxies -------------------------------------------------------------------


class ParamView:
    """One parameter of a related machine as seen through a proxy."""

    def __init__(self, proxy: _BaseProxy, name: str) -> None:
        """
        Args:
            proxy: The proxy of the machine that has the parameter.
            name: Parameter name.
        """
        self._proxy = proxy
        self.name = name

    @property
    def _pv(self) -> ParamValue | None:
        r = self._proxy._remote
        return None if r is None else r.params.get(self.name)

    @property
    def value(self) -> Any:
        """Last known value (``None`` if never seen)."""
        pv = self._pv
        return None if pv is None else pv.value

    @property
    def quality(self) -> str:
        """``ok``, ``error`` (reader raised), ``inactive`` (not polled in the machine's
        state) or ``stale`` (machine DEAD/UNKNOWN)."""
        r = self._proxy._remote
        if r is None or not r.alive or not r.synced:
            return "stale"
        pv = self._pv
        return "stale" if pv is None or pv.omitted else pv.quality

    @property
    def error(self) -> str | None:
        """Error message when quality is ``error``."""
        pv = self._pv
        return None if pv is None else pv.error

    @property
    def ts(self) -> float:
        """Timestamp of the last value."""
        pv = self._pv
        return 0.0 if pv is None else pv.ts

    @property
    def limits(self) -> tuple[float, float] | None:
        """Declared limits, from the remote metadata."""
        r = self._proxy._remote
        if r is None or r.meta is None:
            return None
        for p in r.meta.params:
            if p.name == self.name:
                return p.limits
        return None

    async def set(self, value: Any, timeout: float = DEFAULT_TIMEOUT) -> Any:
        """Write a Setting (Child proxies and handles only). Returns the accepted value.

        Args:
            value: The new value; validated on the owner side.
            timeout: Seconds to wait for the owner side's reply.
        """
        if not self._proxy._can_command:
            raise CommandRejected(f"{self._proxy.name}: peers are read-only")
        return await self._proxy._set_param(self.name, value, timeout)

    def __repr__(self) -> str:
        """``<param PSU::ps1.voltage=12.0 (ok)>``."""
        return f"<param {self._proxy.name}.{self.name}={self.value!r} ({self.quality})>"


class ParamsView:
    """``proxy.params.<name>`` / ``proxy.params["name"]``."""

    def __init__(self, proxy: _BaseProxy) -> None:
        """
        Args:
            proxy: The proxy of the machine whose parameters are viewed.
        """
        self._proxy = proxy

    def __getattr__(self, name: str) -> ParamView:
        """The view of parameter ``name`` (names are not checked).

        Args:
            name: Parameter name.
        """
        if name.startswith("_"):
            raise AttributeError(name)
        return ParamView(self._proxy, name)

    def __getitem__(self, name: str) -> ParamView:
        """The view of parameter ``name`` (names are not checked).

        Args:
            name: Parameter name.
        """
        return ParamView(self._proxy, name)

    def __iter__(self) -> Iterator[ParamView]:
        """Iterate over the remote machine's parameters, as its metadata lists them."""
        r = self._proxy._remote
        names: list[str] = []
        if r is not None:
            names = [p.name for p in r.meta.params] if r.meta else sorted(r.params)
        return iter([ParamView(self._proxy, n) for n in names])

    def names(self) -> list[str]:
        """Names of the remote machine's parameters."""
        return [p.name for p in self]


class _BaseProxy:
    """Common read side of every proxy."""

    _can_command = False

    def __init__(self, remote: RemoteMachine | None, name: str) -> None:
        """
        Args:
            remote: The tracked view of the machine (``None`` when not connected).
            name: Full machine name.
        """
        self._remote = remote
        self.name = name

    @property
    def state(self) -> str:
        """Current state name, or ``DEAD`` / ``UNKNOWN``."""
        return UNKNOWN if self._remote is None else self._remote.state

    def is_(self, *states: str) -> bool:
        """Whether the machine is in one of ``states`` (never true for DEAD/UNKNOWN
        unless asked for explicitly).

        Args:
            *states: State ids.
        """
        st = self.state
        return any(state_matches(st, s) for s in states)

    def is_dead(self) -> bool:
        """Whether the machine is DEAD."""
        return self.state == DEAD

    @property
    def params(self) -> ParamsView:
        """Parameters: ``proxy.params.voltage.value``."""
        return ParamsView(self)

    @property
    def owner(self) -> str | None:
        """Current effective owner, as published by the machine."""
        return None if self._remote is None else self._remote.owner

    @property
    def allowed_events(self) -> list[str]:
        """Events allowed in the current state (from the last publication)."""
        return [] if self._remote is None else list(self._remote.allowed_events)

    @property
    def meta(self) -> MachineMeta | None:
        """Static description of the machine (states, events, parameters...)."""
        return None if self._remote is None else self._remote.meta

    @property
    def excluded(self) -> bool:
        """Whether this machine is excluded by the parent that holds this proxy."""
        return False

    async def _set_param(self, name: str, value: Any, timeout: float) -> Any:
        raise NotImplementedError

    def __repr__(self) -> str:
        """``<ChildProxy PSU::ps1 state=on>``."""
        return f"<{type(self).__name__} {self.name} state={self.state}>"


class PeerProxy(_BaseProxy):
    """Read-only proxy returned by a :class:`Peer` attribute."""


class _CommandingProxy(_BaseProxy):
    _can_command = True

    def _command_msg(self, kind: str, event: str, kwargs: dict[str, Any]) -> CommandMsg:
        raise NotImplementedError

    async def send(self, event: str, timeout: float = DEFAULT_TIMEOUT, **kwargs: Any) -> str | None:
        """Send ``event`` to the machine and wait for the owner side's verdict.

        Returns the machine's new state. Raises ``TransitionNotAllowed`` if rejected,
        ``ArgumentRejected`` if an argument is missing, unknown or invalid, ``MachineDead``,
        ``CommandTimeout`` or ``NotOwner``.

        Args:
            event: Event name.
            timeout: Seconds to wait for the owner side's reply.
            **kwargs: Event arguments, passed to the callbacks.
        """
        if self._remote is None:
            raise MachineDead(f"{self.name}: not connected to a runtime")
        reply = await self._remote.command(self._command_msg("event", event, kwargs), timeout)
        return reply.new_state

    async def _set_param(self, name: str, value: Any, timeout: float) -> Any:
        if self._remote is None:
            raise MachineDead(f"{self.name}: not connected to a runtime")
        reply = await self._remote.command(
            self._command_msg("set", "set", {"param": name, "value": value}), timeout
        )
        return reply.result

    async def control(self, action: str, timeout: float = DEFAULT_TIMEOUT, **kwargs: Any) -> Any:
        """Run an administrative action on the owner side (used by ownership helpers).

        Args:
            action: Action name (``"abort"``, ``"exclude"``, ``"include"``, ``"manual"``...).
            timeout: Seconds to wait for the owner side's reply.
            **kwargs: Arguments of the action.
        """
        if self._remote is None:
            raise MachineDead(f"{self.name}: not connected to a runtime")
        reply = await self._remote.command(self._command_msg("control", action, kwargs), timeout)
        return reply.result

    async def abort(self, timeout: float = DEFAULT_TIMEOUT) -> bool:
        """Interrupt the command the machine is running and drop the commands waiting
        behind it (their senders get :class:`~labfsm.errors.CommandInterrupted`). Does not
        wait in line. Returns whether a running command was interrupted. Automatic
        transitions, setting writes and control actions are never interrupted.

        Args:
            timeout: Seconds to wait for the owner side's reply.
        """
        return bool(await self.control("abort", timeout=timeout))


class ChildProxy(_CommandingProxy):
    """Proxy returned by a :class:`Child` attribute on a hosted machine."""

    def __init__(
        self,
        remote: RemoteMachine | None,
        name: str,
        parent: str,
        token: Callable[[], str | None],
        excluded: Callable[[str], bool],
    ) -> None:
        """
        Args:
            remote: The tracked view of the child (``None`` when not connected).
            name: Full name of the child.
            parent: Full name of the parent, sent as the commands' sender.
            token: Returns the owner token to attach to commands.
            excluded: Returns whether the parent excludes a child, by name.
        """
        super().__init__(remote, name)
        self._parent = parent
        self._token = token
        self._is_excluded = excluded

    @property
    def excluded(self) -> bool:
        """Whether the parent excluded this child (it is then ignored by rules and does
        not receive the parent's commands)."""
        return self._is_excluded(self.name)

    def _command_msg(self, kind: str, event: str, kwargs: dict[str, Any]) -> CommandMsg:
        return CommandMsg(
            machine=self.name,
            event=event,
            kwargs=kwargs,
            sender=self._parent,
            owner_token=self._token(),
            kind=kind,  # type: ignore[arg-type]
            from_parent=True,
        )

    async def send(self, event: str, timeout: float = DEFAULT_TIMEOUT, **kwargs: Any) -> str | None:
        """Send ``event`` (skipped, returning ``None``, if this child is excluded).

        Args:
            event: Event name.
            timeout: Seconds to wait for the owner side's reply.
            **kwargs: Event arguments, passed to the callbacks.
        """
        if self.excluded:
            log.info("%s: not sending %r to excluded child %s", self._parent, event, self.name)
            return None
        return await super().send(event, timeout=timeout, **kwargs)

    async def abort(self, timeout: float = DEFAULT_TIMEOUT) -> bool:
        """``abort`` (skipped, returning ``False``, if this child is excluded).

        Args:
            timeout: Seconds to wait for the owner side's reply.
        """
        if self.excluded:
            return False
        return await super().abort(timeout=timeout)


class ChildrenProxy:
    """Proxy returned by a :class:`Children` attribute."""

    def __init__(self, members: Sequence[ChildProxy]) -> None:
        """
        Args:
            members: The proxies of the children, in declaration order.
        """
        self._members = list(members)
        self._by_name = {m.name: m for m in self._members}

    def __iter__(self) -> Iterator[ChildProxy]:
        """Iterate over every child, excluded ones included."""
        return iter(self._members)

    def __len__(self) -> int:
        """Number of children, excluded ones included."""
        return len(self._members)

    def __getitem__(self, key: str | int) -> ChildProxy:
        """A child by position, full name (``"HV::ch03"``) or short name (``"ch03"``).

        Args:
            key: Position, full name or short name.

        Raises:
            KeyError: no child has that name.
        """
        if isinstance(key, int):
            return self._members[key]
        if key in self._by_name:
            return self._by_name[key]
        for m in self._members:
            if m.name.split("::", 1)[1] == key:
                return m
        raise KeyError(key)

    @property
    def active(self) -> list[ChildProxy]:
        """Members that are not excluded."""
        return [m for m in self._members if not m.excluded]

    @property
    def excluded(self) -> list[str]:
        """Names of excluded members."""
        return [m.name for m in self._members if m.excluded]

    def any(self, *states: str) -> bool:
        """Whether a non-excluded member is in one of ``states``.

        Args:
            *states: State ids.
        """
        return any(m.is_(*states) for m in self.active)

    def all(self, *states: str) -> bool:
        """Whether every non-excluded member is in one of ``states``.

        Args:
            *states: State ids.
        """
        return all(m.is_(*states) for m in self.active)

    def none(self, *states: str) -> bool:
        """Whether no non-excluded member is in one of ``states``.

        Args:
            *states: State ids.
        """
        return not self.any(*states)

    def count(self, *states: str) -> int:
        """How many non-excluded members are in one of ``states``.

        Args:
            *states: State ids a member is counted in.
        """
        return sum(1 for m in self.active if m.is_(*states))

    @property
    def states(self) -> dict[str, str]:
        """Name -> state of every member."""
        return {m.name: m.state for m in self._members}

    async def send(
        self, event: str, timeout: float = DEFAULT_TIMEOUT, **kwargs: Any
    ) -> dict[str, str | None]:
        """Send ``event`` to every non-excluded member concurrently.

        Returns ``{name: new_state}``. Raises an ``ExceptionGroup`` with every failure.

        Args:
            event: Event name.
            timeout: Seconds to wait for the owner side's reply. (per member)
            **kwargs: Event arguments, passed to the callbacks.
        """
        members = self.active
        results = await asyncio.gather(
            *(m.send(event, timeout=timeout, **kwargs) for m in members), return_exceptions=True
        )
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors:
            raise ExceptionGroup(
                f"{len(errors)} of {len(members)} children failed {event!r}",
                [e if isinstance(e, Exception) else RuntimeError(repr(e)) for e in errors],
            )
        return {m.name: r for m, r in zip(members, results, strict=True)}  # type: ignore[misc]

    def __repr__(self) -> str:
        """``<ChildrenProxy {name: state, ...}>``."""
        return f"<ChildrenProxy {self.states}>"


class MachineHandle(_CommandingProxy):
    """What ``Tree.get(name)`` returns: full read access plus commands as a user."""

    def __init__(self, remote: RemoteMachine, user: str, token: Callable[[], str | None]) -> None:
        """
        Args:
            remote: The tracked view of the machine.
            user: User name sent as the commands' sender.
            token: Returns the user's owner token to attach to commands.
        """
        super().__init__(remote, remote.name)
        self._user = user
        self._token_fn = token

    @property
    def remote(self) -> RemoteMachine:
        """The underlying tracked view."""
        assert self._remote is not None
        return self._remote

    @property
    def excluded_children(self) -> list[str]:
        """Children this machine currently excludes."""
        return list(self.remote.excluded)

    @property
    def manual(self) -> bool:
        """Whether the machine is in manual mode."""
        return self.remote.manual

    def _command_msg(self, kind: str, event: str, kwargs: dict[str, Any]) -> CommandMsg:
        return CommandMsg(
            machine=self.name,
            event=event,
            kwargs=kwargs,
            sender=self._user,
            owner_token=self._token_fn(),
            kind=kind,  # type: ignore[arg-type]
        )

    async def wait_for(self, *states: str, timeout: float = 5.0) -> str:
        """Wait until the machine is in one of ``states``; returns the state.

        Raises ``TimeoutError`` otherwise.

        Args:
            *states: State ids.
            timeout: Most seconds to wait.
        """
        if self.is_(*states):
            return self.state
        fired = asyncio.Event()

        def listener(remote: RemoteMachine, kind: str) -> None:
            if any(state_matches(remote.state, s) for s in states):
                fired.set()

        self.remote.add_listener(listener)
        try:
            async with asyncio.timeout(timeout):
                await fired.wait()
        except TimeoutError:
            raise TimeoutError(
                f"{self.name} did not reach {states} within {timeout} s (is {self.state})"
            ) from None
        finally:
            self.remote.remove_listener(listener)
        return self.state

    async def wait_param(self, name: str, test: Callable[[Any], bool], timeout: float = 5.0) -> Any:
        """Wait until parameter ``name`` has quality ok and ``test(value)`` is true.

        Args:
            name: Parameter name.
            test: Called with the value; the wait ends when it returns true.
            timeout: Most seconds to wait.
        """
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            pv = self.params[name]
            if pv.quality == "ok" and pv.value is not None and test(pv.value):
                return pv.value
            if asyncio.get_running_loop().time() > deadline:
                raise TimeoutError(f"{self.name}.{name} never satisfied the test ({pv.value!r})")
            await asyncio.sleep(0.02)
