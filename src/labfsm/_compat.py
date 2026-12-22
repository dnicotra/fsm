"""Every python-statemachine workaround lives here (see docs/notes/statemachine-api.md).

1. ``.when()`` and ``.interrupts()`` on transitions: the library offers no hook to add
   methods to the ``TransitionList`` objects created by ``State.to``.
   :class:`StateNamespace` (the class body namespace of a ``DistributedStateMachine``)
   re-classes each plain ``State`` assigned in the body to :class:`DistState`, whose
   builders return :class:`WhenTransitionList`. No library code is modified.
2. Predicate objects as ``cond=`` callables: the library expects function-like objects
   (``__name__``, ``__qualname__``, ``__code__``); :class:`FunctionLike` provides them.
3. Finding which instance attributes the library will call as actions, so the runtime can
   run the synchronous ones in a thread pool (:func:`action_callback_names`). This reads
   the class' callback specs, which are not public API.
4. Readable names for predicate guards in diagrams (:func:`label_predicate_guards`), also
   through the callback specs.
5. Guard-aware enabled events from inside the event loop (:func:`enabled_event_ids`),
   through the engine.
6. Which event the machine itself refused (:func:`refused_event`), through the machine
   that the library's event objects are bound to.
7. Which callbacks an event runs (:func:`event_callbacks`), so that its arguments can be
   collected from their signatures: through the callback specs again.
"""

from __future__ import annotations

import functools
import inspect
import itertools
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from statemachine import State
from statemachine.exceptions import TransitionNotAllowed
from statemachine.transition_list import TransitionList

if TYPE_CHECKING:
    from .rules import Predicate

__all__ = [
    "DistState",
    "FunctionLike",
    "StateNamespace",
    "WhenPart",
    "WhenTransitionList",
    "action_callback_names",
    "enabled_event_ids",
    "interrupts",
    "refused_event",
    "when",
]


@dataclass(frozen=True)
class WhenPart:
    """One automatic part of an event: ``transitions`` fire when ``predicate`` holds."""

    transitions: tuple[Any, ...]
    predicate: Predicate
    interrupt: bool = True


class WhenTransitionList(TransitionList):
    """A ``TransitionList`` that can be marked automatic with :meth:`when` and
    interrupting with :meth:`interrupts`.

    Both marks survive ``|``: ``a.to(x).when(p) | b.to(x)`` makes only ``a -> x``
    automatic, and ``a.to(x).when(p) | b.to(x).when(q)`` gives each source its own
    predicate.
    """

    fsm_parts: tuple[WhenPart, ...] = ()
    fsm_interrupts: bool = False

    @property
    def fsm_when(self) -> Predicate | None:
        """The predicate of the first automatic part (``None`` if not automatic)."""
        return self.fsm_parts[0].predicate if self.fsm_parts else None

    def when(self, predicate: Predicate, *, interrupt: bool = True) -> WhenTransitionList:
        """Fire these transitions automatically whenever ``predicate`` holds while the
        machine is in one of their source states. Returns ``self``.

        With ``interrupt`` (the default) the rule also interrupts a command whose
        callbacks are still running when the rule becomes enabled; ``interrupt=False``
        lets the command finish first.

        Args:
            predicate: A :class:`~labfsm.Predicate` over the machine.
            interrupt: Whether the rule interrupts a running command.
        """
        from .rules import Predicate as _Predicate

        if not isinstance(predicate, _Predicate):
            raise TypeError(f".when() expects a predicate, got {predicate!r}")
        self.fsm_parts = (WhenPart(tuple(self.transitions), predicate, interrupt),)
        return self

    def interrupts(self) -> WhenTransitionList:
        """Make this event *interrupting*: sent as a command while another command's
        callbacks are still running, it does not wait in line but interrupts that
        command (if the event is allowed in the machine's current state). Typical for
        ``stop``, ``abort`` or ``emergency_off``. Returns ``self``."""
        self.fsm_interrupts = True
        return self

    def __or__(self, other: Any) -> WhenTransitionList:
        """``a | b``: one event for both transition lists, keeping their rules and interrupt marks.

        Args:
            other: Transitions to add.
        """
        result = WhenTransitionList(self.transitions)
        result.add_transitions(other)
        result.fsm_parts = self.fsm_parts + tuple(getattr(other, "fsm_parts", ()))
        result.fsm_interrupts = self.fsm_interrupts or bool(getattr(other, "fsm_interrupts", False))
        return result


def _as_when_list(transitions: TransitionList) -> WhenTransitionList:
    return (
        transitions
        if isinstance(transitions, WhenTransitionList)
        else WhenTransitionList(transitions.transitions)
    )


