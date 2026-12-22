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
"""

from __future__ import annotations

import inspect
import itertools
from collections.abc import Callable, Iterator
from dataclasses import dataclass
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
