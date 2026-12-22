"""The domain runtime: hosts machines, polls their readers, serves commands and snapshots,
publishes heartbeats, and runs blocking driver calls in worker threads.

Each hosted machine has a :class:`MachineHost` with:

* a scheduler task that runs one *action* at a time (a command, or a cascade of automatic
  transitions), so commands to one machine run in order and never interleave with each
  other or with rule firings. While a command's callbacks run, the scheduler keeps
  publishing state changes and evaluating rules: an automatic transition that becomes
  enabled, an event marked ``.interrupts()`` or an ``abort`` interrupts the command
  (decision D17);
* an outbox that publishes state and parameter messages in sequence order;
* a single worker thread for its blocking calls (one instrument, one thread), so a slow
  driver never stalls the event loop or other machines.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import functools
import inspect
import logging
import socket
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from ._compat import enabled_event_ids, has_foreign_callbacks, refused_event
from .errors import (
    ArgumentRejected,
    CommandInterrupted,
    CommandRejected,
    NotOwner,
    PayloadTooLarge,
    RuleLoopError,
    SettingRejected,
    TransitionNotAllowed,
    TransportError,
)
from .machine import (
    DistributedStateMachine,
    MachineSpec,
    as_spec,
    end_hosting,
    hosting,
    publish_param,
    set_interrupt_token,
)
from .messages import (
    LARGE_VALUE,
    CommandMsg,
    CommandReply,
    Heartbeat,
    MachineMeta,
    ParamMeta,
    ParamMsg,
    ParamReply,
    ParamRequest,
    ParamValue,
    SnapshotReply,
    SnapshotRequest,
    StateMsg,
    decode,
    dispose_value,
    encode,
    new_id,
    pack_value,
    unpack_value,
)
from .params import Param, Setting, param_state
from .proxies import Directory, RemoteMachine, rpc_subject, split_name, subject_base
from .readers import Reader, reader_of, reader_state
from .rules import Rule, RuleEngine
from .worker import WorkerThread

if TYPE_CHECKING:
    from .ownership import Ownership
    from .transport.base import Subscription, Transport

__all__ = ["DomainRuntime", "MachineHost", "ParameterChange"]

log = logging.getLogger("labfsm.runtime")

R = TypeVar("R")


@dataclass(frozen=True)
class ParameterChange:
    """Passed to ``on_parameter_change`` callbacks (see :mod:`labfsm.exporters`)."""

    machine: str
    """Full machine name."""
    param: str
    """Parameter name."""
    value: Any
    """The new value."""
    quality: str
    """``ok``, ``error``, or ``inactive`` (not polled in the machine's state)."""
    ts: float
    """Time of the change (Unix seconds)."""
    unit: str | None = None
    """The parameter's unit."""


@dataclass
class _Job:
    """A command waiting to run, and the future its reply goes to."""

    cmd: CommandMsg
    future: asyncio.Future[CommandReply]


@dataclass
class _Action:
    """What the machine is doing right now: one command, or one cascade of rules."""

    kind: Literal["cmd", "rules"]
    job: _Job | None
    token: threading.Event
    """Set when the action is interrupted (read by ``fsm_interrupted``/``fsm_sleep``)."""
    before: Any
    """The machine's configuration when the action started."""
    seen_state: str
    interruptible: bool
    started: float = field(default_factory=time.monotonic)
    task: asyncio.Task[None] | None = None
    interrupted_by: str | None = None
    by_rule: bool = False


ACTION_POLL = 0.05
"""While an action runs, how often the scheduler checks for a changed state (s)."""

SLOW_INTERRUPT = 1.0
"""An interrupted action still running after this long gets a warning (s)."""


@dataclass
class LogRecord:
    """One entry of a host's local log (shown in the local expert view)."""

    ts: float
    """Time of the entry (Unix seconds)."""
    level: str
    """Log level name (``"INFO"``...)."""
    message: str
    """The text."""


@dataclass
class _Transition:
    event: str
    source: str
    target: str
    sender: str | None = None
    """Who caused it: the command's sender, or ``"rule"``. Recorded when the transition
    happens, because the state may be published by the scheduler before the action that
    caused it has ended."""


@dataclass
class _Checked:
    """One output of a read, ready to publish: its new value, or why it has none."""

    param: str
    value: Any = None
    changed: bool = False
    packed: bytes | None = None
    large: bool = False
    """The value is kept encoded only (``packed``)."""
    error: str | None = None


@dataclass
class _PollGate:
    """Whether a reader with ``polled_in`` may poll in the machine's current state."""

    reader: Reader
    open: bool = True
    generation: int = 0
    """Incremented at each change: a read that spans one is discarded."""
    changed: asyncio.Event = field(default_factory=asyncio.Event)


class _QueuedEventError(Exception):
    """An event that a callback had queued (``self.send(...)``) failed while the event sent
    by the runtime was being processed. ``__cause__`` is the original exception."""

    def __init__(self, event: str, error: Exception) -> None:
        super().__init__(f"queued event {event!r} failed: {error}")
        self.event = event
        self.error = error


class _TransitionListener:
    """Library listener recording every transition of the hosted machine, and which event
    the machine is processing."""

    def __init__(self, host: MachineHost) -> None:
        self.host = host

    def prepare_event(self, event: Any) -> dict[str, Any]:
        # called before the guards and callbacks of each event, queued ones included
        self.host._processing = str(event) if event is not None else "<eventless>"
        return {}  # the library merges the result into the callbacks' arguments

    def after_transition(self, event: Any, source: Any, target: Any) -> None:
        self.host._record_transition(str(event), source.id, target.id)


class MachineHost:
    """Hosts one machine instance inside a :class:`DomainRuntime`."""

    def __init__(self, runtime: DomainRuntime, spec: MachineSpec) -> None:
        """
        Args:
            runtime: The runtime hosting the machine.
            spec: How to build the machine.
        """
        self.runtime = runtime
        self.spec = spec
        self.name = spec.full_name
        self.domain, self.short = split_name(self.name)
        self.cls = spec.cls
        self.machine: DistributedStateMachine | None = None
        self.worker = WorkerThread(f"fsm-{self.short}")
        self.seq = 0
        self.excluded: set[str] = set()
        self.manual = False
        self.rules = RuleEngine(self.cls.fsm_rules)
        self.last_rule_error: str | None = None
        self.rule_errors: list[str] = []
        self.local_log: collections.deque[LogRecord] = collections.deque(maxlen=500)
        self._commands: collections.deque[_Job] = collections.deque()
        self._urgent: collections.deque[_Job] = collections.deque()
        self._wake = asyncio.Event()
        self._action: _Action | None = None
        self._eval_pending = False
        self._flush_pending = False
        self._callback_depth = 0
        self._immediate: set[asyncio.Task[None]] = set()
        self._immediate_lock = asyncio.Lock()  # immediate writes stay in arrival order
        self.rules_halted = False
        self._transitions: list[_Transition] = []
        self._transition_count = 0
        self._processing: str | None = None
        """The event the machine is processing, or processed last."""
        self._outbox: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self._group: list[tuple[ParamMsg, bytes]] | None = None
        """Updates of the read being published, held back until all are known."""
        self._tasks: list[asyncio.Task[None]] = []
        self._poll_tasks: dict[str, asyncio.Task[None]] = {}
        self._gates: dict[str, _PollGate] = {}
        """By reader name, for the readers polled only in some states."""
        self._subs: list[Subscription] = []
        self._related: list[RemoteMachine] = []
        self._last_published: tuple[Any, ...] | None = None
        self._meta: MachineMeta | None = None
        self.started = False
        self.resumed = False
        """Whether ``fsm_resume()`` chose the start state (set during construction)."""
        self.loop: asyncio.AbstractEventLoop | None = None

    # -- construction -----------------------------------------------------------------

    async def construct(self) -> None:
        """Instantiate the machine (inside the hosting context) and enter its initial state."""
        self.loop = asyncio.get_running_loop()
        token = hosting(self, self.name)
        try:
            machine = self.cls(**self.spec.kwargs)
        finally:
            end_hosting(token)
        self.machine = machine
        machine.add_listener(_TransitionListener(self))  # type: ignore[no-untyped-call]
        result = machine.activate_initial_state()
        if inspect.isawaitable(result):
            await result
        self._transitions.clear()
        for name in self.cls.fsm_params:
            param_state(machine, name)
        self._gates = {
            r.name: _PollGate(r) for r in self.cls.fsm_readers.values() if r.polled_in is not None
        }
        self.sync_polling()
        self._meta = build_meta(self.name, machine)

    async def start(self) -> None:
        """Serve commands/snapshots and start the worker, outbox and pollers."""
        assert self.machine is not None
        t = self.runtime.transport
        self._subs.append(await t.serve(rpc_subject(self.name, "cmd"), self._on_command))
        self._subs.append(await t.serve(rpc_subject(self.name, "snapshot"), self._on_snapshot))
        self._subs.append(await t.serve(rpc_subject(self.name, "param"), self._on_param))
        loop = asyncio.get_running_loop()
        self._tasks.append(loop.create_task(self._worker(), name=f"fsm-worker-{self.name}"))
        self._tasks.append(loop.create_task(self._drain_outbox(), name=f"fsm-out-{self.name}"))
        self._publish_state(force=True)
        for reader in self.cls.fsm_readers.values():
            self._start_poll(reader)
        self.started = True
        how = "resumed by fsm_resume()" if self.resumed else "initial state"
        self.log("info", f"started in state {self.machine.state_name} ({how})")

    def connect_relationships(self) -> None:
        """Track every related machine and re-evaluate rules when one changes."""
        directory = self.runtime.directory
        for rel in self.cls.fsm_relationships.values():
            for n in rel.names:
                remote = directory.get(n)
                remote.add_listener(self._on_related_change)
                self._related.append(remote)
                if rel.kind != "peer":
                    self.runtime.announce_parent(n, self.name)
        self.request_evaluate()

    async def shut_down(self, timeout: float) -> None:
        """Graceful part of a stop: stop serving commands, interrupt the running command
        (a running rule cascade may finish), stop polling, then call the machine's
        ``fsm_shutdown()`` hook, all within ``timeout`` seconds.

        Args:
            timeout: Seconds allowed for all of it.
        """
        machine = self.machine
        if machine is None or not self.started:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        for sub in self._subs:
            with contextlib.suppress(TransportError):
                await sub.unsubscribe()
        self._subs.clear()
        if self._action is not None and self._action.interruptible:
            await self._interrupt("shutdown")
        action = self._action
        if action is not None and action.task is not None:
            await asyncio.wait({action.task}, timeout=max(0.0, deadline - loop.time()))
        self.started = False  # no more rule evaluations
        polls = list(self._poll_tasks.values())
        for task in polls:
            task.cancel()
        for task in polls:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._poll_tasks.clear()
        if type(machine).fsm_shutdown is DistributedStateMachine.fsm_shutdown:
            return  # not overridden
        self.log("info", "fsm_shutdown()")
        try:
            async with asyncio.timeout(max(0.1, deadline - loop.time())):
                await self._call(machine.fsm_shutdown)
        except TimeoutError:
            self.log("error", f"fsm_shutdown() did not finish within {timeout:g} s")
        except Exception as err:
            self.log("error", f"fsm_shutdown() failed: {type(err).__name__}: {err}")

    async def stop(self) -> None:
        """Stop everything this host runs (the machine object is dropped)."""
        self.started = False
        for remote in self._related:
            remote.remove_listener(self._on_related_change)
        for sub in self._subs:
            with contextlib.suppress(TransportError):
                await sub.unsubscribe()
        self._subs.clear()
        tasks = self._tasks + list(self._poll_tasks.values()) + list(self._immediate)
        if self._action is not None and self._action.task is not None:
            self._action.token.set()
            tasks.append(self._action.task)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        self._poll_tasks.clear()
        self._action = None
        pending = list(self._urgent) + list(self._commands)
        self._urgent.clear()
        self._commands.clear()
        for job in pending:
            self._reply(job, self._error_reply(job.cmd, "MachineDead", f"{self.name} stopped"))
        self.worker.shutdown()

    # -- helpers ------------------------------------------------------------------------

    def log(self, level: str, message: str) -> None:
        """Log to ``labfsm.runtime`` and to the local expert log.

        Args:
            level: Log level name (``"INFO"``, ``"WARNING"``...).
            message: The text.
        """
        self.local_log.append(LogRecord(time.time(), level, message))
        getattr(log, level if level != "warn" else "warning")("%s: %s", self.name, message)

    def on_loop(self) -> bool:
        """Whether the caller runs on this host's event loop (or no loop is known yet)."""
        if self.loop is None:
            return True
        try:
            return asyncio.get_running_loop() is self.loop
        except RuntimeError:
            return False

    def call_soon_threadsafe(self, fn: Callable[[], Any]) -> None:
        """Run ``fn`` on this host's event loop.

        Args:
            fn: Called without arguments.
        """
        assert self.loop is not None
        self.loop.call_soon_threadsafe(fn)

    @property
    def max_payload(self) -> int:
        """Largest message the bus accepts."""
        return self.runtime.transport.max_payload

    async def run_blocking(self, call: Callable[[], R]) -> R:
        """Run ``call()`` in this machine's worker thread (in the caller's context, so
        that a command's callbacks see its interrupt flag).

        Args:
            call: Called without arguments.
        """
        ctx = contextvars.copy_context()
        return await asyncio.wrap_future(self.worker.submit(functools.partial(ctx.run, call)))

    async def run_callback(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a user action callback (enter/exit/before/on/after): ``async def`` ones on
        the event loop, others in the worker thread. Tracks that a callback is running:
        only then can a rule interrupt a command.

        Args:
            fn: The user's callback.
            *args: Its positional arguments.
            **kwargs: Its keyword arguments.
        """
        self._callback_depth += 1
        try:
            if inspect.iscoroutinefunction(fn):
                return await fn(*args, **kwargs)
            return await self.run_blocking(functools.partial(fn, *args, **kwargs))
        finally:
            self._callback_depth -= 1

    @property
    def _thread_busy(self) -> bool:
        return self.worker.busy

    def on_worker_thread(self) -> bool:
        """Whether the caller runs in this machine's worker thread."""
        return self.worker.on_thread()

    def sleep_in_thread(self, seconds: float, token: threading.Event | None) -> None:
        """``fsm_sleep()`` in the worker thread: wait, running meanwhile the blocking calls
        queued for the thread (parameter reads above all), so that rules keep seeing fresh
        values during a long blocking callback; driver calls still never overlap.
        Raises :class:`CommandInterrupted` as soon as ``token`` is set.

        Args:
            seconds: How long to sleep.
            token: The running command's interrupt flag, or ``None``.
        """
        if self.worker.wait(seconds, token):
            raise CommandInterrupted(f"{self.name}: command interrupted")

    async def _call(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Call ``fn``: await it if async, else run it in the worker thread."""
        if inspect.iscoroutinefunction(fn):
            return await fn(*args)
        result = await self.run_blocking(lambda: fn(*args))
        if inspect.isawaitable(result):
            result = await result
        return result

    @property
    def active(self) -> set[str]:
        """Ids of the machine's active states."""
        assert self.machine is not None
        return self.machine.active_state_ids

    @property
    def state(self) -> str:
        """Published state string."""
        assert self.machine is not None
        return self.machine.state_name

    def allowed_events(self) -> list[str]:
        """Events with a transition from the current configuration."""
        assert self.machine is not None
        seen: dict[str, None] = {}
        for ev in self.machine.allowed_events:
            seen[ev.id] = None
        return list(seen)

    @property
    def ownership(self) -> Ownership:
        """The runtime's ownership table."""
        return self.runtime.ownership

    def effective_owner(self) -> str | None:
        """User owning this machine directly or through a parent."""
        return self.ownership.effective_owner(self.name)

    # -- publishing ---------------------------------------------------------------------

    def _emit(self, subject: str, data: bytes) -> None:
        self._outbox.put_nowait((subject, data))

    async def _drain_outbox(self) -> None:
        t = self.runtime.transport
        while True:
            subject, data = await self._outbox.get()
            try:
                await t.publish(subject, data)
            except TransportError as err:
                log.debug("%s: publish failed: %s", self.name, err)

    def _record_transition(self, event: str, source: str, target: str) -> None:
        self._transitions.append(_Transition(event, source, target, self._cause()))
        self._transition_count += 1
        self.sync_polling()
        if self.started:
            self._flush_pending = True
            self.request_evaluate()
            self._wake.set()

    def _cause(self) -> str | None:
        """Who is acting on the machine right now: ``"rule"`` during a rule cascade, the
        sender during a command, ``None`` outside an action."""
        action = self._action
        if action is None:
            return None
        if action.kind == "rules":
            return "rule"
        return action.job.cmd.sender if action.job is not None else None

    def _publish_state(self, force: bool = False, sender: str | None = None) -> None:
        """Publish the state if it changed. Each transition carries its own sender;
        ``sender`` is for transitions that have none, and for publications without one."""
        assert self.machine is not None
        transitions, self._transitions = self._transitions, []
        key = (self.state, self.effective_owner(), tuple(sorted(self.excluded)), self.manual)
        if not force and not transitions and key == self._last_published:
            return
        self._last_published = key
        last = transitions[-1] if transitions else None
        for tr in transitions:
            by = tr.sender or sender
            self.log(
                "info",
                f"transition {tr.source} -> {tr.target} on {tr.event}"
                + (f" (from {by})" if by else ""),
            )
        if last is not None and last.sender:
            sender = last.sender
        self.seq += 1
        msg = StateMsg(
            machine=self.name,
            state=self.state,
            seq=self.seq,
            owner=key[1],
            excluded=sorted(self.excluded),
            epoch=self.runtime.epoch,
            manual=self.manual,
            allowed_events=self.allowed_events(),
            event=last.event if last else None,
            source=last.source if last else None,
            sender=sender,
        )
        self._emit(subject_base(self.name) + ".state", encode(msg))
        self.runtime._state_changed(self, msg)

    def param_changed(self, name: str) -> None:
        """Called by :func:`publish_param` whenever a parameter changed.

        A value too large for the bus is not published: the parameter is published with
        quality ``error`` and the reason instead (once, not on every poll), and keeps its
        value locally.

        Args:
            name: Parameter name.
        """
        assert self.machine is not None
        st = param_state(self.machine, name)
        if st.packed is None and st.value is not None:
            st.packed = pack_value(st.value)
        packed = st.packed
        quality, error = st.quality, st.error
        limit = self.max_payload
        next_seq = self.seq + 1
        msg = self._param_msg(name, packed, quality, error, st.ts, next_seq)
        data = encode(msg)
        if len(data) > limit:
            too_large = PayloadTooLarge(len(data), limit, f"value of {name}")
            st.quality, st.error = "error", str(too_large)
            if st.too_large:
                return  # already reported; nothing new to publish
            st.too_large = True
            self.log("warning", f"{name}: {too_large}")
            msg = self._param_msg(name, None, "error", st.error, st.ts, next_seq)
            data = encode(msg)
            quality = "error"
        elif st.too_large:
            st.too_large = False
            self.log("info", f"{name}: value fits on the bus again")
        self.seq = next_seq
        if self._group is None:
            self._emit_param(msg, data)
        else:
            self._group.append((msg, data))
        self.runtime._param_changed(self, name, st.value, quality, st.ts)
        self.request_evaluate()

    def _emit_param(self, msg: ParamMsg, data: bytes) -> None:
        self._emit(f"{subject_base(self.name)}.param.{msg.param}", data)

    @contextlib.contextmanager
    def _one_group(self) -> Iterator[None]:
        """Hold back the parameter updates published inside, then send them as one group.
        Never await inside. A nested use joins the outer group."""
        if self._group is not None:
            yield
            return
        self._group = []
        try:
            yield
        finally:
            group, self._group = self._group, None
            self._emit_group(group)

    def _emit_group(self, group: list[tuple[ParamMsg, bytes]]) -> None:
        """Send the updates of one read, all but the last marked ``more`` (which does not
        change their size), so that receivers apply them together."""
        for msg, _ in group[:-1]:
            msg.more = True
            self._emit_param(msg, encode(msg))
        for msg, data in group[-1:]:
            self._emit_param(msg, data)

    def _param_msg(
        self,
        name: str,
        packed: bytes | None,
        quality: str,
        error: str | None,
        ts: float,
        seq: int,
    ) -> ParamMsg:
        return ParamMsg(
            machine=self.name,
            param=name,
            packed=packed,
            seq=seq,
            ts=ts,
            quality=quality,  # type: ignore[arg-type]
            error=error,
            epoch=self.runtime.epoch,
        )

    def force_republish(self) -> None:
        """Publish the current state again even if unchanged (after a reconnection)."""
        self._last_published = None
        self.republish()

    def republish(self) -> None:
        """Publish the state again (after an ownership or exclusion change)."""
        if self.started:
            self._flush_pending = True
            self._wake.set()

    # -- snapshot -----------------------------------------------------------------------

    def param_value(self, name: str) -> ParamValue:
        """Current value of parameter ``name`` as it is shipped (too-large values left out).

        Args:
            name: Parameter name.
        """
        assert self.machine is not None
        st = param_state(self.machine, name)
        if st.too_large:
            return ParamValue(packed=None, quality="error", ts=st.ts, error=st.error)
        if st.packed is None and st.value is not None:
            st.packed = pack_value(st.value)
        return ParamValue(packed=st.packed, quality=st.quality, ts=st.ts, error=st.error)

    def snapshot(self, with_meta: bool = True) -> SnapshotReply:
        """Full current state, fitted under the bus's size limit: parameter values that do
        not fit are marked ``omitted`` (proxies fetch them one by one), so the state of a
        machine can always be synchronised.

        Args:
            with_meta: Include the machine's static metadata.
        """
        assert self.machine is not None
        params = {name: self.param_value(name) for name in self.cls.fsm_params}
        reply = self._snapshot(params, with_meta)
        limit = self.max_payload
        if sum(p.size for p in params.values()) + 4096 < limit // 2:
            return reply  # comfortably small: no need to measure
        base = {n: p.without_value() for n, p in params.items()}
        budget = limit - len(encode(self._snapshot(base, with_meta))) - 64
        if budget < 0 and with_meta:
            with_meta = False
            budget = limit - len(encode(self._snapshot(base, False))) - 64
        fitted: dict[str, ParamValue] = {}
        for name, pv in sorted(params.items(), key=lambda kv: kv[1].size):
            cost = pv.size + 16
            if pv.packed is None or cost <= budget:
                fitted[name] = pv
                budget -= cost if pv.packed is not None else 0
            else:
                fitted[name] = pv.without_value(omitted=True)
        omitted = sorted(n for n, p in fitted.items() if p.omitted)
        if omitted:
            log.debug("%s: snapshot omits %s (size limit)", self.name, ", ".join(omitted))
        return self._snapshot({n: fitted[n] for n in params}, with_meta)

    def _snapshot(self, params: dict[str, ParamValue], with_meta: bool) -> SnapshotReply:
        return SnapshotReply(
            machine=self.name,
            state=self.state,
            params=params,
            seq=self.seq,
            owner=self.effective_owner(),
            excluded=sorted(self.excluded),
            epoch=self.runtime.epoch,
            manual=self.manual,
            allowed_events=self.allowed_events(),
            meta=self._meta if with_meta else None,
        )

    async def _on_snapshot(self, subject: str, data: bytes) -> bytes:
        req = decode(SnapshotRequest, data)
        return encode(self.snapshot(req.with_meta))

    async def _on_param(self, subject: str, data: bytes) -> bytes:
        req = decode(ParamRequest, data)
        if req.param not in self.cls.fsm_params:
            pv = ParamValue(quality="error", error=f"no parameter {req.param!r}")
        else:
            pv = self.param_value(req.param)
        return encode(ParamReply(param=req.param, value=pv, seq=self.seq, epoch=self.runtime.epoch))

    # -- commands -----------------------------------------------------------------------

    async def _on_command(self, subject: str, data: bytes) -> bytes:
        cmd = decode(CommandMsg, data)
        future: asyncio.Future[CommandReply] = asyncio.get_running_loop().create_future()
        self._enqueue(cmd, future)  # enqueue before any await: FIFO
        reply = await future
        data = encode(reply)
        if len(data) > self.max_payload:
            self.log("warning", f"reply to {cmd.event!r} too large for the bus; result dropped")
            data = encode(reply.model_copy(update={"result": None}))
        return data

    async def submit(self, cmd: CommandMsg) -> CommandReply:
        """Run a command through the scheduler without the transport (local UI, tests).

        Args:
            cmd: The command.
        """
        future: asyncio.Future[CommandReply] = asyncio.get_running_loop().create_future()
        self._enqueue(cmd, future)
        return await future

    def _is_urgent(self, cmd: CommandMsg) -> bool:
        if cmd.kind == "control":
            return cmd.event == "abort"
        return cmd.kind == "event" and cmd.event in self.cls.fsm_interrupting

    def _is_immediate(self, cmd: CommandMsg) -> bool:
        if cmd.kind != "set":
            return False
        param = self.cls.fsm_params.get(str(cmd.kwargs.get("param", "")))
        return isinstance(param, Setting) and param.immediate

    def _enqueue(self, cmd: CommandMsg, future: asyncio.Future[CommandReply]) -> None:
        job = _Job(cmd, future)
        if self._is_immediate(cmd):
            task = asyncio.get_running_loop().create_task(
                self._run_immediate(job), name=f"fsm-set-{self.name}"
            )
            self._immediate.add(task)
            task.add_done_callback(self._immediate.discard)
            return
        (self._urgent if self._is_urgent(cmd) else self._commands).append(job)
        self._wake.set()

    async def _run_immediate(self, job: _Job) -> None:
        """A write of an ``immediate`` setting: not in line with the commands, never an
        interruption. Same checks as any write (manual mode, ownership, validation
        against the current state); ``write_x`` goes through the worker thread, so it
        never overlaps the running command's own driver calls."""
        async with self._immediate_lock:
            try:
                reply = await self._run_command(job.cmd)
            except asyncio.CancelledError:
                self._reply(job, self._error_reply(job.cmd, "MachineDead", f"{self.name} stopped"))
                raise
        self._reply(job, reply)

    def request_evaluate(self) -> None:
        """Ask for a rule evaluation (coalesced)."""
        if self.started and self.rules.rules and not self._eval_pending:
            self._eval_pending = True
            self._wake.set()

    def _on_related_change(self, remote: RemoteMachine, kind: str) -> None:
        self.request_evaluate()

    @property
    def busy(self) -> bool:
        """Whether the machine runs an action or has work waiting (used by ``settle``)."""
        return bool(
            self._action is not None
            or self._immediate
            or self._commands
            or self._urgent
            or self._eval_pending
            or self._flush_pending
            or not self._outbox.empty()
        )

    @property
    def pending_commands(self) -> int:
        """Commands waiting for the current action to end."""
        return len(self._commands) + len(self._urgent)

    @property
    def running(self) -> str | None:
        """Description of the command being run, if any (local expert view)."""
        action = self._action
        if action is None or action.job is None:
            return None
        return f"{_describe(action.job.cmd)} from {action.job.cmd.sender or '?'}"

    # -- the scheduler --------------------------------------------------------------------

    async def _worker(self) -> None:
        while True:
            if self._action is not None:
                # asyncio.timeout, not wait_for: on Python 3.11 wait_for can turn a
                # cancellation that lands at its timeout into a TimeoutError, and this
                # loop would then never stop (host.stop() hung, CI's 3.11 job with it)
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(ACTION_POLL):
                        await self._wake.wait()
            else:
                await self._wake.wait()
            self._wake.clear()
            try:
                await self._step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s: scheduler step failed", self.name)

    async def _step(self) -> None:
        """One pass of the scheduler: publish, interrupt if needed, start the next action.

        Order of precedence once the machine is idle: rule cascades first (protective
        logic wins), then interrupting commands, then ordinary commands in arrival order.
        """
        assert self.machine is not None
        self.sync_polling()
        action = self._action
        if action is not None and action.kind == "cmd" and self.state != action.seen_state:
            # A command's callback is still running in the new state: show that state now.
            # Not for a rule cascade: its state is published once each transition, with
            # its protective entry callbacks, is complete.
            action.seen_state = self.state
            self._flush_pending = True
            self.request_evaluate()
        if self._flush_pending:
            self._flush_pending = False
            self._publish_state()
        while self._urgent:
            job = self._urgent[0]
            if job.cmd.kind == "control":  # abort
                self._urgent.popleft()
                await self._abort(job)
                continue
            if self._action is None:
                break
            refusal = self._refusal(job.cmd)
            if refusal is not None:
                self._urgent.popleft()
                self._reply(job, refusal)
                continue
            if self._action.interruptible and job.cmd.event in self.allowed_events():
                await self._interrupt(f"{job.cmd.event!r} from {job.cmd.sender or '?'}")
            break  # it runs as soon as the machine is idle
        action = self._action
        if (
            self._eval_pending
            and action is not None
            and action.interruptible
            and self._callback_depth > 0  # not between callbacks: the command is ending
        ):
            self._eval_pending = False  # the command's end triggers a full evaluation anyway
            rule = await self._interrupting_rule()
            if rule is not None:
                await self._interrupt(
                    f"rule {rule.event!r} ({rule.predicate.describe()})", by_rule=True
                )
        if self._action is None:
            if self._eval_pending:
                self._eval_pending = False
                self._start_action("rules", None)
            elif self._urgent:
                self._start_action("cmd", self._urgent.popleft())
            elif self._commands:
                self._start_action("cmd", self._commands.popleft())

    def _start_action(self, kind: Literal["cmd", "rules"], job: _Job | None) -> None:
        assert self.machine is not None
        token = threading.Event()
        action = _Action(
            kind=kind,
            job=job,
            token=token,
            before=type(self.machine.configuration)(self.machine.configuration),
            seen_state=self.state,
            interruptible=job is not None and job.cmd.kind == "event",
        )
        ctx = contextvars.copy_context()
        ctx.run(set_interrupt_token, token)
        if job is not None:
            self.rules_halted = False
            coro = self._command_action(action, job)
        else:
            coro = self._rules_action()
        task = asyncio.get_running_loop().create_task(
            coro, name=f"fsm-{kind}-{self.name}", context=ctx
        )
        action.task = task
        self._action = action
        task.add_done_callback(functools.partial(self._action_done, action))

    def _action_done(self, action: _Action, task: asyncio.Task[None]) -> None:
        if self._action is action:
            self._action = None
        if not task.cancelled() and task.exception() is not None:
            log.error("%s: action failed", self.name, exc_info=task.exception())
        if action.kind == "cmd":
            self.request_evaluate()  # automatic transitions enabled by the command (D4)
        self._flush_pending = True
        self._wake.set()

    async def _rules_action(self) -> None:
        await self._evaluate()

    async def _command_action(self, action: _Action, job: _Job) -> None:
        cmd = job.cmd
        try:
            reply = await self._run_command(cmd)
        except asyncio.CancelledError:
            if action.interrupted_by is None:
                raise  # the host is stopping
            reply = self._interrupted_reply(action, cmd)
        except Exception:
            log.exception("%s: command failed", self.name)
            reply = self._error_reply(cmd, "InternalError", "internal error")
        self._publish_state(sender=cmd.sender)
        self._reply(job, reply)

    def _interrupted_reply(self, action: _Action, cmd: CommandMsg) -> CommandReply:
        """Repair the configuration after a cancelled command and describe what happened."""
        assert self.machine is not None
        if not self.machine.configuration:  # cut between exiting and entering states
            self.machine.configuration = action.before
        before = ",".join(s.id for s in action.before)
        entered = self.state != before
        if entered and not self._transitions:
            # the target was entered but the transition's after-callbacks were cut short
            self._transitions.append(_Transition(cmd.event, before, self.state, cmd.sender))
        text = f"{_describe(cmd)} interrupted by {action.interrupted_by} in state {self.state}"
        self.log("warning", text)
        if entered and action.by_rule:
            # The commanded transition happened; the rule takes over, as it would have
            # right after the command (D4), only sooner. Not a failure of the command.
            return CommandReply(
                id=cmd.id, ok=True, new_state=self.state, interrupted=action.interrupted_by
            )
        return self._error_reply(cmd, "CommandInterrupted", text)

    async def _interrupt(self, reason: str, *, by_rule: bool = False) -> None:
        """Interrupt the running command and wait until it has stopped."""
        action = self._action
        if action is None or action.task is None or not action.interruptible:
            return
        if action.interrupted_by is None:
            action.interrupted_by = reason
            action.by_rule = by_rule
        action.token.set()
        self.worker.wake()  # wake a callback sleeping in fsm_sleep()
        action.task.cancel()
        done, _ = await asyncio.wait({action.task}, timeout=SLOW_INTERRUPT)
        if not done:
            self.log(
                "warning",
                f"{self.running} still running {SLOW_INTERRUPT:.0f} s after being interrupted "
                "(does a callback catch CancelledError?)",
            )
            await asyncio.wait({action.task})
        for _ in range(20):  # give a cooperative callback time to leave the thread
            if not self._thread_busy:
                break
            await asyncio.sleep(0.01)
        if self._thread_busy:
            self.log(
                "warning",
                "a blocking callback is still running in the worker thread; the next blocking "
                "call waits for it (check self.fsm_interrupted or use self.fsm_sleep())",
            )

    async def _abort(self, job: _Job) -> None:
        """``abort``: interrupt the running command and drop the waiting ones."""
        cmd = job.cmd
        refusal = self._refusal(cmd)
        if refusal is not None:
            self._reply(job, refusal)
            return
        who = cmd.sender or "?"
        dropped = list(self._commands)
        self._commands.clear()
        for waiting in dropped:
            self._reply(
                waiting,
                self._error_reply(
                    waiting.cmd, "CommandInterrupted", f"aborted by {who} before it ran"
                ),
            )
        interrupted = self._action is not None and self._action.interruptible
        if interrupted:
            await self._interrupt(f"abort from {who}")
        self.log(
            "warning",
            f"abort from {who}: "
            + ("interrupted the running command" if interrupted else "nothing to interrupt")
            + (f", dropped {len(dropped)} waiting command(s)" if dropped else ""),
        )
        self._reply(job, CommandReply(id=cmd.id, ok=True, new_state=self.state, result=interrupted))

    def _refusal(self, cmd: CommandMsg) -> CommandReply | None:
        """The reply to an interrupting command refused before it can interrupt anything."""
        if cmd.from_parent and self.manual and (cmd.kind != "control" or cmd.event == "abort"):
            self.log("info", f"manual mode: ignoring {cmd.event!r} from parent {cmd.sender}")
            return CommandReply(id=cmd.id, ok=True, new_state=self.state, ignored=True)
        try:
            self.ownership.check(self.name, cmd)
            if cmd.kind == "event":
                self._event_arguments(cmd)
        except (NotOwner, ArgumentRejected) as err:
            self.log("warning", f"rejected {_describe(cmd)} from {cmd.sender or '?'}: {err}")
            return self._error_reply(cmd, _error_type(err), str(err))
        return None

    def _event_arguments(self, cmd: CommandMsg) -> dict[str, Any]:
        """The arguments of an event, checked and converted for the callbacks it runs from
        the current state (raises ``ArgumentRejected``)."""
        signature = self.cls.fsm_event_args.get(cmd.event)
        if signature is None:  # no such event: python-statemachine refuses it
            return cmd.kwargs
        foreign = has_foreign_callbacks(self.machine, _TransitionListener)
        return signature.check(cmd.kwargs, self.active, open_=foreign)

    async def _interrupting_rule(self) -> Rule | None:
        """The first interrupting rule enabled in the current configuration, guards
        included."""
        if self.rules_halted:
            return None
        assert self.machine is not None
        current = self._active_for_rules()
        enabled: set[str] | None = None
        for rule in self.rules.rules:
            if not rule.interrupt or not (rule.sources & current):
                continue
            try:
                holds = rule.predicate.evaluate(self.machine) is True
            except Exception:
                holds = False
            if not holds:
                continue
            if enabled is None:
                enabled = await enabled_event_ids(self.machine)
            if rule.event in enabled:
                return rule
        return None

    def _reply(self, job: _Job, reply: CommandReply) -> None:
        if not job.future.done():
            job.future.set_result(reply)

    def _error_reply(self, cmd: CommandMsg, error_type: str, error_msg: str) -> CommandReply:
        return CommandReply(
            id=cmd.id,
            ok=False,
            new_state=self.state if self.machine is not None else None,
            error_type=error_type,
            error_msg=error_msg,
        )

    async def _send_local(self, event: str, **kwargs: Any) -> None:
        """Send ``event`` to the machine, and wait for the events its callbacks queue too:
        the library runs them inside the same ``send()``. If one of those fails, raises
        :class:`_QueuedEventError`; the machine may then have changed state."""
        assert self.machine is not None
        self._processing = event
        count = self._transition_count
        try:
            result = self.machine.send(event, **kwargs)
            if inspect.isawaitable(result):
                await result
        except Exception as err:
            refused = refused_event(self.machine, err)
            failed = refused or self._processing or event
            # a refusal after a transition is that of a queued event, even of the same name
            if failed != event or (refused and self._transition_count != count):
                raise _QueuedEventError(failed, err) from err
            raise

    def _log_queued_failure(self, err: _QueuedEventError, sent: str) -> None:
        self.log(
            "error",
            f"event {err.event!r} (queued during {sent}) failed: "
            f"{type(err.error).__name__}: {err.error}",
        )

    async def _evaluate(self) -> None:
        if not self.rules.rules or self.rules_halted:
            return
        assert self.machine is not None

        async def fire(rule: Rule) -> bool:
            before, count = self.active, self._transition_count
            fired = f"rule fired {rule.event!r} ({rule.predicate.describe()})"
            try:
                await self._send_local(rule.event)
            except Exception as err:
                self._publish_state(sender="rule")
                if isinstance(err, _QueuedEventError):  # the rule's own transition completed
                    self.log("info", fired)
                    self._log_queued_failure(err, f"automatic {rule.event!r}")
                elif refused_event(self.machine, err) is None:  # else a guard refused it
                    self.log(
                        "error", f"automatic {rule.event!r} failed: {type(err).__name__}: {err}"
                    )
                # a callback may fail after the transition: it counts for the loop limit
                return self._transition_count != count or self.active != before
            self.log("info", fired)
            self._publish_state(sender="rule")
            return True

        try:
            await self.rules.run(self.machine, self._active_for_rules, fire, self.name)
        except RuleLoopError as err:
            self.rules_halted = True
            self.log("error", "automatic transitions halted until the next command")
            self.last_rule_error = str(err)
            self.rule_errors.append(str(err))
            self.local_log.append(LogRecord(time.time(), "error", str(err)))
            self._publish_state(sender="rule")

    async def _run_command(self, cmd: CommandMsg) -> CommandReply:
        assert self.machine is not None
        reply: CommandReply
        try:
            if cmd.from_parent and self.manual and cmd.kind != "control":
                self.log("info", f"manual mode: ignoring {cmd.event!r} from parent {cmd.sender}")
                reply = CommandReply(id=cmd.id, ok=True, new_state=self.state, ignored=True)
            else:
                self.ownership.check(self.name, cmd)
                if cmd.kind == "event":
                    kwargs = self._event_arguments(cmd)
                    self.log("info", f"command {cmd.event!r} from {cmd.sender or '?'}")
                    await self._send_local(cmd.event, **kwargs)
                    self._publish_state(sender=cmd.sender)
                    reply = CommandReply(id=cmd.id, ok=True, new_state=self.state)
                elif cmd.kind == "set":
                    value = await self.set_param(
                        cmd.kwargs.get("param", ""), cmd.kwargs.get("value"), cmd.sender
                    )
                    reply = CommandReply(id=cmd.id, ok=True, new_state=self.state, result=value)
                else:
                    result = await self.control(cmd)
                    reply = CommandReply(id=cmd.id, ok=True, new_state=self.state, result=result)
        except TransitionNotAllowed as err:
            self.log("warning", f"rejected {_describe(cmd)} from {cmd.sender or '?'}: {err}")
            reply = self._error_reply(cmd, "TransitionNotAllowed", str(err))
        except CommandRejected as err:
            self.log("warning", f"rejected {_describe(cmd)} from {cmd.sender or '?'}: {err}")
            reply = self._error_reply(cmd, _error_type(err), str(err))
        except CommandInterrupted:
            raise asyncio.CancelledError from None  # fsm_sleep() noticed the interruption
        except _QueuedEventError as err:
            if isinstance(err.error, CommandInterrupted):
                raise asyncio.CancelledError from None
            self._log_queued_failure(err, _describe(cmd))
            log.debug("traceback", exc_info=True)
            reply = self._error_reply(cmd, _error_type(err.error), str(err))
            reply.failed_event = err.event
        except Exception as err:
            self.log("error", f"{_describe(cmd)} failed: {type(err).__name__}: {err}")
            log.debug("traceback", exc_info=True)
            reply = self._error_reply(cmd, type(err).__name__, str(err))
        return reply

    # -- parameters -----------------------------------------------------------------------

    async def set_param(self, name: str, value: Any, sender: str = "") -> Any:
        """Validate and write Setting ``name`` (owner side). Returns the accepted value
        (``None`` for a large value, which is not echoed back).

        Args:
            name: Name of a Setting.
            value: The value to validate and write.
            sender: Who asked, for the logs.
        """
        assert self.machine is not None
        param = self.cls.fsm_params.get(name)
        if not isinstance(param, Setting):
            raise SettingRejected(f"{self.name} has no setting {name!r}")
        active = self.active

        def prepare() -> tuple[Any, bytes]:
            checked = param.validate(value, active)
            return checked, pack_value(checked)

        if looks_large(value):  # validate and encode in the worker thread
            coerced, packed = await self.run_blocking(prepare)
        else:
            coerced, packed = prepare()
        writer = getattr(self.machine, f"write_{name}", None)
        if writer is not None:
            await self._call(writer, coerced)
        self.log("info", f"set {name} = {short_repr(coerced)} (from {sender or '?'})")
        large = len(packed) > LARGE_VALUE
        publish_param(
            self.machine, name, coerced, "ok", None, packed=packed, changed=True, large=large
        )
        if large:
            if coerced is not value:
                await self.run_blocking(functools.partial(dispose_value, coerced))
            return None
        return coerced

    def _active_for_rules(self) -> set[str]:
        """The active states, once the parameters not polled in them are marked inactive."""
        self.sync_polling()
        return self.active

    def sync_polling(self) -> None:
        """Apply ``polled_in`` to the machine's current state: called whenever it may have
        changed, and before anything uses parameter values, so that no rule sees a value
        of a parameter that is not polled any more. Cheap when nothing changed."""
        for gate in self._gates.values():
            is_open = self._in_polled_state(gate.reader)
            if is_open == gate.open:
                continue
            gate.open = is_open
            gate.generation += 1
            gate.changed.set()  # wakes the poll loop
            if not is_open:
                self._mark_not_polled(gate.reader)

    def _in_polled_state(self, reader: Reader) -> bool:
        return reader.polled_in is None or not self.active.isdisjoint(reader.polled_in)

    def _mark_not_polled(self, reader: Reader) -> None:
        """The machine left the states in which ``reader`` is polled: what it read is now
        ``inactive``. Quality ``error`` goes too, since a reader that is not polled does not
        fail. A setting keeps the value it was given."""
        machine = self.machine
        assert machine is not None
        if not self._pollable(reader):
            return
        with self._one_group():
            for name in reader.outputs:
                st = param_state(machine, name)
                if st.too_large or st.quality == "inactive":
                    continue  # too large to be published in any state, or already marked
                if not isinstance(self.cls.fsm_params[name], Setting):
                    publish_param(machine, name, st.value, "inactive", None, changed=True)
                elif st.quality == "error":
                    publish_param(machine, name, st.value, "ok", None, changed=True)

    def _pollable(self, reader: Reader) -> bool:
        """Whether ``reader`` has a method (it may be set to ``None`` in ``__init__``) and an
        interval."""
        return (
            getattr(self.machine, reader.name, None) is not None
            and reader_state(self.machine, reader.name).every is not None
        )

    def _start_poll(self, reader: Reader) -> None:
        assert self.machine is not None
        old = self._poll_tasks.pop(reader.name, None)
        if old is not None:
            old.cancel()
        if not self._pollable(reader):
            return
        gate = self._gates.get(reader.name)
        if gate is not None and not gate.open:
            self._mark_not_polled(reader)  # polling enabled at runtime, in another state
        self._poll_tasks[reader.name] = asyncio.get_running_loop().create_task(
            self._poll(reader), name=f"fsm-poll-{self.name}.{reader.name}"
        )

    async def _poll(self, reader: Reader) -> None:
        assert self.machine is not None
        machine = self.machine
        read = reader.bind(machine)
        st = reader_state(machine, reader.name)
        gate = self._gates.get(reader.name)
        generation = 0
        while True:
            every = st.every
            if every is None:
                return
            if gate is not None:
                self.sync_polling()
                gate.changed.clear()
                if not gate.open:
                    await gate.changed.wait()
                    continue
                generation = gate.generation
            t0 = time.monotonic()
            try:
                if inspect.iscoroutinefunction(read):
                    values = reader.unpack(await read())
                    if any(looks_large(v) for v in values.values()):
                        results = await self.run_blocking(
                            functools.partial(self._check_outputs, values)
                        )
                    else:
                        results = self._check_outputs(values)
                else:
                    results = await self.run_blocking(
                        lambda: (
                            self._check_outputs(reader.unpack(read()))
                            if self._in_polled_state(reader)  # may have changed in the queue
                            else []
                        )
                    )
            except asyncio.CancelledError:
                raise
            except Exception as err:
                text = f"{type(err).__name__}: {err}"
                results = [_Checked(name, error=text) for name in reader.outputs]
            if gate is not None:
                self.sync_polling()
                if gate.generation != generation:
                    continue  # read, at least in part, in a state where it is not polled
            self._publish_outputs(reader, results)
            st.polls += 1
            if any(r.error is not None for r in results):
                st.errors += 1
            st.last_poll_duration = time.monotonic() - t0
            pause = max(0.0, every - st.last_poll_duration)
            if gate is None:
                await asyncio.sleep(pause)
            else:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(pause):
                        await gate.changed.wait()

    def _check_outputs(self, values: dict[str, Any]) -> list[_Checked]:
        """Validate, encode and compare each value of a read; one that fails does not affect
        the others. O(size) work: large values are processed in the worker thread."""
        results = []
        for name, raw in values.items():
            try:
                results.append(self._check_output(name, raw))
            except Exception as err:
                results.append(_Checked(name, error=f"{type(err).__name__}: {err}"))
        return results

    def _check_output(self, name: str, raw: Any) -> _Checked:
        # Chunked, so the event loop keeps running. A large value is then kept encoded only:
        # no big Python structure for the event loop to free or for the garbage collector
        # to scan.
        param = self.cls.fsm_params[name]
        st = param_state(self.machine, name)
        stale = st.too_large or st.quality != "ok" or st.error is not None
        streamed = param.coerce_pack(raw) if raw is not None else None
        if streamed is not None:  # large list: validated and encoded in chunks
            if len(streamed) > LARGE_VALUE:
                return _Checked(name, None, stale or streamed != st.packed, streamed, True)
            value = unpack_value(streamed)
            return _Checked(name, value, stale or param.changed(st.value, value), streamed)
        value = param.coerce(raw)
        packed = None if value is None else pack_value(value)
        if packed is not None and len(packed) > LARGE_VALUE:
            changed = stale or packed != st.packed
            if value is not raw:
                dispose_value(value)
            return _Checked(name, None, changed, packed, True)
        return _Checked(name, value, stale or param.changed(st.value, value), packed)

    def _publish_outputs(self, reader: Reader, results: list[_Checked]) -> None:
        """Publish the outputs of one read. Never awaits: rules are evaluated by another
        task, so they see all of them updated or none. On the bus they form a group."""
        machine = self.machine
        failures = {
            r.error: None
            for r in results
            if r.error is not None and r.error != param_state(machine, r.param).error
        }
        for text in failures:
            self.log("warning", f"{reader.name} failed: {text}")
        with self._one_group():
            for r in results:
                if r.error is not None:
                    value = param_state(machine, r.param).value  # the last good one
                    publish_param(machine, r.param, value, "error", r.error)
                elif r.changed:
                    publish_param(
                        machine,
                        r.param,
                        r.value,
                        "ok",
                        None,
                        packed=r.packed,
                        changed=True,
                        large=r.large,
                    )

    def set_poll_interval(self, name: str, every: float | None) -> None:
        """Change at runtime how often a parameter is read (expert action).

        The interval is that of the parameter's reader, so it changes for every parameter
        read by the same :func:`~labfsm.reads` method. Raises
        :class:`~labfsm.errors.CommandRejected` for a parameter without a reader.

        Args:
            name: Parameter name.
            every: New period in seconds (``None``: stop polling).
        """
        assert self.machine is not None
        if name not in self.cls.fsm_params:
            raise CommandRejected(f"{self.name} has no parameter {name!r}")
        reader = reader_of(self.cls, name)
        if reader is None:
            raise CommandRejected(f"{self.name}.{name} has no reader: it is not polled")
        reader_state(self.machine, reader.name).every = every
        self.log(
            "info",
            f"poll interval of {name} set to {every} "
            f"(reader {reader.name}: {', '.join(reader.outputs)})",
        )
        self._start_poll(reader)

    # -- control actions ------------------------------------------------------------------

    async def control(self, cmd: CommandMsg) -> Any:
        """Administrative actions: exclude/include, manual, force_state, set_poll, reconnect.

        Args:
            cmd: A command of kind ``"control"``; its event names the action.
        """
        assert self.machine is not None
        action, kw = cmd.event, cmd.kwargs
        if action in ("exclude", "include"):
            child = str(kw["child"])
            children = {
                n
                for rel in self.cls.fsm_relationships.values()
                if rel.kind != "peer"
                for n in rel.names
            }
            if child not in children:
                raise CommandRejected(f"{child} is not a child of {self.name}")
            if action == "exclude":
                self.excluded.add(child)
            else:
                self.excluded.discard(child)
            self.log("info", f"{action}d child {child} (by {cmd.sender or '?'})")
            await self.runtime.ownership.set_parent_link(child, self.name, action == "exclude")
            self.request_evaluate()
            return sorted(self.excluded)
        if action == "manual":
            self.manual = bool(kw.get("on", True))
            self.log(
                "info", f"manual mode {'on' if self.manual else 'off'} (by {cmd.sender or '?'})"
            )
            return self.manual
        if action == "force_state":
            state = str(kw["state"])
            if state not in {s.id for s in self.machine.states_map.values()}:
                raise CommandRejected(f"{self.name} has no state {state!r}")
            old = self.state
            self.machine.current_state_value = _state_value(self.machine, state)
            self._transitions.append(_Transition("<forced>", old, state, cmd.sender))
            self.sync_polling()
            self.log("warning", f"FORCED state {old} -> {state} by {cmd.sender or '?'}")
            self.request_evaluate()
            return state
        if action == "set_poll":
            every = kw.get("every")
            self.set_poll_interval(str(kw["param"]), None if every is None else float(every))
            return every
        if action == "reconnect":
            hook = getattr(self.machine, "reconnect", None)
            if hook is None:
                raise CommandRejected(f"{self.name} has no reconnect() hook")
            self.log("warning", f"driver reconnect requested by {cmd.sender or '?'}")
            await self._call(hook)
            return True
        raise CommandRejected(f"unknown control action {action!r}")


LARGE = 65536
"""Rough size (bytes or elements) above which a value's processing leaves the event loop."""


def looks_large(value: Any) -> bool:
    """Cheap guess whether ``value`` is big enough to validate/encode off the event loop.

    Args:
        value: Any value.
    """
    if isinstance(value, bytes | bytearray | str):
        return len(value) > LARGE
    nbytes = getattr(value, "nbytes", None)  # numpy arrays
    if isinstance(nbytes, int):
        return nbytes > LARGE
    if isinstance(value, list | tuple | dict):
        n = len(value)
        if n > LARGE // 16:
            return True
        if n:
            first = next(iter(value.values() if isinstance(value, dict) else value))
            if isinstance(first, list | tuple | dict | bytes | str):
                return n * max(len(first), 1) > LARGE // 16
    return False


def short_repr(value: Any, limit: int = 80) -> str:
    """``repr`` for logs, abbreviated for large values.

    Args:
        value: Any value.
        limit: Most characters kept.
    """
    if isinstance(value, list | tuple) and len(value) > 8:
        inner = value[0]
        shape = f"{len(value)}x{len(inner)}" if isinstance(inner, list | tuple) else str(len(value))
        return f"<{type(value).__name__} {shape}>"
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _error_type(err: Exception) -> str:
    """The ``error_type`` of a command's reply: what the caller's proxy raises."""
    known = (ArgumentRejected, NotOwner, SettingRejected)
    if isinstance(err, CommandRejected) and not isinstance(err, known):
        return "CommandRejected"
    return type(err).__name__


def _describe(cmd: CommandMsg) -> str:
    """Human-readable form of a command, for logs."""
    if cmd.kind == "set":
        return f"set {cmd.kwargs.get('param')}={short_repr(cmd.kwargs.get('value'), 40)}"
    if cmd.kind == "control":
        return f"{cmd.event} {short_repr(cmd.kwargs, 60)}" if cmd.kwargs else cmd.event
    return f"event {cmd.event!r}"


def _state_value(machine: DistributedStateMachine, state_id: str) -> Any:
    for value, st in machine.states_map.items():
        if st.id == state_id:
            return value
    raise KeyError(state_id)


def _param_meta(cls: type[DistributedStateMachine], param: Param[Any]) -> ParamMeta:
    """Static description of a parameter, with the reader that feeds it."""
    meta = param.meta()
    reader = reader_of(cls, param.name)
    if reader is not None:
        meta.reader, meta.every = reader.name, reader.every
        meta.polled_in = None if reader.polled_in is None else list(reader.polled_in)
    return meta


def build_meta(
    name: str, machine: DistributedStateMachine | type[DistributedStateMachine]
) -> MachineMeta:
    """Static description of a machine (instance or class).

    Args:
        name: Full machine name.
        machine: The machine, or its class.
    """
    cls = machine if isinstance(machine, type) else type(machine)
    domain = name.split("::", 1)[0]
    transitions: list[tuple[str, str, str]] = []
    for state in cls.states_map.values():
        for tr in state.transitions:
            for ev in tr.events:
                for target in tr.targets:
                    transitions.append((state.id, str(ev), target.id))
    panel = None
    panel_cls = getattr(cls, "Panel", None)
    if panel_cls is not None:
        from .ui.panels import serialise_panel

        panel = serialise_panel(panel_cls)
    return MachineMeta(
        name=name,
        domain=domain,
        cls=f"{cls.__module__}.{cls.__qualname__}",
        states=[s.id for s in cls.states_map.values()],
        initial=cls.initial_state.id if cls.initial_state is not None else None,
        final_states=[s.id for s in cls.final_states],
        events=list(dict.fromkeys(ev for _, ev, _ in transitions)),
        transitions=transitions,
        event_args={e: sig.meta() for e, sig in cls.fsm_event_args.items() if sig.args},
        automatic=list(dict.fromkeys(r.event for r in cls.fsm_rules)),
        interrupting=sorted(cls.fsm_interrupting),
        children=[
            n for rel in cls.fsm_relationships.values() if rel.kind != "peer" for n in rel.names
        ],
        peers=[
            n for rel in cls.fsm_relationships.values() if rel.kind == "peer" for n in rel.names
        ],
        params=[_param_meta(cls, p) for p in cls.fsm_params.values()],
        panel=panel,
    )


ParamCallback = Callable[[ParameterChange], "Awaitable[None] | None"]
StateCallback = Callable[[StateMsg], "Awaitable[None] | None"]


@dataclass
class _Hooks:
    params: list[ParamCallback] = field(default_factory=list)
    states: list[StateCallback] = field(default_factory=list)


class DomainRuntime:
    """Hosts the machines of one or more domains on one transport connection."""

    def __init__(
        self,
        transport: Transport,
        machines: Iterable[MachineSpec | type[DistributedStateMachine]],
        *,
        hb_interval: float = 1.0,
        own_transport: bool = True,
        debug: bool = False,
        lease_ttl: float = 10.0,
        shutdown_timeout: float = 10.0,
    ) -> None:
        """
        Args:
            transport: The bus connection.
            machines: Machines to host: classes (default instance) or :func:`~labfsm.instance`
                specs.
            hb_interval: Heartbeat period in seconds; peers declare the domain DEAD after 3 missed.
            own_transport: Close ``transport`` when the runtime stops.
            debug: Run an event-loop lag watchdog.
            lease_ttl: Seconds an ownership lease lives without renewal.
            shutdown_timeout: Seconds a graceful :meth:`stop` allows the machines to shut down.
        """
        from .ownership import Ownership

        self.transport = transport
        self.specs = [as_spec(m) for m in machines]
        self.hb_interval = hb_interval
        self.own_transport = own_transport
        self.debug = debug
        self.shutdown_timeout = shutdown_timeout
        self.epoch = new_id()[:12]
        self.hostname = socket.gethostname()
        self.directory = Directory(transport, hb_interval)
        self.ownership = Ownership(transport, lease_ttl=lease_ttl)
        self.ownership.on_change = self._ownership_changed
        self.hosts: dict[str, MachineHost] = {}
        self.hooks = _Hooks()
        self._tasks: list[asyncio.Task[None]] = []
        self.started = False
        names = [s.full_name for s in self.specs]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"duplicate machine names: {sorted(dupes)}")

    @property
    def domains(self) -> list[str]:
        """Domains hosted by this runtime."""
        return sorted({s.domain_name for s in self.specs})

    def on_parameter_change(self, callback: ParamCallback) -> None:
        """Register ``callback(ParameterChange)`` called for every published parameter
        change of every hosted machine (sync or async). Used by exporters.

        Args:
            callback: Called with a :class:`ParameterChange`; may be ``async``.
        """
        self.hooks.params.append(callback)

    def on_state_change(self, callback: StateCallback) -> None:
        """Register ``callback(StateMsg)`` for every state publication of hosted machines.

        Args:
            callback: Called with a :class:`~labfsm.messages.StateMsg`; may be ``async``.
        """
        self.hooks.states.append(callback)

    def _run_hook(self, result: Any) -> None:
        if inspect.isawaitable(result):
            task: asyncio.Task[Any] = asyncio.ensure_future(result)
            self._tasks.append(task)
            task.add_done_callback(lambda t: self._tasks.remove(t) if t in self._tasks else None)

    def _param_changed(
        self, host: MachineHost, name: str, value: Any, quality: str, ts: float
    ) -> None:
        if not self.hooks.params:
            return
        change = ParameterChange(
            host.name, name, value, quality, ts, host.cls.fsm_params[name].unit
        )
        for cb in self.hooks.params:
            try:
                self._run_hook(cb(change))
            except Exception:
                log.exception("on_parameter_change callback failed")

    def _state_changed(self, host: MachineHost, msg: StateMsg) -> None:
        for cb in self.hooks.states:
            try:
                self._run_hook(cb(msg))
            except Exception:
                log.exception("on_state_change callback failed")

    def _ownership_changed(self, names: set[str] | None) -> None:
        for host in self.hosts.values():
            if names is None or host.name in names:
                host.republish()

    def announce_parent(self, child: str, parent: str) -> None:
        """Record that ``parent`` (hosted here) is ``child``'s parent.

        Args:
            child: Full name of the child.
            parent: Full name of the parent.
        """
        task = asyncio.get_running_loop().create_task(
            self.ownership.set_parent_link(child, parent, False)
        )
        self._tasks.append(task)
        task.add_done_callback(lambda t: self._tasks.remove(t) if t in self._tasks else None)

    async def start(self, connect: bool = True) -> None:
        """Connect, construct and start every hosted machine, start heartbeats.

        With ``connect=False`` the hosted machines do not track their relationships yet;
        call :meth:`connect_relationships` once every runtime of a local tree is up.

        Args:
            connect: Start tracking the relationships at once.
        """
        if self.started:
            return
        await self.transport.connect()
        self.transport.add_connection_listener(self._on_connection)
        await self.directory.start()
        await self.ownership.start()
        for spec in self.specs:
            host = MachineHost(self, spec)
            await host.construct()
            self.hosts[host.name] = host
        for host in self.hosts.values():
            await host.start()
        await self._heartbeat_once()
        loop = asyncio.get_running_loop()
        self._tasks.append(loop.create_task(self._heartbeat_loop(), name="fsm-heartbeat"))
        if self.debug:
            self._tasks.append(loop.create_task(self._lag_watchdog(), name="fsm-lag-watchdog"))
        self.started = True
        if connect:
            self.connect_relationships()
        log.info("runtime %s started: %s", self.epoch, ", ".join(self.hosts))

    def connect_relationships(self) -> None:
        """Start tracking every hosted machine's children and peers."""
        for host in self.hosts.values():
            host.connect_relationships()

    async def stop(self, *, graceful: bool = True) -> None:
        """Stop hosting (heartbeats stop, so peers will see these machines as DEAD).

        With ``graceful`` (the default: Ctrl+C, ``SIGTERM``, closing a tree) every hosted
        machine first stops serving commands, has its running command interrupted and its
        ``fsm_shutdown()`` hook called, within ``shutdown_timeout`` seconds in all.
        ``graceful=False`` stops at once, like a crash (``Tree.kill``).

        Args:
            graceful: Shut the machines down first (see above).
        """
        if graceful and self.started:
            await asyncio.gather(
                *(host.shut_down(self.shutdown_timeout) for host in self.hosts.values())
            )
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        for host in self.hosts.values():
            await host.stop()
        await self.directory.close()
        await self.ownership.close()
        if self.own_transport:
            await self.transport.close()
        self.started = False
        log.info("runtime %s stopped", self.epoch)

    async def _on_connection(self, connected: bool) -> None:
        if not connected:
            log.warning("runtime %s lost the bus; hosted machines keep running", self.epoch)
            return
        log.info("runtime %s reconnected: announcing and republishing", self.epoch)
        await self._heartbeat_once()
        for host in self.hosts.values():
            if host.started:
                host.force_republish()

    async def _heartbeat_once(self) -> None:
        for domain in self.domains:
            hb = Heartbeat(
                domain=domain,
                machines=[h.name for h in self.hosts.values() if h.domain == domain],
                interval=self.hb_interval,
                epoch=self.epoch,
                host=self.hostname,
            )
            with contextlib.suppress(TransportError):
                await self.transport.publish(f"fsm.{domain}._hb", encode(hb))

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.hb_interval)
            await self._heartbeat_once()

    async def _lag_watchdog(self, period: float = 0.1, threshold: float = 0.1) -> None:
        loop = asyncio.get_running_loop()
        while True:
            t0 = loop.time()
            await asyncio.sleep(period)
            lag = loop.time() - t0 - period
            if lag > threshold:
                log.warning("event loop lag %.0f ms (something blocked the loop)", lag * 1000)

    def host(self, name: str) -> MachineHost:
        """The host of machine ``name``.

        Args:
            name: Full machine name.
        """
        return self.hosts[name]

    def machine(self, name: str) -> DistributedStateMachine:
        """The hosted machine object ``name`` (local access, e.g. for tests).

        Args:
            name: Full machine name.
        """
        m = self.hosts[name].machine
        assert m is not None
        return m
