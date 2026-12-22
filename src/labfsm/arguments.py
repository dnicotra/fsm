"""Event arguments: what an event takes, and the check made before it runs.

The arguments of an event are the parameters of the callbacks it runs (``on_start(self,
run: int, comment: str = "")``), minus those that python-statemachine fills in itself
(``source``, ``event``...). They are collected when the class is defined, published in the
machine's description for UIs and the CLI, and checked by the owner side before the
transition starts (decision D25).
"""

from __future__ import annotations

import enum
import functools
import inspect
import logging
import math
import reprlib
import types
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Union, get_args, get_origin

from pydantic import TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python
from statemachine.exceptions import InvalidDefinition

from ._compat import (
    INJECTED_ARGUMENTS,
    SEND_OPTIONS,
    event_callbacks,
    supplies_arguments,
)
from .errors import ArgumentRejected
from .messages import ArgMeta
from .params import _choices, _type_name

__all__ = ["Arg", "EventArg", "EventSignature", "collect_event_signatures"]

log = logging.getLogger("labfsm.arguments")

RESERVED_NAMES = SEND_OPTIONS | {"timeout"}
"""Options of ``send()`` (``timeout`` is the proxies'): they never reach a callback."""

_EMPTY = inspect.Parameter.empty


@dataclass(frozen=True, kw_only=True)
class Arg:
    """Details of an event argument, given in its annotation::

        def on_start(self, run: Annotated[int, Arg(range=(1, 9999), description="Run number")],
                     comment: str = "") -> None: ...

    The type, whether the argument is required, and its default come from the signature.
    An ``Enum`` or ``Literal`` type also gives the allowed choices.
    """

    range: tuple[float, float] | None = None
    """``(low, high)`` accepted; an event sent with a value outside is refused."""
    unit: str | None = None
    """Unit shown next to the field (``"V"``)."""
    description: str | None = None
    """Text shown in UIs."""


def _parse_hint(hint: Any) -> tuple[Any, bool, Arg | None]:
    """Split an annotation into its bare type, whether it takes ``None``, and its ``Arg``."""
    if get_origin(hint) is Annotated:
        base, *extras = get_args(hint)
        inner, nullable, nested = _parse_hint(base)
        return inner, nullable, next((x for x in extras if isinstance(x, Arg)), nested)
    if get_origin(hint) in (Union, types.UnionType):
        members = [m for m in get_args(hint) if m is not types.NoneType]
        if len(members) < len(get_args(hint)):
            if len(members) == 1:
                inner, _, arg = _parse_hint(members[0])
                return inner, True, arg
            return Union[tuple(members)], True, None  # noqa: UP007 - built at runtime
    return hint, False, None


