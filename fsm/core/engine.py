"""The statechart step function.

``step(definition, state, event)`` is pure: from the active configuration, the
context and one event it returns the next configuration, context and effects.
It does no I/O, reads no clock and never mutates its inputs, so it can be unit
tested without a server and replayed from the log.

Semantics follow SCXML without history states (see DESIGN.md, "Step semantics"):

1. For each active leaf, in document order, search the leaf and then its
   ancestors for the first transition on the event whose guard passes.
2. Drop a selected transition if it would exit a state that an earlier one
   already exits, so at most one transition runs per parallel region.
3. Exit the active states below each transition's least common compound
   ancestor, innermost first; run transition actions in document order; enter
   the target, its ancestors and their initial children, outermost first.
4. Entering a final state raises ``done.state.<parent>``, and also
   ``done.state.<parallel>`` once every region of a parallel state is final.
5. Internal events run to completion before the step returns.

Entering a state with ``after`` clauses starts its timers; exiting it cancels
them. A timer event whose timer is no longer active is stale and is ignored.
"""

from __future__ import annotations

import copy
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .definition import DONE_PREFIX, ROOT, Hook, MachineDefinition, StateKind, Transition
from .effects import ENGINE_ONLY_EFFECTS, CancelTimer, Effect, StartTimer

#: Name of the event that creates an instance and enters its initial states.
START_EVENT = "fsm.start"

#: Upper bound on microsteps in one step, to stop machines that loop on internal events.
DEFAULT_MAX_MICROSTEPS = 100


@dataclass(frozen=True)
class Event:
    """A named input to one instance. ``ts`` is seconds since the epoch."""

    name: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    instance_id: str = ""
    idempotency_key: str | None = None
    ts: float = 0.0
    #: Set by the timer service on events that a timer fired.
    timer_id: str | None = None


@dataclass(frozen=True)
class ActiveTimer:
    timer_id: str
    state: str
    event: str
    due_at: float


@dataclass(frozen=True)
class InstanceState:
    """What the engine needs to know about one instance between steps."""

    configuration: frozenset[str]
    context: Mapping[str, Any]
    revision: int = 0
    timers: tuple[ActiveTimer, ...] = ()


class Status(StrEnum):
    COMMITTED = "committed"
    IGNORED = "ignored"
    REJECTED = "rejected"


class Reason(StrEnum):
    NO_TRANSITION = "no_transition"  # no active state handles the event
    GUARDS_FAILED = "guards_failed"  # transitions exist but every guard returned false
    HOOK_ERROR = "hook_error"  # a guard or action raised or returned something invalid
    CONTEXT_INVALID = "context_invalid"  # the resulting context failed validation
    STALE_TIMER = "stale_timer"  # a timer fired after its state was exited
    TOO_MANY_MICROSTEPS = "too_many_microsteps"  # internal events did not settle
    INVALID_CONFIGURATION = "invalid_configuration"  # a migration produced impossible states


@dataclass(frozen=True)
class Microstep:
    """One set of transitions taken together, recorded for the log."""

    event: str
    transitions: tuple[tuple[str, str | None], ...]  # (source, target)
    exited: tuple[str, ...]  # in exit order
    entered: tuple[str, ...]  # in entry order


@dataclass(frozen=True)
class StepResult:
    status: Status
    #: The new state if committed; otherwise the input state, unchanged.
    state: InstanceState
    effects: tuple[Effect, ...] = ()
    microsteps: tuple[Microstep, ...] = ()
    reason: Reason | None = None
    detail: str | None = None

    @property
    def committed(self) -> bool:
        return self.status is Status.COMMITTED


def start(
    definition: MachineDefinition,
    event: Event,
    context: Mapping[str, Any] | None = None,
    *,
    max_microsteps: int = DEFAULT_MAX_MICROSTEPS,
) -> StepResult:
    """Create an instance: enter the initial configuration with ``context`` (or the default)."""
    initial_context = definition.initial_context if context is None else context
    empty = InstanceState(frozenset(), initial_context, revision=0)
    return _Macrostep(definition, empty, event, max_microsteps).run_start()


