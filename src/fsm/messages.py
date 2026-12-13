"""Wire messages (pydantic models, msgpack-encoded).

Every message that crosses a transport is one of these models. The in-memory transport
encodes them too, so a value that cannot cross the wire fails the same way locally and
distributed.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Literal, TypeVar

import msgpack
from pydantic import BaseModel, Field

Quality = Literal["ok", "stale", "error"]

M = TypeVar("M", bound=BaseModel)


def now() -> float:
    """Wall-clock timestamp used in messages."""
    return time.time()


def new_id() -> str:
    """A fresh random identifier."""
    return uuid.uuid4().hex


class ParamMeta(BaseModel):
    """Static description of a parameter, shipped in snapshots for UIs and the CLI."""

    name: str
    kind: Literal["monitored", "setting"]
    type: str
    unit: str | None = None
    description: str | None = None
    limits: tuple[float, float] | None = None
    range: tuple[float, float] | None = None
    choices: list[Any] | None = None
    allowed_in: list[str] | None = None
    every: float | None = None


class MachineMeta(BaseModel):
    """Static description of a machine: states, events, relationships, parameters."""

    name: str
    domain: str
    cls: str
    states: list[str]
    initial: str | None = None
    final_states: list[str] = Field(default_factory=list)
    events: list[str]
    transitions: list[tuple[str, str, str]] = Field(default_factory=list)
    """(source, event, target) triples, for diagrams."""
    automatic: list[str] = Field(default_factory=list)
    """Events fired by ``.when()`` rules."""
    children: list[str] = Field(default_factory=list)
    peers: list[str] = Field(default_factory=list)
    params: list[ParamMeta] = Field(default_factory=list)
    panel: dict[str, Any] | None = None
    """Serialised per-machine ``Panel`` layout, if the class declares one."""


class StateMsg(BaseModel):
    """Published on every transition (and on ownership/exclusion changes)."""

    machine: str
    state: str
    seq: int
    ts: float = Field(default_factory=now)
    owner: str | None = None
    excluded: list[str] = Field(default_factory=list)
    epoch: str = ""
    manual: bool = False
    allowed_events: list[str] = Field(default_factory=list)
    event: str | None = None
    source: str | None = None
    sender: str | None = None


class ParamMsg(BaseModel):
    """Published when a parameter's value or quality changes."""

    machine: str
    param: str
    value: Any = None
    seq: int
    ts: float = Field(default_factory=now)
    quality: Quality = "ok"
    error: str | None = None
    epoch: str = ""


class ParamValue(BaseModel):
    """A parameter's current value inside a snapshot."""

    value: Any = None
    quality: Quality = "ok"
    ts: float = 0.0
    error: str | None = None


CommandKind = Literal["event", "set", "control"]


class CommandMsg(BaseModel):
    """A request sent to a machine's owner side.

    ``kind="event"`` sends ``event`` with ``kwargs``; ``kind="set"`` writes Setting
    ``kwargs["param"]`` to ``kwargs["value"]``; ``kind="control"`` runs an administrative
    action named by ``event`` (exclude, include, manual, force_state, ...).
    """

    machine: str
    event: str
    kwargs: dict[str, Any] = Field(default_factory=dict)
    sender: str = ""
    owner_token: str | None = None
    id: str = Field(default_factory=new_id)
    kind: CommandKind = "event"
    from_parent: bool = False


class CommandReply(BaseModel):
    """Reply to a :class:`CommandMsg`."""

    id: str
    ok: bool
    new_state: str | None = None
    error_type: str | None = None
    error_msg: str | None = None
    ignored: bool = False
    result: Any = None


class SnapshotRequest(BaseModel):
    """Ask a machine for its full current state."""

    machine: str
    with_meta: bool = True


class SnapshotReply(BaseModel):
    """Full state of a machine; proxies trust deltas only after one of these."""

    machine: str
    state: str
    params: dict[str, ParamValue] = Field(default_factory=dict)
    seq: int
    owner: str | None = None
    excluded: list[str] = Field(default_factory=list)
    epoch: str = ""
    manual: bool = False
    allowed_events: list[str] = Field(default_factory=list)
    meta: MachineMeta | None = None


class Heartbeat(BaseModel):
    """Published by every domain runtime every ``interval`` seconds."""

    domain: str
    machines: list[str]
    ts: float = Field(default_factory=now)
    interval: float = 1.0
    epoch: str = ""
    host: str = ""


class Lease(BaseModel):
    """Ownership lease stored in the ``fsm_owners`` KV bucket."""

    user: str
    ts: float = Field(default_factory=now)
    forced: bool = False


class ParentLink(BaseModel):
    """Who is the parent of a machine, and whether it excluded it."""

    parent: str
    excluded: bool = False


def encode(msg: BaseModel) -> bytes:
    """Serialise a message to msgpack bytes."""
    data: bytes = msgpack.packb(msg.model_dump(mode="python"), use_bin_type=True)
    return data


def decode(model: type[M], data: bytes) -> M:
    """Deserialise msgpack bytes into ``model``."""
    return model.model_validate(msgpack.unpackb(data, raw=False))
