"""Compiled, immutable machine definitions.

A ``MachineDefinition`` is the state tree of one machine version, with its
transitions, timers and hooks resolved to callables. The engine reads nothing
else. Definitions are built with ``build_definition`` from a tree of
``StateDef`` objects that mirrors the YAML spec; the module loader will turn
parsed specs plus their hooks module into that tree.

``build_definition`` checks the structural rules the engine relies on (names,
targets, initial children, parallel regions, final states) and raises
``DefinitionError`` listing every problem. Whole-machine checks such as
reachability, timer events being handled and hook signatures belong to the
module validator.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal

#: Name of the implicit compound state that holds the top-level states.
ROOT = "#root"

#: Internal event raised when a compound or parallel state completes.
DONE_PREFIX = "done.state."

UnhandledPolicy = Literal["reject", "ignore"]


class DefinitionError(ValueError):
    """A machine definition breaks a structural rule."""

    def __init__(self, machine: str, problems: Sequence[str]) -> None:
        self.machine = machine
        self.problems = tuple(problems)
        lines = "\n".join(f"  - {p}" for p in self.problems)
        super().__init__(f"invalid machine {machine!r}:\n{lines}")


class StateKind(StrEnum):
    ATOMIC = "atomic"
    COMPOUND = "compound"
    PARALLEL = "parallel"
    FINAL = "final"


# Hooks -----------------------------------------------------------------------


def guard(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Mark ``fn(ctx, event) -> bool`` as a guard."""
    fn.__fsm_hook__ = "guard"  # type: ignore[attr-defined]
    return fn


