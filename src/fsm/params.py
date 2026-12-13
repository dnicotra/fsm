"""Machine parameters: :class:`Monitored` (read by polling) and :class:`Setting` (writable).

Parameters are class-level descriptors. On an instance, ``self.voltage`` returns the
current value; assigning ``self.voltage = 3.2`` publishes a new value (useful for machines
that compute a value instead of reading it). The runtime polls ``read_<name>()`` and calls
``write_<name>(value)``; synchronous readers and writers run in the machine's thread.
"""

from __future__ import annotations

import enum
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar, get_args, get_origin

from pydantic import TypeAdapter, ValidationError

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
    every: float | None = None
    last_poll_duration: float | None = None
    polls: int = 0
    errors: int = 0
    history: list[str] = field(default_factory=list)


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
    """Return (creating if needed) the runtime state of parameter ``name`` on ``machine``."""
    store: dict[str, ParamState] | None = machine.__dict__.get("_fsm_params")
    if store is None:
        store = {}
        machine.__dict__["_fsm_params"] = store
    st = store.get(name)
    if st is None:
        param = type(machine).fsm_params[name]
        st = ParamState(value=param.default, every=param.every, ts=time.time())
        store[name] = st
    return st


class Param(ParamPredicates, Generic[T]):
    """Base class of machine parameters."""

    kind: Literal["monitored", "setting"] = "monitored"

    def __init__(
        self,
        type_: type[T] | Any = float,
        *,
        unit: str | None = None,
        description: str | None = None,
        limits: tuple[float, float] | None = None,
        every: float | None = None,
        deadband: float | None = None,
        default: Any = None,
    ) -> None:
        self.type = type_
        self.unit = unit
        self.description = description
        self.limits = limits
        self.every = every
        self.deadband = deadband
        self.default = default
        self.name = ""
        self.label = ""
        self._adapter: TypeAdapter[Any] = TypeAdapter(type_)

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name
        self.label = name

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        if instance is None:
            return self
        value = param_state(instance, self.name).value
        if isinstance(value, enum.Enum):
            return value
        return value

    def __set__(self, instance: Any, value: Any) -> None:
        from .machine import publish_param

        coerced = self.coerce(value)
        publish_param(instance, self.name, coerced, "ok", None)

    # -- predicates (class level) ---------------------------------------------------------

    def _read(self, machine: Any) -> tuple[Any, str, tuple[float, float] | None]:
        return OwnParamRef(self)._read(machine)

    # -- validation -----------------------------------------------------------------------

    def coerce(self, value: Any) -> Any:
        """Validate/convert ``value`` to the declared type (raises ``SettingRejected``)."""
        if value is None:
            return None
        try:
            result = self._adapter.validate_python(value)
        except ValidationError as err:
            raise SettingRejected(
                f"{self.name}: {value!r} is not a valid {_type_name(self.type)}"
            ) from err
        if isinstance(result, enum.Enum):
            return result.value
        return result

    def changed(self, old: Any, new: Any) -> bool:
        """Whether ``new`` differs enough from ``old`` to publish (``deadband``)."""
        if old is None or new is None:
            return old is not new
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
        """Whether ``value`` is outside ``limits`` (False when no limits)."""
        if self.limits is None or value is None:
            return False
        try:
            return not (self.limits[0] <= value <= self.limits[1])
        except TypeError:
            return False

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r})"


class Monitored(Param[T]):
    """A value read by polling ``read_<name>()`` every ``every`` seconds.

    Published only when it changes (by more than ``deadband`` if given). If the reader
    raises, quality becomes ``"error"`` and the message is kept for the local UI.
    """

    kind = "monitored"

    def __init__(
        self,
        type_: type[T] | Any = float,
        *,
        unit: str | None = None,
        description: str | None = None,
        limits: tuple[float, float] | None = None,
        every: float | None = 1.0,
        deadband: float | None = None,
        default: Any = None,
    ) -> None:
        super().__init__(
            type_,
            unit=unit,
            description=description,
            limits=limits,
            every=every,
            deadband=deadband,
            default=default,
        )


class Setting(Param[T]):
    """A writable value. Writes are validated on the owner side (type, ``range``,
    ``choices`` from an Enum/Literal type, ``allowed_in`` states) and then passed to
    ``write_<name>(value)``. If ``read_<name>()`` exists and ``every`` is set, the actual
    value is also polled back.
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
        every: float | None = None,
        deadband: float | None = None,
        default: Any = None,
    ) -> None:
        super().__init__(
            type_,
            unit=unit,
            description=description,
            limits=limits,
            every=every,
            deadband=deadband,
            default=default,
        )
        self.range = range
        self.allowed_in = list(allowed_in) if allowed_in is not None else None

    def validate(self, value: Any, active_states: set[str]) -> Any:
        """Full owner-side validation; returns the coerced value.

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
        m = super().meta()
        m.range = self.range
        m.allowed_in = self.allowed_in
        return m


__all__ += ["Predicate"]
