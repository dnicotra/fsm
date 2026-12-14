"""Every python-statemachine workaround lives here (see docs/notes/statemachine-api.md).

1. ``.when()`` on transitions: the library offers no hook to add methods to the
   ``TransitionList`` objects created by ``State.to``. :class:`StateNamespace` (the class
   body namespace of a ``DistributedStateMachine``) re-classes each plain ``State``
   assigned in the body to :class:`DistState`, whose builders return
   :class:`WhenTransitionList`. No library code is modified.
2. Predicate objects as ``cond=`` callables: the library expects function-like objects
   (``__name__``, ``__qualname__``, ``__code__``); :class:`FunctionLike` provides them.
3. Finding which instance attributes the library will call as actions, so the runtime can
   run the synchronous ones in a thread pool (:func:`action_callback_names`). This reads
   the class' callback specs, which are not public API.
4. Readable names for predicate guards in diagrams (:func:`label_predicate_guards`), also
   through the callback specs.
"""

from __future__ import annotations

import inspect
import itertools
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from statemachine import State
from statemachine.transition_list import TransitionList

if TYPE_CHECKING:
    from .rules import Predicate

__all__ = [
    "DistState",
    "FunctionLike",
    "StateNamespace",
    "WhenTransitionList",
    "action_callback_names",
    "when",
]


class WhenTransitionList(TransitionList):
    """A ``TransitionList`` that can be marked automatic with :meth:`when`."""

    fsm_when: Predicate | None = None

    def when(self, predicate: Predicate) -> WhenTransitionList:
        """Fire these transitions automatically whenever ``predicate`` holds while the
        machine is in one of their source states. Returns ``self``."""
        from .rules import Predicate as _Predicate

        if not isinstance(predicate, _Predicate):
            raise TypeError(f".when() expects a predicate, got {predicate!r}")
        self.fsm_when = predicate
        return self

    def __or__(self, other: Any) -> WhenTransitionList:
        result = WhenTransitionList(self.transitions)
        result.add_transitions(other)
        return result


def when(transitions: TransitionList, predicate: Predicate) -> WhenTransitionList:
    """Function form of ``.when()``: ``trip = when(on.to(fault), current.above(2))``.

    Works on any ``TransitionList``, including ones built inside nested state bodies.
    """
    wtl = (
        transitions
        if isinstance(transitions, WhenTransitionList)
        else WhenTransitionList(transitions.transitions)
    )
    return wtl.when(predicate)


class _WhenBuilder:
    """Wraps the library's ``_ToState``/``_FromState`` builders."""

    def __init__(self, builder: Any) -> None:
        self._builder = builder

    def _wrap(self, tl: TransitionList) -> WhenTransitionList:
        return WhenTransitionList(tl.transitions)

    def __call__(self, *states: Any, **kwargs: Any) -> WhenTransitionList:
        return self._wrap(self._builder(*states, **kwargs))

    def itself(self, **kwargs: Any) -> WhenTransitionList:
        return self._wrap(self._builder.itself(**kwargs))

    def any(self, **kwargs: Any) -> WhenTransitionList:
        return self._wrap(self._builder.any(**kwargs))


class DistState(State):
    """A ``State`` whose ``to``/``from_`` builders return :class:`WhenTransitionList`.

    Users may import it as ``fsm.State``; plain ``statemachine.State``
    instances in a ``DistributedStateMachine`` body are converted automatically.
    """

    @property
    def to(self) -> _WhenBuilder:  # type: ignore[override]
        return _WhenBuilder(State.to.fget(self))  # type: ignore[attr-defined]

    @property
    def from_(self) -> _WhenBuilder:  # type: ignore[override]
        return _WhenBuilder(State.from_.fget(self))  # type: ignore[attr-defined]


class StateNamespace(dict[str, Any]):
    """Class-body namespace that upgrades plain ``State`` objects to :class:`DistState`."""

    def __setitem__(self, key: str, value: Any) -> None:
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
    """
    from .rules import Predicate

    for specs in _all_spec_lists(cls):
        for spec in specs:
            if isinstance(spec.func, Predicate):
                spec.attr_name = spec.func.describe()


def action_callback_names(cls: type) -> list[str]:
    """Names of synchronous methods of ``cls`` that the library will call as actions
    (enter/exit/before/on/after/validators), resolved by name.

    Guards (``cond``/``unless``) are not included: they must stay quick and synchronous.
    """
    names: set[str] = set()
    for specs in _all_spec_lists(cls):
        for spec in specs:
            if spec.group.name not in _ACTION_GROUPS:
                continue
            name = spec.attr_name
            if not isinstance(name, str) or not name:
                continue
            func = inspect.getattr_static(cls, name, None)
            if inspect.isfunction(func) and not inspect.iscoroutinefunction(func):
                names.add(name)
    return sorted(names)


def make_offloaded(method: Callable[..., Any], runner: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap bound sync ``method`` into an async function with the same signature that
    executes it through ``runner(fn, *args, **kwargs)`` (an awaitable thread-pool call)."""

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        return await runner(method, *args, **kwargs)

    wrapper.__name__ = method.__name__
    wrapper.__qualname__ = getattr(method, "__qualname__", method.__name__) + ".<offloaded>"
    wrapper.__doc__ = method.__doc__
    wrapper.__signature__ = inspect.signature(method)  # type: ignore[attr-defined]
    return wrapper
