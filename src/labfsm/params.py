"""Machine parameters: :class:`Monitored` (read by polling) and :class:`Setting` (writable).

Parameters are class-level descriptors. On an instance, ``self.voltage`` returns the
current value; assigning ``self.voltage = 3.2`` publishes a new value (useful for machines
that compute a value instead of reading it). The runtime polls ``read_<name>()``, or a method
that reads several parameters at once (:func:`labfsm.reads`), and calls
``write_<name>(value)``; synchronous readers and writers run in the machine's thread.
"""

from __future__ import annotations

import enum
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import EllipsisType
from typing import TYPE_CHECKING, Any, ClassVar, Generic, Literal, TypeVar, get_args, get_origin

from pydantic import TypeAdapter, ValidationError
from statemachine.exceptions import InvalidDefinition

from .errors import SettingRejected
from .messages import ParamMeta, Quality
from .rules import OwnParamRef, ParamPredicates, Predicate

if TYPE_CHECKING:
    pass

__all__ = ["Monitored", "Param", "ParamState", "Setting", "param_state"]

T = TypeVar("T")


@dataclass
class ParamState:
    """Runtime state of one parameter on one machine instance."""

    value: Any = None
    quality: Quality = "ok"
    ts: float = 0.0
    error: str | None = None
    history: list[str] = field(default_factory=list)
    packed: bytes | None = None
    """Encoded form of ``value`` as last published (``None``: not encoded yet)."""
    too_large: bool = False
    """The value cannot be published (bigger than the bus's ``max_payload``)."""
    packed_only: bool = False
    """A large value kept encoded only (``value`` is ``None``; decoded on access)."""


def state_ids(option: str, states: Sequence[str] | None) -> tuple[str, ...] | None:
    """Check the form of a ``polled_in`` or ``allowed_in`` option (:func:`check_states`
    checks the names, once the class is defined).

    Args:
        option: Name of the option, for the error message.
        states: State ids, or ``None``.
    """
    if states is None:
        return None
    ids = () if isinstance(states, str) else tuple(states)
    if not ids or not all(isinstance(i, str) for i in ids):
        raise TypeError(f"{option}= takes a list of state ids, not {states!r}")
    return ids


def check_states(cls: type, attr: str, option: str, states: Sequence[str] | None) -> None:
    """Refuse an option that names a state its machine class does not have.

    Args:
        cls: The machine class.
        attr: The attribute that has the option, for the error message.
        option: Name of the option.
        states: The option's state ids, or ``None``.

    Raises:
        InvalidDefinition: a state is unknown.
    """
    known = {s.id for s in getattr(cls, "states_map", {}).values()}
    unknown = [s for s in states or () if s not in known]
    if unknown and known:  # no states: a base class that leaves them to its subclasses
        raise InvalidDefinition(
            f"{cls.__name__}.{attr}: {option} names {unknown[0]!r}, which is not a state of "
            f"the class (states: {', '.join(sorted(known))})"
        )


def _type_name(tp: Any) -> str:
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return "enum"
    if get_origin(tp) is Literal:
        return "enum"
    if tp in (float, int, bool, str):
        return str(tp.__name__)
    return getattr(tp, "__name__", str(tp))


def _choices(tp: Any) -> list[Any] | None:
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return [m.value for m in tp]
    if get_origin(tp) is Literal:
        return list(get_args(tp))
    return None


def param_state(machine: Any, name: str) -> ParamState:
    """Return (creating if needed) the runtime state of parameter ``name`` on ``machine``.

    Args:
        machine: A machine instance.
        name: Parameter name.
    """
    store: dict[str, ParamState] | None = machine.__dict__.get("_fsm_params")
    if store is None:
        store = {}
        machine.__dict__["_fsm_params"] = store
    st = store.get(name)
    if st is None:
        param = type(machine).fsm_params[name]
        st = ParamState(value=param.default, ts=time.time())
        store[name] = st
    return st