def step(
    definition: MachineDefinition,
    state: InstanceState,
    event: Event,
    *,
    max_microsteps: int = DEFAULT_MAX_MICROSTEPS,
) -> StepResult:
    """Process one external event to completion."""
    return _Macrostep(definition, state, event, max_microsteps).run_event()


def complete_configuration(definition: MachineDefinition, states: Iterable[str]) -> frozenset[str]:
    """The full configuration implied by ``states``: their ancestors, plus default entry
    wherever a compound state has no active child or a parallel state lacks a region.

    Raises ``ValueError`` for unknown states or a compound state with two active children.
    """
    active: set[str] = set()
    for name in states:
        if name == ROOT or name not in definition.states:
            raise ValueError(f"unknown state {name!r}")
        active.add(name)
        active.update(a for a in definition.states[name].ancestors if a != ROOT)
    pending = [ROOT, *active]
    while pending:
        node = definition.states[pending.pop()]
        if node.kind is StateKind.COMPOUND:
            children = [c for c in node.children if c in active]
            if len(children) > 1:
                where = "the machine" if node.name == ROOT else repr(node.name)
                raise ValueError(f"{where} would have several active children: {', '.join(sorted(children))}")
            if not children:
                assert node.initial is not None
                pending.extend(_default_entry(definition, node.initial, active))
        elif node.kind is StateKind.PARALLEL:
            for region in node.children:
                if region not in active:
                    pending.extend(_default_entry(definition, region, active))
    return frozenset(active)


def _default_entry(definition: MachineDefinition, name: str, active: set[str]) -> list[str]:
    added = [name]
    active.add(name)
    node = definition.states[name]
    if node.kind is StateKind.COMPOUND:
        assert node.initial is not None
        added += _default_entry(definition, node.initial, active)
    elif node.kind is StateKind.PARALLEL:
        for region in node.children:
            added += _default_entry(definition, region, active)
    return added


def migrate_state(
    definition: MachineDefinition,
    state: InstanceState,
    configuration: Iterable[str],
    context: Mapping[str, Any],
    event: Event,
) -> StepResult:
    """Move an instance onto ``definition`` with the configuration and context a migration hook chose.

    Timers whose state is still active and still declares their event keep
    running; the others are cancelled. Active states with ``after`` clauses that
    have no running timer for an event start one, as if just entered.
    """
    try:
        config = complete_configuration(definition, configuration)
    except ValueError as exc:
        return StepResult(Status.REJECTED, state, reason=Reason.INVALID_CONFIGURATION, detail=str(exc))
    ctx = copy.deepcopy(dict(context))
    if definition.validate_context is not None:
        try:
            definition.validate_context(ctx)
        except Exception as exc:  # noqa: BLE001
            return StepResult(Status.REJECTED, state, reason=Reason.CONTEXT_INVALID, detail=f"{type(exc).__name__}: {exc}")

    revision = state.revision + 1
    effects: list[Effect] = []
    kept: list[ActiveTimer] = []
    for timer in state.timers:
        node = definition.states.get(timer.state)
        if timer.state in config and node is not None and any(a.event == timer.event for a in node.after):
            kept.append(timer)
        else:
            effects.append(CancelTimer(timer.timer_id, event.instance_id))
    started: list[ActiveTimer] = []
    seq = 0
    for name in sorted(config, key=lambda s: definition.states[s].order):
        for after in definition.states[name].after:
            if any(t.state == name and t.event == after.event for t in kept):
                continue
            seq += 1
            timer_id = f"{event.instance_id}:{name}:{after.label}:{revision}.{seq}"
            timer = ActiveTimer(timer_id, name, after.event, event.ts + after.delay)
            started.append(timer)
            effects.append(StartTimer(timer_id, event.instance_id, after.event, timer.due_at, name))
    new_state = InstanceState(config, ctx, revision, tuple(kept + started))
    return StepResult(Status.COMMITTED, new_state, tuple(effects))


def allowed_events(definition: MachineDefinition, configuration: Iterable[str]) -> frozenset[str]:
    """Event names some active state handles, ignoring guards and internal events."""
    names = {
        t.event
        for s in configuration
        for t in definition.states[s].transitions
        if not t.event.startswith(DONE_PREFIX)
    }
    return frozenset(names)


