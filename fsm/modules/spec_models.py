"""Pydantic models for machine specs: the YAML format in DESIGN.md.

These models check the shape of a spec: known keys only, correct types, valid
names. They normalise the shorthands, so every ``on`` entry becomes a list of
``TransitionSpec`` and every action list a list of names. Structural rules
across states (targets, initial children, parallel regions) are checked when
the spec is compiled into a ``MachineDefinition``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints

#: State and machine names: identifiers that may also contain '-'. No dots, so
#: ``done.state.<name>`` is unambiguous.
Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_-]*$")]
EventName = Annotated[str, StringConstraints(min_length=1)]
HookName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


def _as_list(value: Any) -> Any:
    """Accept one item where a list is expected."""
    return [value] if isinstance(value, (str, dict)) else value


def _transitions(value: Any) -> Any:
    """``to_state`` or ``{to: ...}`` or a list of them -> a list of transition dicts."""
    items = _as_list(value)
    if isinstance(items, list):
        return [{"to": item} if isinstance(item, str) else item for item in items]
    return value


HookList = Annotated[list[HookName], BeforeValidator(_as_list)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TransitionSpec(_Model):
    to: Name | None = None
    guard: HookName | None = None
    actions: HookList = []


class StateSpec(_Model):
    type: Literal["parallel"] | None = None
    initial: Name | None = None
    final: bool = False
    on: dict[EventName, Annotated[list[TransitionSpec], BeforeValidator(_transitions)]] = {}
    after: dict[str | int | float, EventName] = {}
    entry: HookList = []
    exit: HookList = []
    states: dict[Name, StateSpec] = {}


class MachineSpec(_Model):
    machine: Name
    version: int = Field(ge=1)
    initial: Name
    context_schema: str | None = None  # path relative to the spec file
    initial_context: dict[str, Any] = {}
    hooks: HookName | None = None  # Python module next to the spec
    on_unhandled: Literal["reject", "ignore"] = "reject"
    states: dict[Name, StateSpec] = Field(min_length=1)
