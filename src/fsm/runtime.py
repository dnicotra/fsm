"""The domain runtime: hosts machines, polls parameters, serves commands and snapshots,
publishes heartbeats, and runs blocking driver calls in worker threads.

Each hosted machine has a :class:`MachineHost` with:

* a FIFO job queue processed by a single task, so commands to one machine run strictly in
  order and never interleave with rule evaluation;
* an outbox that publishes state and parameter messages in sequence order;
* a single worker thread for its blocking calls (one instrument, one thread), so a slow
  driver never stalls the event loop or other machines.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import functools
import inspect
import logging
import socket
import time
from collections.abc import Awaitable, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from .errors import (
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
)
from .messages import (
    LARGE_VALUE,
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
    dispose_value,
    encode,
    new_id,
    pack_value,
    unpack_value,
)
from .params import Setting, param_state
from .proxies import Directory, RemoteMachine, rpc_subject, split_name, subject_base
from .rules import Rule, RuleEngine

if TYPE_CHECKING:
    from .ownership import Ownership
    from .transport.base import Subscription, Transport

__all__ = ["DomainRuntime", "MachineHost", "ParameterChange"]

log = logging.getLogger("fsm.runtime")

R = TypeVar("R")


@dataclass(frozen=True)
class ParameterChange:
    """Passed to ``on_parameter_change`` callbacks (see :mod:`fsm.exporters`)."""

    machine: str
    param: str
    value: Any
    quality: str
    ts: float
    unit: str | None = None


@dataclass
class _Job:
    kind: Literal["cmd", "eval", "flush"]
    cmd: CommandMsg | None = None
    future: asyncio.Future[CommandReply] | None = None


@dataclass
class LogRecord:
    """One entry of a host's local log (shown in the local expert view)."""

    ts: float
    level: str
    message: str


@dataclass
class _Transition:
    event: str
    source: str
    target: str


class _TransitionListener:
    """Library listener recording every transition of the hosted machine."""

    def __init__(self, host: MachineHost) -> None:
        self.host = host

    def after_transition(self, event: Any, source: Any, target: Any) -> None:
        self.host._record_transition(str(event), source.id, target.id)


