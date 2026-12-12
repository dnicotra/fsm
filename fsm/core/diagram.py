"""Render a machine definition as a Mermaid ``stateDiagram-v2``, for documentation.

    print(to_mermaid(definition))

Compound states become nested blocks, parallel regions are separated by
``--``, final states point to ``[*]``, and transitions are labelled
``event [guard] / action, action``. A transition taken by a timer says so, as
``expire (after 48h)``. A targetless transition is drawn as a loop marked
``(internal)``.
"""

from __future__ import annotations

import re

from .definition import ROOT, MachineDefinition, StateKind, StateNode, Transition

_SAFE = re.compile(r"[^A-Za-z0-9_]")


def to_mermaid(definition: MachineDefinition) -> str:
    lines = ["stateDiagram-v2"]
    aliases = _aliases(definition)
    for name in sorted(aliases, key=lambda n: definition.states[n].order):
        if aliases[name] != name:
            lines.append(f'    state "{name}" as {aliases[name]}')
    lines.append(f"    [*] --> {aliases[definition.initial]}")
    _children(definition, definition.root, aliases, lines, indent=1)
    for node in sorted(definition.states.values(), key=lambda n: n.order):
        for t in node.transitions:
            lines.append(f"    {_edge(definition, t, aliases)}")
    return "\n".join(lines) + "\n"


def _aliases(definition: MachineDefinition) -> dict[str, str]:
    return {name: _SAFE.sub("_", name) for name in definition.states if name != ROOT}


def _children(d: MachineDefinition, node: StateNode, aliases: dict[str, str], lines: list[str], indent: int) -> None:
    pad = "    " * indent
    for i, child_name in enumerate(node.children):
        child = d.states[child_name]
        alias = aliases[child_name]
        if node.kind is StateKind.PARALLEL and i > 0:
            lines.append(f"{pad}--")
        if child.kind in (StateKind.COMPOUND, StateKind.PARALLEL):
            lines.append(f"{pad}state {alias} {{")
            if child.kind is StateKind.COMPOUND:
                assert child.initial is not None
                lines.append(f"{pad}    [*] --> {aliases[child.initial]}")
            _children(d, child, aliases, lines, indent + 1)
            lines.append(f"{pad}}}")
        elif child.kind is StateKind.FINAL:
            lines.append(f"{pad}{alias} --> [*]")
        else:
            lines.append(f"{pad}{alias}")
        if child.kind is StateKind.PARALLEL:
            lines.append(f"{pad}note right of {alias} : parallel")


def _edge(d: MachineDefinition, t: Transition, aliases: dict[str, str]) -> str:
    label = t.event
    scope = (t.source, *d.states[t.source].ancestors[:-1])
    for name in scope:
        timer = next((a for a in d.states[name].after if a.event == t.event), None)
        if timer is not None:
            label += f" (after {timer.label})"
            break
    if t.guard is not None:
        label += f" [{t.guard.name}]"
    if t.actions:
        label += " / " + ", ".join(a.name for a in t.actions)
    source = aliases[t.source]
    if t.target is None:
        return f"{source} --> {source} : {label} (internal)"
    return f"{source} --> {aliases[t.target]} : {label}"