class _Abort(Exception):
    def __init__(self, reason: Reason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


class _Macrostep:
    """Working state of one call to ``start`` or ``step``; discarded afterwards."""

    def __init__(
        self, definition: MachineDefinition, state: InstanceState, event: Event, max_microsteps: int
    ) -> None:
        self.d = definition
        self.states = definition.states
        self.original = state
        self.event = event
        self.max_microsteps = max_microsteps
        self.revision = state.revision + 1
        # Deep copy, so actions that mutate the context in place cannot touch the input.
        self.ctx: Mapping[str, Any] = copy.deepcopy(dict(state.context))
        self.config: set[str] = set(state.configuration)
        self.timers: dict[str, ActiveTimer] = {t.timer_id: t for t in state.timers}
        self.started_timers: set[str] = set()
        self.timer_seq = 0
        self.effects: list[Effect] = []
        self.microsteps: list[Microstep] = []
        self.internal: deque[Event] = deque()

    # Entry points ----------------------------------------------------------------

    def run_start(self) -> StepResult:
        try:
            entered: set[str] = set()
            self._add_descendants(self.d.initial, entered)
            entry_order = self._enter(entered, self.event)
            self.microsteps.append(Microstep(self.event.name, (), (), entry_order))
            self._drain_internal()
            return self._commit()
        except _Abort as abort:
            return self._reject(abort.reason, abort.detail)

    def run_event(self) -> StepResult:
        event = self.event
        try:
            if event.timer_id is not None:
                if event.timer_id not in self.timers:
                    return self._result(Status.IGNORED, Reason.STALE_TIMER, f"timer {event.timer_id!r} is not active")
                del self.timers[event.timer_id]  # it fired; it no longer needs cancelling
            transitions, name_matched = self._select(event)
            if not transitions:
                reason = Reason.GUARDS_FAILED if name_matched else Reason.NO_TRANSITION
                detail = (
                    f"every guard on {event.name!r} returned false"
                    if name_matched
                    else f"no active state handles {event.name!r}"
                )
                status = Status.IGNORED if self.d.on_unhandled == "ignore" else Status.REJECTED
                return self._result(status, reason, detail)
            self._microstep(event, transitions)
            self._drain_internal()
            return self._commit()
        except _Abort as abort:
            return self._reject(abort.reason, abort.detail)

    # Results ------------------------------------------------------------------------

    def _result(self, status: Status, reason: Reason, detail: str) -> StepResult:
        return StepResult(status, self.original, reason=reason, detail=detail)

    def _reject(self, reason: Reason, detail: str) -> StepResult:
        return self._result(Status.REJECTED, reason, detail)

    def _commit(self) -> StepResult:
        if self.d.validate_context is not None:
            try:
                self.d.validate_context(self.ctx)
            except Exception as exc:  # noqa: BLE001 - any validator failure rejects the event
                raise _Abort(Reason.CONTEXT_INVALID, f"{type(exc).__name__}: {exc}") from exc
        new_state = InstanceState(
            configuration=frozenset(self.config),
            context=self.ctx,
            revision=self.revision,
            timers=tuple(self.timers.values()),
        )
        return StepResult(Status.COMMITTED, new_state, tuple(self.effects), tuple(self.microsteps))

    # Selection ----------------------------------------------------------------------

    def _select(self, event: Event) -> tuple[list[Transition], bool]:
        """Enabled transitions for ``event``, after conflict resolution.

        Also returns whether any active state has a transition on the event
        name at all, to tell "no transition" from "every guard failed".
        """
        leaves = sorted(
            (s for s in self.config if self.states[s].is_atomic), key=lambda s: self.states[s].order
        )
        guard_results: dict[int, bool] = {}
        name_matched = False
        selected: list[Transition] = []
        for leaf in leaves:
            found = None
            for name in (leaf, *self.states[leaf].ancestors[:-1]):  # leaf up to, not including, ROOT
                for t in self.states[name].transitions:
                    if t.event != event.name:
                        continue
                    name_matched = True
                    if t.order not in guard_results:
                        guard_results[t.order] = t.guard is None or self._guard(t, event)
                    if guard_results[t.order]:
                        found = t
                        break
                if found is not None:
                    break
            if found is not None and found not in selected:
                selected.append(found)

        kept: list[Transition] = []
        exiting: set[str] = set()
        for t in selected:
            exits = self._exit_set(t)
            if exits & exiting:
                continue  # a transition found earlier already exits one of these states
            kept.append(t)
            exiting |= exits
        return kept, name_matched

    def _domain(self, t: Transition) -> str | None:
        """Least compound state that is a proper ancestor of both source and target."""
        if t.target is None:
            return None
        target_ancestors = self.states[t.target].ancestors
        for anc in self.states[t.source].ancestors:
            if self.states[anc].kind is StateKind.COMPOUND and anc in target_ancestors:
                return anc
        return ROOT  # unreachable: ROOT is compound and an ancestor of every state

    def _exit_set(self, t: Transition) -> set[str]:
        domain = self._domain(t)
        if domain is None:
            return set()
        return {s for s in self.config if self.d.is_descendant(s, domain)}

    # Microsteps ----------------------------------------------------------------------

    def _microstep(self, event: Event, transitions: list[Transition]) -> None:
        if len(self.microsteps) >= self.max_microsteps:
            raise _Abort(
                Reason.TOO_MANY_MICROSTEPS,
                f"more than {self.max_microsteps} microsteps; internal events do not settle",
            )
        transitions = sorted(transitions, key=lambda t: t.order)

        exit_set: set[str] = set()
        for t in transitions:
            exit_set |= self._exit_set(t)
        exit_order = sorted(exit_set, key=lambda s: self.states[s].order, reverse=True)
        for s in exit_order:
            for hook in self.states[s].exit:
                self._action(hook, event, f"exit of {s!r}")
            self._cancel_timers(s)
            self.config.discard(s)

        for t in transitions:
            for hook in t.actions:
                self._action(hook, event, f"transition {t.source!r} --{t.event}-->")

        entry_set: set[str] = set()
        for t in transitions:
            if t.target is None:
                continue
            domain = self._domain(t)
            assert domain is not None
            self._add_descendants(t.target, entry_set)
            self._add_ancestors(t.target, domain, entry_set)
        entry_order = self._enter(entry_set, event)

        self.microsteps.append(
            Microstep(
                event=event.name,
                transitions=tuple((t.source, t.target) for t in transitions),
                exited=tuple(exit_order),
                entered=entry_order,
            )
        )

    def _drain_internal(self) -> None:
        while self.internal:
            event = self.internal.popleft()
            transitions, _ = self._select(event)
            if transitions:
                self._microstep(event, transitions)
            # An internal event nobody handles is dropped, as in SCXML.

    def _add_descendants(self, name: str, entry_set: set[str]) -> None:
        """Add ``name`` and its default descendants down to the leaves."""
        entry_set.add(name)
        node = self.states[name]
        if node.kind is StateKind.COMPOUND:
            assert node.initial is not None
            self._add_descendants(node.initial, entry_set)
        elif node.kind is StateKind.PARALLEL:
            for region in node.children:
                if not self._covers(entry_set, region):
                    self._add_descendants(region, entry_set)

    def _add_ancestors(self, name: str, domain: str, entry_set: set[str]) -> None:
        """Add the ancestors of ``name`` below ``domain``, and every region of parallel ones."""
        for anc in self.states[name].ancestors:
            if anc == domain:
                return
            entry_set.add(anc)
            if self.states[anc].kind is StateKind.PARALLEL:
                for region in self.states[anc].children:
                    if not self._covers(entry_set, region):
                        self._add_descendants(region, entry_set)

    def _covers(self, entry_set: set[str], region: str) -> bool:
        return any(s == region or self.d.is_descendant(s, region) for s in entry_set)

    def _enter(self, entry_set: set[str], event: Event) -> tuple[str, ...]:
        entry_order = tuple(sorted(entry_set, key=lambda s: self.states[s].order))
        for s in entry_order:
            node = self.states[s]
            self.config.add(s)
            for hook in node.entry:
                self._action(hook, event, f"entry of {s!r}")
            for timer in node.after:
                self._start_timer(s, timer.event, timer.label, timer.delay)
            if node.kind is StateKind.FINAL:
                self._raise_done(node.parent)
        return entry_order

    def _raise_done(self, parent: str | None) -> None:
        if parent is None or parent == ROOT:
            return  # a top-level final state: the machine is done
        self._raise_internal(DONE_PREFIX + parent)
        grandparent = self.states[parent].parent
        if grandparent is not None and self.states[grandparent].kind is StateKind.PARALLEL:
            if all(self._in_final(region) for region in self.states[grandparent].children):
                self._raise_internal(DONE_PREFIX + grandparent)

    def _in_final(self, compound: str) -> bool:
        return any(
            child in self.config and self.states[child].kind is StateKind.FINAL
            for child in self.states[compound].children
        )

    def _raise_internal(self, name: str) -> None:
        self.internal.append(
            Event(name=name, instance_id=self.event.instance_id, ts=self.event.ts)
        )

    # Timers ------------------------------------------------------------------------

    def _start_timer(self, state: str, event_name: str, label: str, delay: float) -> None:
        self.timer_seq += 1
        timer_id = f"{self.event.instance_id}:{state}:{label}:{self.revision}.{self.timer_seq}"
        timer = ActiveTimer(timer_id, state, event_name, self.event.ts + delay)
        self.timers[timer_id] = timer
        self.started_timers.add(timer_id)
        self.effects.append(
            StartTimer(timer_id, self.event.instance_id, event_name, timer.due_at, state)
        )

    def _cancel_timers(self, state: str) -> None:
        for timer_id in [tid for tid, t in self.timers.items() if t.state == state]:
            del self.timers[timer_id]
            if timer_id in self.started_timers:
                # Started earlier in this same step: drop the start instead of cancelling.
                self.started_timers.discard(timer_id)
                self.effects = [
                    e for e in self.effects if not (isinstance(e, StartTimer) and e.timer_id == timer_id)
                ]
            else:
                self.effects.append(CancelTimer(timer_id, self.event.instance_id))

    # Hooks -------------------------------------------------------------------------

    def _guard(self, t: Transition, event: Event) -> bool:
        assert t.guard is not None
        try:
            return bool(t.guard.fn(self.ctx, event))
        except Exception as exc:  # noqa: BLE001 - a failing hook rejects the event
            raise _Abort(Reason.HOOK_ERROR, _hook_failure("guard", t.guard, f"transition {t.source!r} --{t.event}-->", exc)) from exc

    def _action(self, hook: Hook, event: Event, where: str) -> None:
        try:
            result = hook.fn(self.ctx, event)
        except Exception as exc:  # noqa: BLE001 - a failing hook rejects the event
            raise _Abort(Reason.HOOK_ERROR, _hook_failure("action", hook, where, exc)) from exc
        if not (isinstance(result, tuple) and len(result) == 2):
            raise _Abort(
                Reason.HOOK_ERROR,
                f"action {hook.name!r} ({where}) must return (context, effects), got {result!r}",
            )
        new_ctx, effects = result
        if not isinstance(new_ctx, Mapping):
            raise _Abort(Reason.HOOK_ERROR, f"action {hook.name!r} ({where}) returned a non-mapping context")
        try:
            effects = list(effects)
        except TypeError:
            raise _Abort(Reason.HOOK_ERROR, f"action {hook.name!r} ({where}) returned non-iterable effects") from None
        for effect in effects:
            if not isinstance(effect, Effect):
                raise _Abort(Reason.HOOK_ERROR, f"action {hook.name!r} ({where}) returned {effect!r}, not an Effect")
            if isinstance(effect, ENGINE_ONLY_EFFECTS):
                raise _Abort(
                    Reason.HOOK_ERROR,
                    f"action {hook.name!r} ({where}) returned {type(effect).__name__}; "
                    "timers are declared with 'after' on a state",
                )
        self.ctx = new_ctx if isinstance(new_ctx, dict) else dict(new_ctx)
        self.effects.extend(effects)


def _hook_failure(kind: str, hook: Hook, where: str, exc: Exception) -> str:
    return f"{kind} {hook.name!r} ({where}) raised {type(exc).__name__}: {exc}"
