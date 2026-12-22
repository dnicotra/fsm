"""Wire messages (pydantic models, msgpack-encoded).

Every message that crosses a transport is one of these models. The in-memory transport
encodes them too, so a value that cannot cross the wire fails the same way locally and
distributed.
"""

from __future__ import annotations

import time
import uuid
from functools import cached_property
from typing import Any, Literal, TypeVar

import msgpack
from pydantic import BaseModel, ConfigDict, Field

Quality = Literal["ok", "error", "inactive", "stale"]
"""``inactive``: not polled in the machine's current state (``polled_in``). ``stale``: the
machine is DEAD or UNKNOWN; set by the proxy, never published."""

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
    """Declared polling period (of ``reader``, if there is one)."""
    reader: str | None = None
    """Name of the method that reads the parameter; parameters read by the same call share
    it (``None``: the parameter has no reader)."""
    polled_in: list[str] | None = None
    """States in which ``reader`` is polled (``None``: any state)."""
    immediate: bool = False
    """A setting written at once, without waiting for a running command."""


class ArgMeta(BaseModel):
    """Static description of one argument of an event, for UIs and the CLI."""

    name: str
    type: str = "any"
    """Name of the declared type (``any``: none declared, so the value is not checked)."""
    required: bool = True
    nullable: bool = False
    """Whether ``None`` is accepted (``int | None``)."""
    default: Any = None
    """What the callback gets if the argument is left out (its ``repr`` if it cannot be
    sent), when not ``required``."""
    unit: str | None = None
    description: str | None = None
    range: tuple[float, float] | None = None
    choices: list[Any] | None = None

    def __str__(self) -> str:
        """As in a function's signature: ``comment: str = ''``."""
        text = self.name
        if self.choices is not None:
            text += ": " + " | ".join(repr(c) for c in self.choices)
        elif self.type != "any":
            text += f": {self.type}"
        if self.nullable and self.type != "any":
            text += " | None"
        return text if self.required else f"{text} = {self.default!r}"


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
    event_args: dict[str, list[ArgMeta]] = Field(default_factory=dict)
    """Arguments of the events that take any."""
    automatic: list[str] = Field(default_factory=list)
    """Events fired by ``.when()`` rules."""
    interrupting: list[str] = Field(default_factory=list)
    """Events marked ``.interrupts()``."""
    children: list[str] = Field(default_factory=list)
    peers: list[str] = Field(default_factory=list)
    params: list[ParamMeta] = Field(default_factory=list)
    panel: dict[str, Any] | None = None
    """Serialised per-machine ``Panel`` layout, if the class declares one."""

    def signature(self, event: str) -> str:
        """``event`` with its arguments, ``start(run: int, comment: str = '')``; just its
        name if it takes none.

        Args:
            event: An event of the machine.
        """
        args = self.event_args.get(event)
        return f"{event}({', '.join(map(str, args))})" if args else event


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


CHUNK_ITEMS = 4096
"""Roughly how many scalars are processed per step when a large value is chunked."""