def _plain(value: Any) -> Any:
    """A default value as shown to people: plain data, or its ``repr``."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)  # not JSON
    try:
        return to_jsonable_python(value)
    except Exception:
        return repr(value)


@dataclass
class EventArg:
    """One argument of an event, merged from the callbacks that take it."""

    name: str
    event: str
    cls: type
    uses: list[tuple[Callable[..., Any], inspect.Parameter]] = field(default_factory=list)
    """The callbacks that take it, those that need it (no default) first."""

    @property
    def default(self) -> Any:
        """The first default declared (``inspect.Parameter.empty`` if none)."""
        return next((p.default for _, p in self.uses if p.default is not _EMPTY), _EMPTY)

    @functools.cached_property
    def hint(self) -> Any:
        """The declared type: the first annotation found (``Any`` if there is none).

        Resolved on first use, not when the class is defined: with ``from __future__
        import annotations`` it may name something defined further down the module.
        """
        for fn, param in self.uses:
            hint = param.annotation
            if hint is _EMPTY:
                continue
            if isinstance(hint, str):
                fn = inspect.unwrap(fn.func if isinstance(fn, functools.partial) else fn)
                names = {k: v for c in reversed(self.cls.__mro__) for k, v in vars(c).items()}
                try:
                    hint = eval(hint, getattr(fn, "__globals__", {}), names)
                except Exception as err:
                    self._not_checked(hint, err)
                    return Any
            return hint
        return Any

    @functools.cached_property
    def _adapter(self) -> TypeAdapter[Any]:
        try:
            return TypeAdapter(self.hint)
        except Exception as err:  # not a type pydantic can validate
            self._not_checked(self.hint, err)
            return TypeAdapter(Any)

    def _not_checked(self, hint: Any, err: Exception) -> None:
        log.warning(
            "%s: the values of argument %r of event %r are not checked: cannot use its type %s"
            " (%s: %s)",
            self.cls.__name__,
            self.name,
            self.event,
            hint,
            type(err).__name__,
            str(err).split("\n", 1)[0],
        )

    @functools.cached_property
    def details(self) -> Arg:
        """The :class:`Arg` of the annotation (an empty one if there is none)."""
        return _parse_hint(self.hint)[2] or Arg()

    def coerce(self, value: Any) -> Any:
        """Validate and convert a value.

        Args:
            value: The value sent.

        Raises:
            ArgumentRejected: wrong type, or out of range.
        """
        try:
            result = self._adapter.validate_python(value)
        except ValidationError as err:
            problem = err.errors(include_url=False, include_context=False)[0]
            inside = problem["loc"] if isinstance(value, list | tuple | dict) else ()
            where = "".join(f"[{part!r}]" for part in inside)
            text = problem["msg"][:1].lower() + problem["msg"][1:]
            raise ArgumentRejected(
                f"{self.event}: {self.name}{where}: {text}, not {reprlib.repr(value)}"
            ) from err
        limits = self.details.range
        if limits is not None and isinstance(result, int | float):
            low, high = limits
            if not low <= result <= high:
                raise ArgumentRejected(
                    f"{self.event}: {self.name}: {result!r} is outside range [{low}, {high}]"
                )
        return result

    def meta(self, required: bool) -> ArgMeta:
        """Static description shipped to proxies and UIs.

        Args:
            required: Whether it must be given.
        """
        inner, nullable, _ = _parse_hint(self.hint)
        default = self.default
        if isinstance(default, enum.Enum):
            default = default.value
        return ArgMeta(
            name=self.name,
            type="any" if inner is Any else _type_name(inner),
            required=required,
            nullable=nullable,
            default=None if required or default is _EMPTY else _plain(default),
            unit=self.details.unit,
            description=self.details.description,
            range=self.details.range,
            choices=_choices(inner),
        )


@dataclass
class EventSignature:
    """The arguments of one event of a machine class."""

    event: str
    args: dict[str, EventArg] = field(default_factory=dict)
    required: dict[str, set[str]] = field(default_factory=dict)
    """Names that must be given, by source state."""
    open: bool = False
    """Other arguments are accepted too: a callback takes ``**kwargs``, or something that
    the class does not declare may use them."""

    def meta(self) -> list[ArgMeta]:
        """Static description of the arguments, the required ones first."""
        needed = set().union(*self.required.values())
        metas = [arg.meta(name in needed) for name, arg in self.args.items()]
        return sorted(metas, key=lambda m: not m.required)

    def check(
        self, kwargs: Mapping[str, Any], active: Iterable[str], *, open_: bool = False
    ) -> dict[str, Any]:
        """The arguments to pass to the callbacks, converted to their declared types.

        Nothing is checked in a state where the event does not apply: it is about to be
        refused for that.

        Args:
            kwargs: The arguments sent.
            active: Ids of the active states.
            open_: Accept undeclared arguments, as if :attr:`open` were true.

        Raises:
            ArgumentRejected: an argument is missing, unknown or invalid.
        """
        reserved = [k for k in kwargs if k in INJECTED_ARGUMENTS or k in RESERVED_NAMES]
        if reserved:
            raise ArgumentRejected(f"{self.event}: {reserved[0]!r} cannot be used as an argument")
        sources = [s for s in active if s in self.required]
        if not sources:
            return dict(kwargs)
        missing = [
            name
            for name in self.args
            if name not in kwargs and any(name in self.required[s] for s in sources)
        ]
        unknown = [k for k in kwargs if k not in self.args]
        if missing or (unknown and not (self.open or open_)):
            what, names = ("missing", missing) if missing else ("unknown", unknown)
            plural = "s" if len(names) > 1 else ""
            takes = ", ".join(map(str, self.meta())) or "no arguments"
            raise ArgumentRejected(
                f"{self.event}: {what} argument{plural} {', '.join(map(repr, names))}"
                f" (it takes: {takes})"
            )
        return {k: self.args[k].coerce(v) if k in self.args else v for k, v in kwargs.items()}


def _parameters(fn: Callable[..., Any]) -> tuple[list[inspect.Parameter], bool]:
    """The parameters of a callback that a sender can fill, and whether it takes any other
    (``**kwargs``)."""
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):  # a builtin
        return [], True
    named = [
        p
        for p in params
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
        and p.name not in INJECTED_ARGUMENTS
        and p.name not in ("self", "ctx")  # `ctx`: given to invoke callbacks
    ]
    return named, any(p.kind is p.VAR_KEYWORD for p in params)


def collect_event_signatures(cls: type) -> dict[str, EventSignature]:
    """The arguments of every event of a machine class, by event.

    Args:
        cls: The machine class, once built.

    Raises:
        InvalidDefinition: an argument has the name of an option of ``send()``.
    """
    signatures: dict[str, EventSignature] = {}
    supplied = supplies_arguments(cls)
    for event, source, callbacks in event_callbacks(cls):
        sig = signatures.setdefault(event, EventSignature(event))
        sig.open = sig.open or supplied or callbacks.foreign
        required = sig.required.setdefault(source, set())
        for certain, functions in ((True, callbacks.certain), (False, callbacks.possible)):
            for fn in functions:
                params, takes_any = _parameters(fn)
                sig.open = sig.open or takes_any
                for param in params:
                    if param.name in RESERVED_NAMES:
                        raise InvalidDefinition(
                            f"{cls.__name__}: event {event!r} cannot have an argument called "
                            f"{param.name!r} ({getattr(fn, '__name__', fn)}()): send() uses "
                            "that name itself; rename it"
                        )
                    arg = sig.args.setdefault(param.name, EventArg(param.name, event, cls))
                    if (fn, param) not in arg.uses:
                        arg.uses.append((fn, param))
                    if certain and param.default is _EMPTY and not supplied:
                        required.add(param.name)
    for sig in signatures.values():
        for arg in sig.args.values():
            arg.uses.sort(key=lambda use: use[1].default is not _EMPTY)
    return signatures