def action(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Mark ``fn(ctx, event) -> (new_ctx, effects)`` as an action."""
    fn.__fsm_hook__ = "action"  # type: ignore[attr-defined]
    return fn


@dataclass(frozen=True)
class Hook:
    """A guard or action with the name it is known by in the spec."""

    name: str
    fn: Callable[..., Any] = field(compare=False)

    @classmethod
    def of(cls, value: Hook | Callable[..., Any]) -> Hook:
        if isinstance(value, Hook):
            return value
        if not callable(value):
            raise TypeError(f"hook must be callable, got {value!r}")
        return cls(getattr(value, "__name__", repr(value)), value)


# Compiled form -----------------------------------------------------------------


@dataclass(frozen=True)
class AfterTimer:
    """A durable timer started on entry to a state: after ``delay`` seconds, send ``event``."""

    delay: float
    event: str
    label: str


@dataclass(frozen=True)
class Transition:
    source: str
    event: str
    target: str | None  # None: targetless, runs actions without exiting anything
    guard: Hook | None
    actions: tuple[Hook, ...]
    order: int  # document order across the whole machine


@dataclass(frozen=True)
class StateNode:
    name: str
    kind: StateKind
    parent: str | None  # None only for ROOT
    ancestors: tuple[str, ...]  # parent first, ending with ROOT
    children: tuple[str, ...]
    initial: str | None
    entry: tuple[Hook, ...]
    exit: tuple[Hook, ...]
    transitions: tuple[Transition, ...]
    after: tuple[AfterTimer, ...]
    order: int  # document order (pre-order); ROOT is 0

    @property
    def is_atomic(self) -> bool:
        """True for leaves: atomic and final states."""
        return self.kind in (StateKind.ATOMIC, StateKind.FINAL)


@dataclass(frozen=True)
class MachineDefinition:
    type: str
    version: int
    states: Mapping[str, StateNode]  # every state, plus ROOT
    on_unhandled: UnhandledPolicy = "reject"
    initial_context: Mapping[str, Any] = field(default_factory=dict)
    #: Raises if a context is invalid; built from the JSON Schema by the loader.
    validate_context: Callable[[Mapping[str, Any]], None] | None = field(default=None, compare=False)
    #: ``migrate_from_<n>(configuration, ctx) -> (configuration, ctx)`` hooks, keyed by n.
    migrations: Mapping[int, Callable[..., Any]] = field(default_factory=dict, compare=False)

    @property
    def root(self) -> StateNode:
        return self.states[ROOT]

    @property
    def initial(self) -> str:
        assert self.root.initial is not None
        return self.root.initial

    def is_descendant(self, state: str, ancestor: str) -> bool:
        """True if ``state`` is strictly inside ``ancestor``."""
        return ancestor in self.states[state].ancestors

    def in_final_state(self, configuration: frozenset[str]) -> bool:
        """True once a top-level final state is active: the machine is done."""
        return any(
            self.states[s].kind is StateKind.FINAL and self.states[s].parent == ROOT
            for s in configuration
        )


# Builder -------------------------------------------------------------------------


@dataclass(frozen=True)
class TransitionDef:
    """One transition as written in a spec; ``to=None`` makes it targetless."""

    to: str | None = None
    guard: Hook | Callable[..., Any] | None = None
    actions: Sequence[Hook | Callable[..., Any]] = ()


TransitionSpec = str | TransitionDef | Sequence[TransitionDef]


@dataclass(frozen=True)
class StateDef:
    """One state as written in a spec, mirroring the YAML keys.

    A state with ``states`` is compound, or parallel with ``type="parallel"``;
    ``final=True`` makes it final; otherwise it is atomic. ``on`` maps an event
    name to a target name, one ``TransitionDef``, or a list of them tried in
    order. ``after`` maps a delay (``"48h"``, seconds, or a ``timedelta``) to
    the event the timer sends.
    """

    name: str
    states: Sequence[StateDef] = ()
    initial: str | None = None
    type: Literal["parallel"] | None = None
    final: bool = False
    on: Mapping[str, TransitionSpec] = field(default_factory=dict)
    after: Mapping[str | float | timedelta, str] = field(default_factory=dict)
    entry: Sequence[Hook | Callable[..., Any]] = ()
    exit: Sequence[Hook | Callable[..., Any]] = ()


_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)")
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(value: str | float | int | timedelta) -> float:
    """Convert ``"48h"``, ``"1h30m"``, ``"500ms"``, a number of seconds or a ``timedelta`` to seconds."""
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        parts = _DURATION_PART.findall(text)
        if not parts or "".join(n + u for n, u in parts) != text:
            raise ValueError(f"invalid duration {value!r}")
        seconds = sum(float(n) * _UNIT_SECONDS[u] for n, u in parts)
    else:
        raise ValueError(f"invalid duration {value!r}")
    if seconds <= 0:
        raise ValueError(f"duration must be positive: {value!r}")
    return seconds


def build_definition(
    *,
    machine: str,
    version: int,
    initial: str,
    states: Sequence[StateDef],
    on_unhandled: UnhandledPolicy = "reject",
    initial_context: Mapping[str, Any] | None = None,
    validate_context: Callable[[Mapping[str, Any]], None] | None = None,
    migrations: Mapping[int, Callable[..., Any]] | None = None,
) -> MachineDefinition:
    """Compile a state tree into an immutable ``MachineDefinition``."""
    return _Builder(machine).build(
        version=version,
        initial=initial,
        states=states,
        on_unhandled=on_unhandled,
        initial_context=dict(initial_context or {}),
        validate_context=validate_context,
        migrations=dict(migrations or {}),
    )


class _Builder:
    def __init__(self, machine: str) -> None:
        self.machine = machine
        self.problems: list[str] = []
        self.defs: dict[str, StateDef] = {}
        self.parents: dict[str, str] = {}
        self.order: dict[str, int] = {ROOT: 0}

    def build(
        self,
        *,
        version: int,
        initial: str,
        states: Sequence[StateDef],
        on_unhandled: UnhandledPolicy,
        initial_context: dict[str, Any],
        validate_context: Callable[[Mapping[str, Any]], None] | None,
        migrations: dict[int, Callable[..., Any]],
    ) -> MachineDefinition:
        if on_unhandled not in ("reject", "ignore"):
            self.problems.append(f"on_unhandled must be 'reject' or 'ignore', not {on_unhandled!r}")
        if not states:
            self.problems.append("a machine needs at least one state")
        self._collect(states, ROOT)
        top = tuple(s.name for s in states)
        if states and initial not in top:
            self.problems.append(f"initial state {initial!r} is not a top-level state")

        nodes: dict[str, StateNode] = {}
        transition_order = 0
        for name, sdef in self.defs.items():  # pre-order, which is document order
            kind = self._check_state(sdef)
            transitions = []
            for event, spec in sdef.on.items():
                for tdef in self._transition_defs(name, event, spec):
                    transition_order += 1
                    t = self._transition(name, event, tdef, transition_order)
                    if t is not None:
                        transitions.append(t)
            nodes[name] = StateNode(
                name=name,
                kind=kind,
                parent=self.parents[name],
                ancestors=self._ancestors(name),
                children=tuple(c.name for c in sdef.states),
                initial=sdef.initial,
                entry=self._hooks(name, "entry", sdef.entry),
                exit=self._hooks(name, "exit", sdef.exit),
                transitions=tuple(transitions),
                after=self._timers(name, sdef.after),
                order=self.order[name],
            )

        if self.problems:
            raise DefinitionError(self.machine, self.problems)

        nodes[ROOT] = StateNode(
            name=ROOT,
            kind=StateKind.COMPOUND,
            parent=None,
            ancestors=(),
            children=top,
            initial=initial,
            entry=(),
            exit=(),
            transitions=(),
            after=(),
            order=0,
        )
        return MachineDefinition(
            type=self.machine,
            version=version,
            states=MappingProxyType(nodes),
            on_unhandled=on_unhandled,
            initial_context=MappingProxyType(initial_context),
            validate_context=validate_context,
            migrations=MappingProxyType(migrations),
        )

    def _collect(self, states: Sequence[StateDef], parent: str) -> None:
        for sdef in states:
            if not isinstance(sdef, StateDef):
                self.problems.append(f"expected a StateDef under {parent!r}, got {sdef!r}")
                continue
            if not sdef.name or sdef.name == ROOT:
                self.problems.append(f"invalid state name {sdef.name!r}")
                continue
            if sdef.name in self.defs:
                self.problems.append(f"state name {sdef.name!r} is used more than once")
                continue
            self.defs[sdef.name] = sdef
            self.parents[sdef.name] = parent
            self.order[sdef.name] = len(self.order)
            self._collect(sdef.states, sdef.name)

    def _ancestors(self, name: str) -> tuple[str, ...]:
        chain = []
        parent = self.parents[name]
        while parent != ROOT:
            chain.append(parent)
            parent = self.parents[parent]
        chain.append(ROOT)
        return tuple(chain)

    def _check_state(self, sdef: StateDef) -> StateKind:
        name = sdef.name
        if sdef.type not in (None, "parallel"):
            self.problems.append(f"state {name!r}: unknown type {sdef.type!r}")
        if sdef.final:
            if sdef.type == "parallel":
                self.problems.append(f"final state {name!r} cannot be parallel")
            if sdef.states:
                self.problems.append(f"final state {name!r} cannot have child states")
            if sdef.on:
                self.problems.append(f"final state {name!r} cannot have outgoing transitions")
            if sdef.after:
                self.problems.append(f"final state {name!r} cannot have timers")
            if sdef.initial is not None:
                self.problems.append(f"final state {name!r} cannot name an initial child")
            return StateKind.FINAL
        children = [c.name for c in sdef.states]
        if sdef.type == "parallel":
            if not sdef.states:
                self.problems.append(f"parallel state {name!r} needs at least one region")
            if sdef.initial is not None:
                self.problems.append(f"parallel state {name!r} cannot name an initial child")
            for region in sdef.states:
                if not region.states or region.type == "parallel" or region.final:
                    self.problems.append(
                        f"region {region.name!r} of parallel state {name!r} must be a compound state"
                    )
            return StateKind.PARALLEL
        if sdef.states:
            if sdef.initial is None:
                self.problems.append(f"compound state {name!r} must name its initial child")
            elif sdef.initial not in children:
                self.problems.append(
                    f"initial child {sdef.initial!r} of {name!r} is not one of its children"
                )
            return StateKind.COMPOUND
        if sdef.initial is not None:
            self.problems.append(f"atomic state {name!r} cannot name an initial child")
        return StateKind.ATOMIC

    def _transition_defs(self, source: str, event: str, spec: TransitionSpec) -> list[TransitionDef]:
        if isinstance(spec, str):
            return [TransitionDef(to=spec)]
        if isinstance(spec, TransitionDef):
            return [spec]
        if isinstance(spec, Sequence) and all(isinstance(t, TransitionDef) for t in spec):
            return list(spec)
        self.problems.append(f"state {source!r}, event {event!r}: invalid transition {spec!r}")
        return []

    def _transition(self, source: str, event: str, tdef: TransitionDef, order: int) -> Transition | None:
        where = f"transition {source!r} --{event}-->"
        ok = True
        if not event:
            self.problems.append(f"state {source!r} has a transition with an empty event name")
            ok = False
        if tdef.to is not None and tdef.to not in self.defs:
            self.problems.append(f"{where} targets unknown state {tdef.to!r}")
            ok = False
        guard_hook = None
        if tdef.guard is not None:
            try:
                guard_hook = Hook.of(tdef.guard)
            except TypeError as exc:
                self.problems.append(f"{where} guard: {exc}")
                ok = False
        actions = self._hooks(source, f"{where} actions", tdef.actions)
        if not ok:
            return None
        return Transition(source, event, tdef.to, guard_hook, actions, order)

    def _hooks(self, state: str, what: str, values: Sequence[Any]) -> tuple[Hook, ...]:
        hooks = []
        for value in values:
            try:
                hooks.append(Hook.of(value))
            except TypeError as exc:
                self.problems.append(f"state {state!r} {what}: {exc}")
        return tuple(hooks)

    def _timers(self, state: str, after: Mapping[Any, str]) -> tuple[AfterTimer, ...]:
        timers = []
        for delay, event in after.items():
            try:
                seconds = parse_duration(delay)
            except ValueError as exc:
                self.problems.append(f"state {state!r} timer: {exc}")
                continue
            if not event:
                self.problems.append(f"state {state!r} timer {delay!r} needs an event name")
                continue
            timers.append(AfterTimer(seconds, event, str(delay)))
        return tuple(timers)