class Param(ParamPredicates, Generic[T]):
    """Base class of machine parameters."""

    kind: Literal["monitored", "setting"] = "monitored"
    default_every: ClassVar[float | None] = None
    """Polling period when ``every`` is not declared."""

    def __init__(
        self,
        type_: type[T] | Any = float,
        *,
        unit: str | None = None,
        description: str | None = None,
        limits: tuple[float, float] | None = None,
        every: float | EllipsisType | None = ...,
        polled_in: Sequence[str] | None = None,
        deadband: float | None = None,
        default: Any = None,
    ) -> None:
        """
        Args:
            type_: Value type, validated with pydantic (``float``, ``int``, ``bool``,
                ``str``, an ``Enum``, a ``Literal``, ``list[float]``...).
            unit: Unit shown next to the value (``"V"``).
            description: Text shown in UIs.
            limits: ``(low, high)`` normal range, not enforced: UIs show the value red
                outside it and :meth:`outside_limits` tests it.
            every: Polling period of ``read_<name>()`` in seconds (``None``: not polled).
                Not allowed on a parameter read by a :func:`~labfsm.reads` method, which
                has its own.
            polled_in: State ids in which ``read_<name>()`` is polled (``None``: any
                state). Not allowed with a :func:`~labfsm.reads` method either.
            deadband: Smallest change that is published (``None``: any change).
            default: Value before the first read or write.
        """
        self.type = type_
        self.unit = unit
        self.description = description
        self.limits = limits
        self.every_declared = not isinstance(every, EllipsisType)
        self.every = self.default_every if isinstance(every, EllipsisType) else every
        self.polled_in = state_ids("polled_in", polled_in)
        self.deadband = deadband
        self.default = default
        self.name = ""
        self.label = ""
        self._adapter: TypeAdapter[Any] = TypeAdapter(type_)
        self._chunk_adapter: TypeAdapter[Any] | None = None

    def __set_name__(self, owner: type, name: str) -> None:
        """Take the attribute name as the parameter name.

        Args:
            owner: The machine class.
            name: The attribute name.
        """
        self.name = name
        self.label = name

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        """The current value on a machine, or the parameter itself on the class.

        Args:
            instance: The machine, or ``None`` on class access.
            owner: The machine class.
        """
        if instance is None:
            return self
        st = param_state(instance, self.name)
        if st.packed_only:
            from .messages import unpack_value

            return unpack_value(st.packed)  # large values are decoded on each access
        return st.value

    def __set__(self, instance: Any, value: Any) -> None:
        """Coerce ``value`` and publish it with quality ``"ok"``.

        This is how the machine's own code updates a parameter; remote writes of a
        Setting go through :meth:`Setting.validate` and ``write_<name>()`` instead.

        Args:
            instance: The machine.
            value: The new value.
        """
        from .machine import publish_param

        coerced = self.coerce(value)
        publish_param(instance, self.name, coerced, "ok", None)

    # -- predicates (class level) ---------------------------------------------------------

    def _read(self, machine: Any) -> tuple[Any, str, tuple[float, float] | None]:
        return OwnParamRef(self)._read(machine)

    # -- validation -----------------------------------------------------------------------

    def coerce(self, value: Any) -> Any:
        """Validate/convert ``value`` to the declared type (raises ``SettingRejected``).

        Large values of a ``list[...]`` type are validated in chunks, so that validating in
        a worker thread lets the event loop run in between.

        Args:
            value: The value to convert; ``None`` is returned as is.
        """
        if value is None:
            return None
        chunked = self._coerce_chunked(value)
        if chunked is not None:
            return chunked
        try:
            result = self._adapter.validate_python(value)
        except ValidationError as err:
            raise SettingRejected(
                f"{self.name}: {value!r} is not a valid {_type_name(self.type)}"
            ) from err
        if isinstance(result, enum.Enum):
            return result.value
        return result

    def coerce_pack(self, value: Any) -> bytes | None:
        """Validate and encode a large ``list[...]`` value chunk by chunk, without ever
        building the validated value (``None`` if the value does not qualify).

        Only one chunk exists at a time, so neither the event loop (freeing) nor the
        garbage collector (scanning) ever meets a large structure created here.

        Args:
            value: The value to validate and encode.
        """
        from .messages import CHUNK_ITEMS, array_header, chunk_len, pack_value

        if get_origin(self.type) is not list or len(get_args(self.type)) != 1:
            return None
        if isinstance(value, str | bytes | dict):
            return None
        try:
            n = len(value)
        except TypeError:
            return None
        if n <= CHUNK_ITEMS // 16:
            return None
        step = chunk_len(value)
        adapter = self._chunk_adapter
        if adapter is None:
            adapter = self._chunk_adapter = TypeAdapter(list[get_args(self.type)[0]])  # type: ignore[arg-type,misc]
        parts = [array_header(n)]
        try:
            for i in range(0, n, step):
                piece = adapter.validate_python(value[i : i + step])
                parts.append(pack_value(piece)[len(array_header(len(piece))) :])
                del piece
        except ValidationError as err:
            raise SettingRejected(
                f"{self.name}: value is not a valid {_type_name(self.type)}"
            ) from err
        return b"".join(parts)

    def _coerce_chunked(self, value: Any) -> list[Any] | None:
        from .messages import CHUNK_ITEMS, chunk_len

        if get_origin(self.type) is not list or len(get_args(self.type)) != 1:
            return None
        try:
            n = len(value)
        except TypeError:
            return None
        if n <= CHUNK_ITEMS // 16 or isinstance(value, str | bytes | dict):
            return None
        step = chunk_len(value)
        if step >= n:
            return None
        adapter = self._chunk_adapter
        if adapter is None:
            adapter = self._chunk_adapter = TypeAdapter(list[get_args(self.type)[0]])  # type: ignore[arg-type,misc]
        out: list[Any] = []
        try:
            for i in range(0, n, step):
                out.extend(adapter.validate_python(value[i : i + step]))
        except ValidationError as err:
            raise SettingRejected(
                f"{self.name}: value is not a valid {_type_name(self.type)}"
            ) from err
        return out

    def changed(self, old: Any, new: Any) -> bool:
        """Whether ``new`` differs enough from ``old`` to publish (``deadband``).

        Args:
            old: The last published value.
            new: The candidate value.
        """
        if old is None or new is None:
            return old is not new
        if isinstance(old, list) and isinstance(new, list) and len(new) > 256:
            # compared in chunks (see coerce)
            from .messages import chunk_len

            if len(old) != len(new):
                return True
            step = chunk_len(new)
            return any(old[i : i + step] != new[i : i + step] for i in range(0, len(new), step))
        if self.deadband is not None:
            try:
                return bool(abs(new - old) > self.deadband)
            except TypeError:
                return bool(old != new)
        return bool(old != new)

    def meta(self) -> ParamMeta:
        """Static description shipped to proxies and UIs."""
        return ParamMeta(
            name=self.name,
            kind=self.kind,
            type=_type_name(self.type),
            unit=self.unit,
            description=self.description,
            limits=self.limits,
            choices=_choices(self.type),
            every=self.every,
        )

    def is_out_of_limits(self, value: Any) -> bool:
        """Whether ``value`` is outside ``limits`` (False when no limits).

        Args:
            value: The value to test.
        """
        if self.limits is None or value is None:
            return False
        try:
            return not (self.limits[0] <= value <= self.limits[1])
        except TypeError:
            return False

    def __repr__(self) -> str:
        """``Monitored('voltage')``."""
        return f"{type(self).__name__}({self.name!r})"