def when(
    transitions: TransitionList, predicate: Predicate, *, interrupt: bool = True
) -> WhenTransitionList:
    """Function form of ``.when()``: ``trip = when(on.to(fault), current.above(2))``.

    Works on any ``TransitionList``, including ones built inside nested state bodies.

    Args:
        transitions: The transitions to fire (``on.to(fault)``).
        predicate: A :class:`~labfsm.Predicate` over the machine.
        interrupt: Whether the rule interrupts a running command (see
            :meth:`WhenTransitionList.when`).
    """
    return _as_when_list(transitions).when(predicate, interrupt=interrupt)


def interrupts(transitions: TransitionList) -> WhenTransitionList:
    """Function form of ``.interrupts()``: ``stop = interrupts(on.to(off))``.

    Args:
        transitions: The transitions whose event interrupts a running command.
    """
    return _as_when_list(transitions).interrupts()


async def enabled_event_ids(machine: Any) -> set[str]:
    """Ids of the events enabled in the machine's current configuration, guards
    (``cond``/``unless``) included. Uses the engine directly: the public
    ``enabled_events()`` cannot be awaited from a running event loop.

    Args:
        machine: A python-statemachine machine.
    """
    result = machine._engine.enabled_events()
    if inspect.isawaitable(result):
        result = await result
    return {ev.id for ev in result}


def refused_event(machine: Any, err: Exception) -> str | None:
    """The id of the event that ``machine`` refused, if ``err`` is its own
    ``TransitionNotAllowed``; ``None`` for any other error, including the refusal of another
    machine that one of its callbacks commanded.

    Args:
        machine: A python-statemachine machine.
        err: An exception raised by its ``send()``.
    """
    if not isinstance(err, TransitionNotAllowed) or err.event is None:
        return None
    return str(err.event.id) if getattr(err.event, "_sm", None) is machine else None


class _WhenBuilder:
    """Wraps the library's ``_ToState``/``_FromState`` builders."""

    def __init__(self, builder: Any) -> None:
        """
        Args:
            builder: The library's ``state.to`` / ``state.from_`` builder.
        """
        self._builder = builder

    def _wrap(self, tl: TransitionList) -> WhenTransitionList:
        return WhenTransitionList(tl.transitions)

    def __call__(self, *states: Any, **kwargs: Any) -> WhenTransitionList:
        """``state.to(other, ...)``: build the transitions.

        Args:
            *states: Target (``to``) or source (``from_``) states.
            **kwargs: Transition options (``cond``, ``on``, ``event``...).
        """
        return self._wrap(self._builder(*states, **kwargs))

    def itself(self, **kwargs: Any) -> WhenTransitionList:
        """``state.to.itself(...)``: a self-transition.

        Args:
            **kwargs: Transition options (``cond``, ``on``, ``event``...).
        """
        return self._wrap(self._builder.itself(**kwargs))

    def any(self, **kwargs: Any) -> WhenTransitionList:
        """``state.from_.any(...)``: a transition from every state.

        Args:
            **kwargs: Transition options (``cond``, ``on``, ``event``...).
        """
        return self._wrap(self._builder.any(**kwargs))


class DistState(State):
    """A ``State`` whose ``to``/``from_`` builders return :class:`WhenTransitionList`.

    Users may import it as ``labfsm.State``; plain ``statemachine.State``
    instances in a ``DistributedStateMachine`` body are converted automatically.
    """

    @property
    def to(self) -> _WhenBuilder:  # type: ignore[override]
        """``state.to(target)``, returning transitions that also take ``.when()`` and
        ``.interrupts()``."""
        return _WhenBuilder(State.to.fget(self))  # type: ignore[attr-defined]

    @property
    def from_(self) -> _WhenBuilder:  # type: ignore[override]
        """``state.from_(source)``, returning transitions that also take ``.when()`` and
        ``.interrupts()``."""
        return _WhenBuilder(State.from_.fget(self))  # type: ignore[attr-defined]


class StateNamespace(dict[str, Any]):
    """Class-body namespace that upgrades plain ``State`` objects to :class:`DistState`."""

    def __setitem__(self, key: str, value: Any) -> None:
        """Store ``value``, upgrading a plain ``State`` in place.

        Args:
            key: Attribute name.
            value: Attribute value; a plain ``State`` becomes a :class:`DistState`.
        """
        if type(value) is State:
            value.__class__ = DistState
        super().__setitem__(key, value)


_counter = itertools.count()