class MachineHost:
    """Hosts one machine instance inside a :class:`DomainRuntime`."""

    def __init__(self, runtime: DomainRuntime, spec: MachineSpec) -> None:
        self.runtime = runtime
        self.spec = spec
        self.name = spec.full_name
        self.domain, self.short = split_name(self.name)
        self.cls = spec.cls
        self.machine: DistributedStateMachine | None = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"fsm-{self.short}")
        self.seq = 0
        self.excluded: set[str] = set()
        self.manual = False
        self.rules = RuleEngine(self.cls.fsm_rules)
        self.last_rule_error: str | None = None
        self.rule_errors: list[str] = []
        self.local_log: collections.deque[LogRecord] = collections.deque(maxlen=500)
        self._queue: asyncio.Queue[_Job] = asyncio.Queue()
        self._eval_pending = False
        self._flush_pending = False
        self._in_job = False
        self.rules_halted = False
        self._transitions: list[_Transition] = []
        self._outbox: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []
        self._poll_tasks: dict[str, asyncio.Task[None]] = {}
        self._subs: list[Subscription] = []
        self._related: list[RemoteMachine] = []
        self._last_published: tuple[Any, ...] | None = None
        self._meta: MachineMeta | None = None
        self.started = False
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
        for name in self.cls.fsm_params:
            self._start_poll(name)
        self.started = True
        self.log("info", f"started in state {self.machine.state_name}")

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

    async def stop(self) -> None:
        """Stop everything this host runs (the machine object is dropped)."""
        self.started = False
        for remote in self._related:
            remote.remove_listener(self._on_related_change)
        for sub in self._subs:
            with contextlib.suppress(TransportError):
                await sub.unsubscribe()
        self._subs.clear()
        tasks = self._tasks + list(self._poll_tasks.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        self._poll_tasks.clear()
        self.executor.shutdown(wait=False, cancel_futures=True)

    # -- helpers ------------------------------------------------------------------------

    def log(self, level: str, message: str) -> None:
        """Log to ``fsm.runtime`` and to the local expert log."""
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
        """Run ``fn`` on this host's event loop."""
        assert self.loop is not None
        self.loop.call_soon_threadsafe(fn)

    @property
    def max_payload(self) -> int:
        """Largest message the bus accepts."""
        return self.runtime.transport.max_payload

    async def run_blocking(self, call: Callable[[], R]) -> R:
        """Run ``call()`` in this machine's worker thread."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, call)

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
        self._transitions.append(_Transition(event, source, target))
        if not self._flush_pending and self.started and not self._in_job:
            self._flush_pending = True
            self._queue.put_nowait(_Job("flush"))

    def _publish_state(self, force: bool = False, sender: str | None = None) -> None:
        assert self.machine is not None
        transitions, self._transitions = self._transitions, []
        key = (self.state, self.effective_owner(), tuple(sorted(self.excluded)), self.manual)
        if not force and not transitions and key == self._last_published:
            return
        self._last_published = key
        last = transitions[-1] if transitions else None
        for tr in transitions:
            self.log(
                "info",
                f"transition {tr.source} -> {tr.target} on {tr.event}"
                + (f" (from {sender})" if sender else ""),
            )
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
        """
        assert self.machine is not None
        st = param_state(self.machine, name)
        if st.packed is None and st.value is not None:
            st.packed = pack_value(st.value)
        packed = st.packed
        quality, error = st.quality, st.error
        limit = self.max_payload
        next_seq = self.seq + 1
        data = encode(self._param_msg(name, packed, quality, error, st.ts, next_seq))
        if len(data) > limit:
            too_large = PayloadTooLarge(len(data), limit, f"value of {name}")
            st.quality, st.error = "error", str(too_large)
            if st.too_large:
                return  # already reported; nothing new to publish
            st.too_large = True
            self.log("warning", f"{name}: {too_large}")
            data = encode(self._param_msg(name, None, "error", st.error, st.ts, next_seq))
            quality = "error"
        elif st.too_large:
            st.too_large = False
            self.log("info", f"{name}: value fits on the bus again")
        self.seq = next_seq
        self._emit(f"{subject_base(self.name)}.param.{name}", data)
        self.runtime._param_changed(self, name, st.value, quality, st.ts)
        self.request_evaluate()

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
            self._queue.put_nowait(_Job("flush"))

    # -- snapshot -----------------------------------------------------------------------

    def param_value(self, name: str) -> ParamValue:
        """Current value of parameter ``name`` as it is shipped (too-large values left out)."""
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
        machine can always be synchronised."""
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
        self._queue.put_nowait(_Job("cmd", cmd, future))  # enqueue before any await: FIFO
        reply = await future
        data = encode(reply)
        if len(data) > self.max_payload:
            self.log("warning", f"reply to {cmd.event!r} too large for the bus; result dropped")
            data = encode(reply.model_copy(update={"result": None}))
        return data

    async def submit(self, cmd: CommandMsg) -> CommandReply:
        """Run a command through the queue without the transport (local UI, tests)."""
        future: asyncio.Future[CommandReply] = asyncio.get_running_loop().create_future()
        self._queue.put_nowait(_Job("cmd", cmd, future))
        return await future

    def request_evaluate(self) -> None:
        """Ask for a rule evaluation (coalesced)."""
        if self.started and self.rules.rules and not self._eval_pending:
            self._eval_pending = True
            self._queue.put_nowait(_Job("eval"))

    def _on_related_change(self, remote: RemoteMachine, kind: str) -> None:
        self.request_evaluate()

    async def _worker(self) -> None:
        while True:
            job = await self._queue.get()
            self._in_job = True
            try:
                if job.kind == "cmd":
                    assert job.cmd is not None and job.future is not None
                    self.rules_halted = False
                    await self._run_command(job.cmd, job.future)
                elif job.kind == "flush":
                    self._flush_pending = False
                    self._publish_state()
                elif job.kind == "eval":
                    self._eval_pending = False
                await self._evaluate()
                self._publish_state()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s: worker job failed", self.name)
                if job.future is not None and not job.future.done():
                    job.future.set_result(
                        CommandReply(
                            id=job.cmd.id if job.cmd else "",
                            ok=False,
                            error_type="InternalError",
                            error_msg="internal error",
                        )
                    )
            finally:
                self._in_job = False

    async def _send_local(self, event: str, **kwargs: Any) -> None:
        assert self.machine is not None
        result = self.machine.send(event, **kwargs)
        if inspect.isawaitable(result):
            await result

    async def _evaluate(self) -> None:
        if not self.rules.rules or self.rules_halted:
            return
        assert self.machine is not None

        async def fire(rule: Rule) -> bool:
            try:
                await self._send_local(rule.event)
            except TransitionNotAllowed:
                return False
            except Exception as err:
                self.log("error", f"automatic {rule.event!r} failed: {type(err).__name__}: {err}")
                return False
            self.log("info", f"rule fired {rule.event!r} ({rule.predicate.describe()})")
            self._publish_state(sender="rule")
            return True

        try:
            await self.rules.run(self.machine, lambda: self.active, fire, self.name)
        except RuleLoopError as err:
            self.rules_halted = True
            self.log("error", "automatic transitions halted until the next command")
            self.last_rule_error = str(err)
            self.rule_errors.append(str(err))
            self.local_log.append(LogRecord(time.time(), "error", str(err)))
            self._publish_state(sender="rule")

    async def _run_command(self, cmd: CommandMsg, future: asyncio.Future[CommandReply]) -> None:
        assert self.machine is not None
        reply: CommandReply
        try:
            if cmd.from_parent and self.manual and cmd.kind != "control":
                self.log("info", f"manual mode: ignoring {cmd.event!r} from parent {cmd.sender}")
                reply = CommandReply(id=cmd.id, ok=True, new_state=self.state, ignored=True)
            else:
                self.ownership.check(self.name, cmd)
                if cmd.kind == "event":
                    self.log("info", f"command {cmd.event!r} from {cmd.sender or '?'}")
                    await self._send_local(cmd.event, **cmd.kwargs)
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
            reply = CommandReply(
                id=cmd.id,
                ok=False,
                new_state=self.state,
                error_type="TransitionNotAllowed",
                error_msg=str(err),
            )
        except CommandRejected as err:
            self.log("warning", f"rejected {_describe(cmd)} from {cmd.sender or '?'}: {err}")
            kind = (
                type(err).__name__
                if isinstance(err, (NotOwner, SettingRejected))
                else "CommandRejected"
            )
            reply = CommandReply(
                id=cmd.id, ok=False, new_state=self.state, error_type=kind, error_msg=str(err)
            )
        except Exception as err:
            self.log("error", f"{_describe(cmd)} failed: {type(err).__name__}: {err}")
            log.debug("traceback", exc_info=True)
            reply = CommandReply(
                id=cmd.id,
                ok=False,
                new_state=self.state,
                error_type=type(err).__name__,
                error_msg=str(err),
            )
        self._publish_state(sender=cmd.sender)
        if not future.done():
            future.set_result(reply)

    # -- parameters -----------------------------------------------------------------------

    async def set_param(self, name: str, value: Any, sender: str = "") -> Any:
        """Validate and write Setting ``name`` (owner side). Returns the accepted value
        (``None`` for a large value, which is not echoed back)."""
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

    def _start_poll(self, name: str) -> None:
        assert self.machine is not None
        old = self._poll_tasks.pop(name, None)
        if old is not None:
            old.cancel()
        if getattr(self.machine, f"read_{name}", None) is None:
            return
        if param_state(self.machine, name).every is None:
            return
        self._poll_tasks[name] = asyncio.get_running_loop().create_task(
            self._poll(name), name=f"fsm-poll-{self.name}.{name}"
        )

    async def _poll(self, name: str) -> None:
        assert self.machine is not None
        machine = self.machine
        param = self.cls.fsm_params[name]
        reader = getattr(machine, f"read_{name}")
        st = param_state(machine, name)
        while True:
            every = st.every
            if every is None:
                return
            t0 = time.monotonic()

            def prepare(raw: Any) -> tuple[Any, bool, bytes | None, bool]:
                # Validation, encoding and change detection: O(size) work, done in the
                # worker thread (chunked, so the event loop keeps running). A large value
                # is then kept encoded only: no big Python structure for the event loop to
                # free or for the garbage collector to scan.
                stale = st.too_large or st.quality != "ok" or st.error is not None
                streamed = param.coerce_pack(raw) if raw is not None else None
                if streamed is not None:  # large list: validated and encoded in chunks
                    if len(streamed) > LARGE_VALUE:
                        return None, stale or streamed != st.packed, streamed, True
                    value = unpack_value(streamed)
                    return value, stale or param.changed(st.value, value), streamed, False
                value = param.coerce(raw)
                packed = None if value is None else pack_value(value)
                if packed is not None and len(packed) > LARGE_VALUE:
                    changed = stale or packed != st.packed
                    if value is not raw:
                        dispose_value(value)
                    return None, changed, packed, True
                return value, stale or param.changed(st.value, value), packed, False

            try:
                if inspect.iscoroutinefunction(reader):
                    raw = await reader()
                    if looks_large(raw):
                        result = await self.run_blocking(functools.partial(prepare, raw))
                    else:
                        result = prepare(raw)
                else:
                    result = await self.run_blocking(lambda: prepare(reader()))
                value, changed, packed, large = result
                if changed:
                    publish_param(
                        machine,
                        name,
                        value,
                        "ok",
                        None,
                        packed=packed,
                        changed=True,
                        large=large,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as err:
                st.errors += 1
                text = f"{type(err).__name__}: {err}"
                if st.error != text:
                    self.log("warning", f"read_{name} failed: {text}")
                publish_param(machine, name, st.value, "error", text)
            st.polls += 1
            st.last_poll_duration = time.monotonic() - t0
            await asyncio.sleep(max(0.0, every - st.last_poll_duration))

    def set_poll_interval(self, name: str, every: float | None) -> None:
        """Change a parameter's poll interval at runtime (expert action)."""
        assert self.machine is not None
        if name not in self.cls.fsm_params:
            raise CommandRejected(f"{self.name} has no parameter {name!r}")
        param_state(self.machine, name).every = every
        self.log("info", f"poll interval of {name} set to {every}")
        self._start_poll(name)

    # -- control actions ------------------------------------------------------------------

    async def control(self, cmd: CommandMsg) -> Any:
        """Administrative actions: exclude/include, manual, force_state, set_poll, reconnect."""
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
            self._transitions.append(_Transition("<forced>", old, state))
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
    """Cheap guess whether ``value`` is big enough to validate/encode off the event loop."""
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
    """``repr`` for logs, abbreviated for large values."""
    if isinstance(value, list | tuple) and len(value) > 8:
        inner = value[0]
        shape = f"{len(value)}x{len(inner)}" if isinstance(inner, list | tuple) else str(len(value))
        return f"<{type(value).__name__} {shape}>"
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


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


def build_meta(
    name: str, machine: DistributedStateMachine | type[DistributedStateMachine]
) -> MachineMeta:
    """Static description of a machine (instance or class)."""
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
        automatic=[r.event for r in cls.fsm_rules],
        children=[
            n for rel in cls.fsm_relationships.values() if rel.kind != "peer" for n in rel.names
        ],
        peers=[
            n for rel in cls.fsm_relationships.values() if rel.kind == "peer" for n in rel.names
        ],
        params=[p.meta() for p in cls.fsm_params.values()],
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
    ) -> None:
        from .ownership import Ownership

        self.transport = transport
        self.specs = [as_spec(m) for m in machines]
        self.hb_interval = hb_interval
        self.own_transport = own_transport
        self.debug = debug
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
        change of every hosted machine (sync or async). Used by exporters."""
        self.hooks.params.append(callback)

    def on_state_change(self, callback: StateCallback) -> None:
        """Register ``callback(StateMsg)`` for every state publication of hosted machines."""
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
        """Record that ``parent`` (hosted here) is ``child``'s parent."""
        task = asyncio.get_running_loop().create_task(
            self.ownership.set_parent_link(child, parent, False)
        )
        self._tasks.append(task)
        task.add_done_callback(lambda t: self._tasks.remove(t) if t in self._tasks else None)

    async def start(self, connect: bool = True) -> None:
        """Connect, construct and start every hosted machine, start heartbeats.

        With ``connect=False`` the hosted machines do not track their relationships yet;
        call :meth:`connect_relationships` once every runtime of a local tree is up.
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

    async def stop(self) -> None:
        """Stop hosting (heartbeats stop, so peers will see these machines as DEAD)."""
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
        """The host of machine ``name``."""
        return self.hosts[name]

    def machine(self, name: str) -> DistributedStateMachine:
        """The hosted machine object ``name`` (local access, e.g. for tests)."""
        m = self.hosts[name].machine
        assert m is not None
        return m