class Monitored(Param[T]):
    """A value read by polling ``read_<name>()`` every ``every`` seconds.

    Published only when it changes (by more than ``deadband`` if given). If the reader
    raises, or returns something that is not of the declared type, quality becomes
    ``"error"`` and the message is kept for the local UI.

    When one hardware call yields several values, read them with one method decorated with
    :func:`~labfsm.reads` instead of ``read_<name>()``. That reader has the polling period:
    do not declare ``every`` here. If it raises, all its parameters get quality ``"error"``.

    With ``polled_in`` the value is read only while the machine is in one of those states,
    at once on entering them. In the others it keeps its last value with quality
    ``"inactive"``: comparisons on it are unknown and ``unreliable()`` is false.
    """

    kind = "monitored"
    default_every = 1.0

    def __init__(
        self,
        type_: type[T] | Any = float,
        *,
        unit: str | None = None,
        description: str | None = None,
        limits: tuple[float, float] | None = None,
        every: float | EllipsisType | None = ...,
        polled_in: Sequence[str] | None = None,
        deadband: float | None = None,
        default: Any = None,
    ) -> None:
        """
        Args:
            type_: Value type, validated with pydantic.
            unit: Unit shown next to the value (``"V"``).
            description: Text shown in UIs.
            limits: ``(low, high)`` normal range, not enforced: UIs show the value red
                outside it and ``outside_limits()`` tests it.
            every: Polling period of ``read_<name>()`` in seconds (default: 1.0;
                ``None``: never polled; the machine assigns the value itself). Not allowed
                on a parameter read by a :func:`~labfsm.reads` method, which has its own.
            polled_in: State ids in which it is polled (``None``: any state). Like
                ``every``, it goes on the :func:`~labfsm.reads` method if there is one.
            deadband: Smallest change that is published (``None``: any change).
            default: Value before the first read.
        """
        super().__init__(
            type_,
            unit=unit,
            description=description,
            limits=limits,
            every=every,
            polled_in=polled_in,
            deadband=deadband,
            default=default,
        )