class FunctionLike:
    """Makes a callable object acceptable as a library callback (``cond=``).

    Subclasses implement ``__call__(self, machine)``.
    """

    __name__: str
    __qualname__: str

    def _init_function_like(self, label: str) -> None:
        name = f"_fsm_{label}_{next(_counter)}"
        # Instance attributes read by the library's CallbackSpec/SignatureAdapter.
        self.__dict__["__name__"] = name
        self.__dict__["__qualname__"] = name
        self.__dict__["__code__"] = type(self).__call__.__code__
        self.__dict__["__signature__"] = inspect.Signature(
            [inspect.Parameter("machine", inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        )


_ACTION_GROUPS = {"ENTER", "EXIT", "BEFORE", "ON", "AFTER", "VALIDATOR", "INVOKE"}


def _all_spec_lists(cls: type) -> Iterator[Any]:
    from statemachine.graph import iterate_states_and_transitions

    yield cls._specs  # type: ignore[attr-defined]
    for visited in iterate_states_and_transitions(cls.states):  # type: ignore[attr-defined]
        yield visited._specs


def label_predicate_guards(cls: type) -> None:
    """Give predicate guards readable names in diagrams and messages.

    The library records a callable guard's name when the transition is created, which is
    before relationship descriptors know their attribute names; once the class is built,
    replace the placeholder (``_fsm_pred_N``) with the predicate's description, e.g.
    ``vacuum.is_('good')``. Only the label changes: guards are resolved by object.

    Args:
        cls: A machine class, once built.
    """
    from .rules import Predicate

    for specs in _all_spec_lists(cls):
        for spec in specs:
            if isinstance(spec.func, Predicate):
                spec.attr_name = spec.func.describe()


def action_callback_names(cls: type, *, include_async: bool = False) -> list[str]:
    """Names of methods of ``cls`` that the library will call as actions
    (enter/exit/before/on/after/validators), resolved by name: the synchronous ones, and
    with ``include_async`` the ``async def`` ones too.

    Guards (``cond``/``unless``) are not included: they must stay quick and synchronous.

    Args:
        cls: A machine class.
        include_async: Also list the ``async def`` actions.
    """
    from statemachine.callbacks import SpecReference

    names: set[str] = set()
    for specs in _all_spec_lists(cls):
        for spec in specs:
            if spec.group.name not in _ACTION_GROUPS:
                continue
            if spec.reference is not SpecReference.NAME:
                # Attached as a callable (``@event.on`` decorators, ``on=func``): the
                # library calls that function object, not the attribute; an instance
                # attribute of the same name would replace it and break the call.
                continue
            name = spec.attr_name
            if not isinstance(name, str) or not name:
                continue
            func = inspect.getattr_static(cls, name, None)
            if inspect.isfunction(func) and (
                include_async or not inspect.iscoroutinefunction(func)
            ):
                names.add(name)
    return sorted(names)


INJECTED_ARGUMENTS = frozenset(
    {
        "event_data",
        "machine",
        "event",
        "model",
        "transition",
        "state",
        "source",
        "target",
        "previous_configuration",
        "new_configuration",
    }
)
"""Callback arguments that the library fills in itself; a sender cannot set them."""

SEND_OPTIONS = frozenset({"delay", "send_id", "internal"})
"""Options of the library's own ``send()``: never passed on to the callbacks."""


@dataclass
class TransitionCallbacks:
    """The callbacks that one transition runs, as far as the class tells."""

    certain: list[Callable[..., Any]] = field(default_factory=list)
    """Always run, in the order in which they run."""
    possible: list[Callable[..., Any]] = field(default_factory=list)
    """Run or not depending on the active children, the history, or later (``invoke``)."""
    foreign: bool = False
    """It also runs something whose arguments the class does not tell (an attribute of the
    model or of a listener, another event)."""


def _spec_functions(cls: type, spec: Any) -> tuple[list[Callable[..., Any]], bool]:
    """The functions a callback spec refers to, and whether it is (also) ``foreign``."""
    from statemachine.callbacks import SpecReference
    from statemachine.event import Event

    if spec.reference is SpecReference.PROPERTY:
        return [], False
    if spec.reference is SpecReference.CALLABLE:
        if isinstance(spec.func, FunctionLike):
            return [], False
        if inspect.isroutine(spec.func) or isinstance(spec.func, functools.partial):
            return [spec.func], False
        return [], True
    names = [spec.attr_name]
    if spec.may_contain_boolean_expression:  # cond="ready and not busy"
        names = [n for n in re.findall(r"[A-Za-z_]\w*", spec.attr_name) if n not in _BOOLEAN_WORDS]
    functions: list[Callable[..., Any]] = []
    foreign = False
    for name in names:
        attr = inspect.getattr_static(cls, name, _MISSING)
        if attr is _MISSING:
            foreign = foreign or not spec.is_convention
        elif isinstance(attr, staticmethod | classmethod):
            functions.append(getattr(cls, name))
        elif inspect.isfunction(attr):
            functions.append(attr)
        elif isinstance(attr, Event):
            foreign = True
    return functions, foreign


_MISSING = object()
_BOOLEAN_WORDS = {"and", "or", "not", "v"}


def _initial_descendants(state: Any) -> Iterator[Any]:
    for child in state.states:
        if child.initial:
            yield child
            yield from _initial_descendants(child)


def _descendants(states: Iterable[Any]) -> Iterator[Any]:
    for state in states:
        yield state
        yield from _descendants(state.states)


def event_callbacks(cls: type) -> Iterator[tuple[str, str, TransitionCallbacks]]:
    """``(event, source state id, callbacks)`` for every transition of ``cls`` and each of
    its events: the guards, validators and actions that receive the event's arguments.

    Args:
        cls: A machine class, once built.
    """
    for state in cls.states_map.values():  # type: ignore[attr-defined]
        for transition in state.transitions:
            for event in transition.events:
                yield str(event), state.id, _transition_callbacks(cls, transition, str(event))


def _transition_callbacks(cls: type, transition: Any, event: str) -> TransitionCallbacks:
    found = TransitionCallbacks()
    others = {str(e) for e in transition.events} - {event}
    not_run = {f"{when}_{e}" for e in others for when in ("before", "on", "after")}

    def add(owner: Any, group: str, certain: bool = True) -> None:
        for spec in owner._specs:
            if spec.group.name != group or (spec.is_convention and spec.func in not_run):
                continue
            functions, foreign = _spec_functions(cls, spec)
            (found.certain if certain else found.possible).extend(functions)
            found.foreign = found.foreign or foreign

    source, targets = transition.source, list(transition.targets)
    exits = targets and not (transition.internal and transition.is_self)
    for group in ("VALIDATOR", "COND", "BEFORE"):
        add(transition, group)
    if exits:
        for state in _descendants(source.states):
            add(state, "EXIT", certain=False)
        if not transition.internal:
            stay = {id(s) for t in targets for s in (t, *t.ancestors()) if s is not source}
            for state in (source, *source.ancestors()):
                if id(state) not in stay:
                    add(state, "EXIT")
    add(transition, "ON")
    if exits:
        stay = {id(s) for s in source.ancestors()}
        if transition.internal:
            stay.add(id(source))
        for target in targets:
            outer = [s for s in target.ancestors() if id(s) not in stay and s is not source]
            for state in reversed(outer):
                add(state, "ENTER")
                add(state, "INVOKE", certain=False)
            if target.is_history:
                for state in _descendants(target.parent.states):
                    add(state, "ENTER", certain=False)
                    add(state, "INVOKE", certain=False)
                continue
            for state in (target, *_initial_descendants(target)):
                add(state, "ENTER")
                add(state, "INVOKE", certain=False)
    add(transition, "AFTER")
    return found


def supplies_arguments(cls: type) -> bool:
    """Whether the class can add event arguments of its own (``prepare_event()``).

    Args:
        cls: A machine class, once built.
    """
    return any(
        spec.group.name == "PREPARE" and any(_spec_functions(cls, spec))
        for spec in cls._specs  # type: ignore[attr-defined]
    )


def has_foreign_callbacks(machine: Any, own: type) -> bool:
    """Whether objects other than the machine may have callbacks: a model of the user's or
    a listener (the runtime's own listener does not count).

    Args:
        machine: A machine instance.
        own: Class of the runtime's listener.
    """
    from statemachine.model import Model

    return type(machine.model) is not Model or any(
        not isinstance(x, own) for x in machine.active_listeners
    )


def make_offloaded(method: Callable[..., Any], runner: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap bound ``method`` into an async function with the same signature that runs it
    through ``runner(fn, *args, **kwargs)``: for a sync method an awaitable thread-pool
    call, for an async one a wrapper that awaits it (the runtime uses both to know when a
    user callback is running).

    Args:
        method: A bound method of the machine.
        runner: Awaitable runner, called as ``runner(fn, *args, **kwargs)``.
    """

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        return await runner(method, *args, **kwargs)

    wrapper.__name__ = method.__name__
    wrapper.__qualname__ = getattr(method, "__qualname__", method.__name__) + ".<offloaded>"
    wrapper.__doc__ = method.__doc__
    wrapper.__signature__ = inspect.signature(method)  # type: ignore[attr-defined]
    return wrapper