def chunk_len(value: Any) -> int:
    """How many top-level items of a sequence to process per step.

    Args:
        value: A sequence.
    """
    if len(value) == 0:
        return CHUNK_ITEMS
    first = value[0]
    inner = len(first) if hasattr(first, "__len__") else 1  # works for numpy rows too
    return max(1, CHUNK_ITEMS // max(inner, 1))


def array_header(n: int) -> bytes:
    """msgpack header of an array of ``n`` items.

    Args:
        n: Number of items.
    """
    header: bytes = msgpack.Packer().pack_array_header(n)
    return header


def pack_value(value: Any) -> bytes:
    """msgpack encoding of a parameter value (done once, possibly in a worker thread).

    Large lists are encoded in chunks: the result is identical to one ``packb`` call, but
    the interpreter can switch threads between chunks, so encoding in a worker thread does
    not hold the GIL (and stall the event loop) for the whole value.

    Args:
        value: Any msgpack-encodable value.
    """
    if isinstance(value, list | tuple) and len(value) > CHUNK_ITEMS // 16:
        step = chunk_len(value)
        if step < len(value):
            parts = [msgpack.Packer().pack_array_header(len(value))]
            for i in range(0, len(value), step):
                piece = list(value[i : i + step])
                header = len(msgpack.Packer().pack_array_header(len(piece)))
                parts.append(msgpack.packb(piece, use_bin_type=True)[header:])
            return b"".join(parts)
    data: bytes = msgpack.packb(value, use_bin_type=True)
    return data


LARGE_VALUE = 64 * 1024
"""Encoded size above which the runtime keeps a parameter's value encoded only."""


def dispose_value(value: Any) -> None:
    """Empty a large list we own in small steps, so freeing it (in a worker thread) never
    holds the GIL for long.

    Args:
        value: A list no one else uses; other values are left alone.
    """
    if isinstance(value, list) and len(value) > 256:
        step = chunk_len(value)
        while value:
            del value[-step:]


def unpack_value(packed: bytes | None) -> Any:
    """Inverse of :func:`pack_value` (``None`` stays ``None``).

    Args:
        packed: msgpack bytes, or ``None``.
    """
    return None if packed is None else msgpack.unpackb(packed, raw=False)


class ParamMsg(BaseModel):
    """Published when a parameter's value or quality changes.

    The value travels pre-encoded in ``packed`` (see :func:`pack_value`), so a large value
    is encoded once, off the event loop, and copied as bytes afterwards.
    """

    machine: str
    param: str
    packed: bytes | None = None
    seq: int
    ts: float = Field(default_factory=now)
    quality: Quality = "ok"
    error: str | None = None
    epoch: str = ""
    more: bool = False
    """More updates of the same read follow (consecutive ``seq``): receivers apply them
    together with the last one, whose ``more`` is false."""


class ParamValue(BaseModel):
    """A parameter's current value (in snapshots and in proxies).

    ``packed`` is the encoded value; :attr:`value` decodes it on first access, so a proxy
    that never reads a large value never pays for decoding it. ``omitted`` marks a value
    left out of a snapshot to keep it under the size limit (fetched separately).
    """

    model_config = ConfigDict(extra="forbid")

    packed: bytes | None = None
    quality: Quality = "ok"
    ts: float = 0.0
    error: str | None = None
    omitted: bool = False

    def without_value(self, omitted: bool = False) -> ParamValue:
        """A copy without the value (``omitted`` marks it as left out of a snapshot).

        Args:
            omitted: Mark the copy as left out of a snapshot.
        """
        return ParamValue(quality=self.quality, ts=self.ts, error=self.error, omitted=omitted)

    @classmethod
    def of(cls, value: Any, **kwargs: Any) -> ParamValue:
        """Build from a plain value.

        Args:
            value: The plain value (``None``: unknown).
            **kwargs: The other fields (``quality``, ``ts``, ``error``).
        """
        return cls(packed=None if value is None else pack_value(value), **kwargs)

    @cached_property
    def value(self) -> Any:
        """The decoded value (``None`` if unknown or omitted)."""
        return unpack_value(self.packed)

    @property
    def size(self) -> int:
        """Encoded size in bytes."""
        return 0 if self.packed is None else len(self.packed)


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
    failed_event: str | None = None
    """The event that failed, if it is not the command's but one that a callback queued."""
    ignored: bool = False
    result: Any = None
    interrupted: str | None = None
    """Set when an automatic transition cut the command's callbacks short after the
    commanded transition happened (the command still succeeded)."""


class SnapshotRequest(BaseModel):
    """Ask a machine for its full current state."""

    machine: str
    with_meta: bool = True


class ParamRequest(BaseModel):
    """Ask a machine for one parameter (one that a snapshot had to omit)."""

    machine: str
    param: str


class ParamReply(BaseModel):
    """One parameter's current value, with the machine's sequence number at that time."""

    param: str
    value: ParamValue
    seq: int
    epoch: str = ""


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
    """Serialise a message to msgpack bytes.

    Args:
        msg: Any message model.
    """
    data: bytes = msgpack.packb(msg.model_dump(mode="python"), use_bin_type=True)
    return data


def decode(model: type[M], data: bytes) -> M:
    """Deserialise msgpack bytes into ``model``.

    Args:
        model: The message class expected.
        data: msgpack bytes.
    """
    return model.model_validate(msgpack.unpackb(data, raw=False))