class Setting(Param[T]):
    """A writable value. Writes are validated on the owner side (type, ``range``,
    ``choices`` from an Enum/Literal type, ``allowed_in`` states) and then passed to
    ``write_<name>(value)``. If ``read_<name>()`` exists and ``every`` is set, the actual
    value is also polled back. It can also be read back together with other parameters by
    a :func:`~labfsm.reads` method, at that method's interval (``every`` is then not
    declared here); writes go through ``write_<name>(value)`` all the same.

    A write is a command: it waits for a command that is running. With ``immediate=True``
    it does not: it is validated against the current state and written at once, while
    the command goes on (and reads the new value the next time it looks). For values
    meant to be adjusted live: a ramp rate, a setpoint during a cool-down, a soft limit.
    """

    kind = "setting"

    def __init__(
        self,
        type_: type[T] | Any = float,
        *,
        unit: str | None = None,
        description: str | None = None,
        range: tuple[float, float] | None = None,
        allowed_in: Sequence[str] | None = None,
        limits: tuple[float, float] | None = None,
        every: float | EllipsisType | None = ...,
        polled_in: Sequence[str] | None = None,
        deadband: float | None = None,
        default: Any = None,
        immediate: bool = False,
    ) -> None:
        """
        Args:
            type_: Value type, validated with pydantic; an ``Enum`` or ``Literal``
                type also gives the allowed choices.
            unit: Unit shown next to the value (``"V"``).
            description: Text shown in UIs.
            range: ``(low, high)`` accepted by a write; others are rejected.
            allowed_in: State ids in which writes are accepted (``None``: any state).
            limits: ``(low, high)`` normal range, not enforced: UIs show the value red
                outside it and ``outside_limits()`` tests it.
            every: Period in seconds of reading the value back with ``read_<name>()``
                (default: ``None``, not read back). Not allowed on a setting read back by
                a :func:`~labfsm.reads` method, which has its own.
            polled_in: State ids in which it is read back (``None``: any state). In the
                others the setting keeps its value and quality ``"ok"``, like one that is
                not read back.
            deadband: Smallest change that is published (``None``: any change).
            default: Value before the first write.
            immediate: Write at once even while a command is running.
        """
        super().__init__(
            type_,
            unit=unit,
            description=description,
            limits=limits,
            every=every,
            polled_in=polled_in,
            deadband=deadband,
            default=default,
        )
        self.range = range
        states = state_ids("allowed_in", allowed_in)
        self.allowed_in = None if states is None else list(states)
        self.immediate = immediate

    def validate(self, value: Any, active_states: set[str]) -> Any:
        """Full owner-side validation; returns the coerced value.

        Args:
            value: The value to write.
            active_states: Ids of the machine's active states.

        Raises:
            SettingRejected: wrong type, out of range, or not allowed in this state.
        """
        if self.allowed_in is not None and not (set(self.allowed_in) & active_states):
            raise SettingRejected(
                f"{self.name} cannot be set in state {', '.join(sorted(active_states))} "
                f"(allowed in: {', '.join(self.allowed_in)})"
            )
        coerced = self.coerce(value)
        if coerced is None:
            raise SettingRejected(f"{self.name}: a value is required")
        if self.range is not None:
            lo, hi = self.range
            if not (lo <= coerced <= hi):
                raise SettingRejected(f"{self.name}: {coerced!r} is outside range [{lo}, {hi}]")
        return coerced

    def meta(self) -> ParamMeta:
        """Static description shipped to proxies and UIs, with the write constraints."""
        m = super().meta()
        m.range = self.range
        m.allowed_in = self.allowed_in
        m.immediate = self.immediate
        return m


__all__ += ["Predicate"]
