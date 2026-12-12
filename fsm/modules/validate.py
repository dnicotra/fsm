"""Load-time validation of compiled machine definitions, and the ``fsm-lint`` CLI.

The checks are split by where the information is:

- ``build_definition`` (core): unique names, existing targets, initial
  children, compound regions in parallel states, final states without
  children, transitions or timers.
- The loader: spec shape, hooks named in YAML exist in the hooks module with
  the right decorator and signature, the context schema is valid.
- ``validate_definition`` (here), on the compiled tree: every state is
  reachable, no non-final state is a dead end, every timer's event is
  handled, ``done.state.<name>`` names a compound or parallel state,
  migrations target older versions, and the initial context matches the schema.

Run ``fsm-lint machines/`` (or ``python -m fsm.modules machines/``) in CI.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from fsm.core import DONE_PREFIX, ROOT, MachineDefinition, StateKind


def validate_definition(definition: MachineDefinition) -> list[str]:
    """Every problem with a compiled definition; empty if it may be served."""
    return [
        *_unreachable_states(definition),
        *_dead_ends(definition),
        *_unhandled_timers(definition),
        *_done_events(definition),
        *_migrations(definition),
        *_initial_context(definition),
    ]


def reachable_states(definition: MachineDefinition) -> set[str]:
    """States some event sequence can make active, ignoring guards."""
    states = definition.states
    reached: set[str] = set()  # active at some point
    defaulted: set[str] = set()  # entered by default entry, so its initial children are reached too
    targeted: set[str] = set()
    pending_targets = [definition.initial]

    def activate(name: str) -> None:
        if name not in reached:
            reached.add(name)
            pending_targets.extend(t.target for t in states[name].transitions if t.target)

    def enter_default(name: str) -> None:
        activate(name)
        if name in defaulted:
            return
        defaulted.add(name)
        node = states[name]
        if node.kind is StateKind.COMPOUND:
            assert node.initial is not None
            enter_default(node.initial)
        elif node.kind is StateKind.PARALLEL:
            for region in node.children:
                enter_default(region)

    while pending_targets:
        target = pending_targets.pop()
        if target in targeted:
            continue
        targeted.add(target)
        enter_default(target)
        inside = target
        for anc in states[target].ancestors[:-1]:  # up to, not including, ROOT
            activate(anc)
            if states[anc].kind is StateKind.PARALLEL:
                for region in states[anc].children:
                    if region != inside:
                        enter_default(region)
            inside = anc
    return reached


def _unreachable_states(d: MachineDefinition) -> list[str]:
    reached = reachable_states(d)
    names = sorted((n for n in d.states if n != ROOT and n not in reached), key=lambda n: d.states[n].order)
    return [f"state {name!r} is unreachable from the initial state" for name in names]


def _dead_ends(d: MachineDefinition) -> list[str]:
    """Leaves that are not final, where neither the leaf nor an ancestor handles any event."""
    problems = []
    for name, node in sorted(d.states.items(), key=lambda item: item[1].order):
        if node.kind is not StateKind.ATOMIC:
            continue
        if not any(d.states[s].transitions for s in (name, *node.ancestors[:-1])):
            problems.append(f"state {name!r} is a dead end: it is not final, and no event leaves it")
    return problems


def _unhandled_timers(d: MachineDefinition) -> list[str]:
    problems = []
    for name, node in d.states.items():
        scope = (name, *node.ancestors[:-1]) if name != ROOT else ()
        handled = {t.event for s in scope for t in d.states[s].transitions}
        for timer in node.after:
            if timer.event not in handled:
                problems.append(
                    f"state {name!r}: timer {timer.label} sends {timer.event!r}, "
                    "which neither the state nor its ancestors handle"
                )
    return problems


def _done_events(d: MachineDefinition) -> list[str]:
    problems = []
    for name, node in d.states.items():
        for t in node.transitions:
            if not t.event.startswith(DONE_PREFIX):
                continue
            completed = t.event[len(DONE_PREFIX):]
            target = d.states.get(completed)
            if completed == ROOT or target is None or target.kind not in (StateKind.COMPOUND, StateKind.PARALLEL):
                problems.append(
                    f"state {name!r} handles {t.event!r}, but {completed!r} is not a compound or parallel state"
                )
    return problems


def _migrations(d: MachineDefinition) -> list[str]:
    return [
        f"migrate_from_{n}: migrations must start from an older version than {d.version}"
        for n in sorted(d.migrations)
        if not 1 <= n < d.version
    ]


def _initial_context(d: MachineDefinition) -> list[str]:
    if d.validate_context is None:
        return []
    try:
        d.validate_context(d.initial_context)
    except Exception as exc:  # noqa: BLE001 - report whatever the validator raises
        return [f"initial_context does not match context_schema: {exc}"]
    return []


# CLI ------------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    from .loader import ModuleError, find_spec_files, load_machine

    parser = argparse.ArgumentParser(
        prog="fsm-lint", description="Validate machine modules the way the server does at load time."
    )
    parser.add_argument("paths", nargs="+", help="spec files, module folders, or a folder of module folders")
    args = parser.parse_args(argv)

    failed = False
    seen: dict[tuple[str, int], str] = {}
    for root in args.paths:
        try:
            files = find_spec_files(root)
        except ModuleError as exc:
            print(f"error {exc}", file=sys.stderr)
            failed = True
            continue
        if not files:
            print(f"error {root}: no spec files found", file=sys.stderr)
            failed = True
        for path in files:
            try:
                loaded = load_machine(path)
            except ModuleError as exc:
                print(f"error {exc}", file=sys.stderr)
                failed = True
                continue
            key = loaded.key
            if key in seen:
                print(f"error {path}: {key[0]} v{key[1]} is also defined in {seen[key]}", file=sys.stderr)
                failed = True
                continue
            seen[key] = str(path)
            print(f"ok    {key[0]} v{key[1]}  {path}")
    return 1 if failed else 0
