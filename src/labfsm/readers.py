"""Readers: the methods a machine is polled through.

A :class:`Reader` is the unit of polling: one method, called at one interval, that feeds
one or more parameters (its *outputs*). A plain ``read_<name>()`` method becomes a reader
with the single output ``name``; a method decorated with :func:`reads` feeds several. The
readers of a class are collected when the class is defined, and the runtime polls readers
without knowing how they were declared.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from statemachine.exceptions import InvalidDefinition

from .params import Param, state_ids

__all__ = ["Reader", "ReaderState", "collect_readers", "reader_of", "reader_state", "reads"]

F = TypeVar("F", bound=Callable[..., Any])

_MARK = "_fsm_reads"


@dataclass(frozen=True)
class Reader:
    """A method that reads one or more parameters in one call."""

    name: str
    """Name of the method (``"read_voltage"``)."""
    outputs: tuple[str, ...]
    """Names of the parameters it feeds, in declaration order."""
    every: float | None
    """Declared polling period in seconds (``None``: not polled)."""
    single: bool = False
    """A plain ``read_<name>()``: what it returns *is* the value of its only output."""
    polled_in: tuple[str, ...] | None = None
    """Ids of the states in which it is polled (``None``: any state)."""

    def bind(self, machine: Any) -> Callable[[], Any]:
        """The callable that performs the read on ``machine``.

        Args:
            machine: A machine instance.
        """
        method: Callable[[], Any] = getattr(machine, self.name)
        return method

    def unpack(self, raw: Any) -> dict[str, Any]:
        """Values by parameter name, from what the method returned.

        Args:
            raw: The returned value: for a :func:`reads` method a tuple or list with one
                value per output, or a dict keyed by parameter name (which may leave
                outputs out).

        Raises:
            TypeError: neither a tuple, a list nor a dict.
            ValueError: wrong number of values, or an unknown key.
        """
        if self.single:
            return {self.outputs[0]: raw}
        names = ", ".join(self.outputs)
        if isinstance(raw, dict):
            unknown = [key for key in raw if key not in self.outputs]
            if unknown:
                raise ValueError(
                    f"{self.name}() returned unknown keys {unknown!r} (outputs: {names})"
                )
            return {name: raw[name] for name in self.outputs if name in raw}
        if not isinstance(raw, tuple | list):
            raise TypeError(
                f"{self.name}() must return a tuple, a list or a dict ({names}), "
                f"not {type(raw).__name__}"
            )
        if len(raw) != len(self.outputs):
            raise ValueError(
                f"{self.name}() returned {len(raw)} values, expected {len(self.outputs)} ({names})"
            )
        return dict(zip(self.outputs, raw, strict=True))


@dataclass
class ReaderState:
    """Runtime state of one reader on one machine instance."""

    every: float | None = None
    """Current polling period (``None``: not polled)."""
    last_poll_duration: float | None = None
    """Seconds the last read took (``None``: not read yet)."""
    polls: int = 0
    """Reads done."""
    errors: int = 0
    """Reads that failed, for all outputs or for some."""


@dataclass(frozen=True)
class _Reads:
    """What :func:`reads` records on the method."""

    params: tuple[Param[Any] | str, ...]
    every: float | None
    polled_in: tuple[str, ...] | None = None


def reads(
    *params: Param[Any] | str,
    every: float | None = 1.0,
    polled_in: Sequence[str] | None = None,
) -> Callable[[F], F]:
    """Make a method the reader of several parameters, for hardware calls that yield
    several values at once::

        board_online = Monitored(bool)
        board_name = Monitored(str | None)

        @reads(board_online, board_name, every=5.0)
        def read_boards(self):
            boards = self.fastic.list_boards()
            return bool(boards), (boards[0] if boards else None)

    The method is polled every ``every`` seconds, and may be a plain function (it runs in
    the machine's worker thread) or ``async def``. Its name is free. It returns a tuple or
    list with one value per parameter, in the order given here (also for a single
    parameter: ``return (value,)``), or a dict keyed by parameter name. Then:

    * each value is converted to its parameter's type and published if it changed, on its
      own: one that does not convert gives that parameter quality ``"error"``, and the
      others are published normally;
    * a parameter missing from a returned dict keeps its value and its quality;
    * the parameters are updated together: rules, of this machine and of the machines that
      watch it, never see some of the new values with some of the old ones;
    * if the method raises, or returns anything else (a wrong number of values, an unknown
      key, another type), every parameter gets quality ``"error"`` with the same message.

    The interval and the states belong to the reader: declaring ``every`` or ``polled_in``
    on one of its parameters is an error when the class is defined, and so is a parameter
    with two readers (``read_<name>`` counts as one). A :class:`~labfsm.Setting` may be read
    back this way; it is still written by ``write_<name>``. A subclass that overrides the
    method without decorating it again keeps the declaration.

    Args:
        *params: The parameters the method reads: the descriptors declared in the class
            body, or their names.
        every: Polling period in seconds (``None``: not polled until an interval is set at
            runtime).
        polled_in: State ids in which the method is polled (``None``: any state). See
            :class:`~labfsm.Monitored` for what happens in the others.
    """
    states = state_ids(polled_in)
    if not params:
        raise TypeError("reads() needs at least one parameter")
    for p in params:
        if not isinstance(p, Param | str):
            raise TypeError(f"reads() takes parameters or their names, not {p!r}")

    def mark(fn: F) -> F:
        setattr(fn, _MARK, _Reads(params, every, states))
        return fn

    return mark


def collect_readers(cls: type, params: Mapping[str, Param[Any]]) -> dict[str, Reader]:
    """The readers of a machine class by name, in the order of the parameters they feed.

    Args:
        cls: The machine class.
        params: Its parameters, inherited ones included.

    Raises:
        InvalidDefinition: a reader of an unknown parameter, a parameter with two readers,
            ``every`` or ``polled_in`` declared on an output of a :func:`reads` method, or
            a ``polled_in`` state that the class does not have.
    """
    declared: dict[str, _Reads] = {}
    for klass in reversed(cls.__mro__):
        for attr, value in vars(klass).items():
            mark = getattr(value, "__dict__", {}).get(_MARK)
            if mark is not None:
                declared[attr] = mark
            elif value is None:  # `read_boards = None` removes an inherited reader
                declared.pop(attr, None)

    owners: dict[str, Reader] = {}

    def claim(reader: Reader) -> None:
        for name in reader.outputs:
            other = owners.setdefault(name, reader)
            if other is not reader:
                raise InvalidDefinition(
                    f"{cls.__name__}.{name}: read by both {other.name}() and {reader.name}()"
                )

    for attr, spec in declared.items():
        outputs = tuple(p if isinstance(p, str) else p.name for p in spec.params)
        for name in outputs:
            if name not in params:
                raise InvalidDefinition(
                    f"{cls.__name__}.{attr}: @reads names {name!r}, which is not a parameter "
                    "of the class"
                )
            if params[name].every_declared:
                raise InvalidDefinition(
                    f"{cls.__name__}.{name}: every= belongs to its reader, "
                    f"@reads(..., every=...) on {attr}()"
                )
            if params[name].polled_in is not None:
                raise InvalidDefinition(
                    f"{cls.__name__}.{name}: polled_in= belongs to its reader, "
                    f"@reads(..., polled_in=...) on {attr}()"
                )
        if len(set(outputs)) != len(outputs):
            raise InvalidDefinition(f"{cls.__name__}.{attr}: @reads names a parameter twice")
        claim(Reader(attr, outputs, spec.every, polled_in=spec.polled_in))
    for name, param in params.items():
        attr = f"read_{name}"
        if attr not in declared:
            if callable(getattr(cls, attr, None)):
                claim(Reader(attr, (name,), param.every, True, param.polled_in))
        elif name not in owners or owners[name].name != attr:
            raise InvalidDefinition(
                f"{cls.__name__}.{attr}: the name says it reads {name!r}, but its @reads does "
                "not; rename the method"
            )
    readers = {owners[name].name: owners[name] for name in params if name in owners}
    states = {s.id for s in getattr(cls, "states_map", {}).values()}
    for reader in readers.values():
        unknown = [s for s in reader.polled_in or () if s not in states]
        if unknown and states:  # no states: a base class that leaves them to its subclasses
            raise InvalidDefinition(
                f"{cls.__name__}.{reader.name}: polled_in names {unknown[0]!r}, which is not "
                f"a state of the class (states: {', '.join(sorted(states))})"
            )
    return readers


def reader_of(cls: Any, param: str) -> Reader | None:
    """The reader that feeds parameter ``param`` of a machine class, if any.

    Args:
        cls: The machine class.
        param: Parameter name.
    """
    readers: dict[str, Reader] = cls.fsm_readers
    return next((r for r in readers.values() if param in r.outputs), None)


def reader_state(machine: Any, name: str) -> ReaderState:
    """Return (creating if needed) the runtime state of reader ``name`` on ``machine``.

    Args:
        machine: A machine instance.
        name: Reader (method) name.
    """
    store: dict[str, ReaderState] = machine.__dict__.setdefault("_fsm_readers", {})
    st = store.get(name)
    if st is None:
        st = store[name] = ReaderState(every=type(machine).fsm_readers[name].every)
    return st
