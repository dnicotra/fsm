"""Predicates and the ``.when()`` rule engine.

A :class:`Predicate` is built at class-definition time from relationship and parameter
descriptors (``psu.is_("fault")``, ``current.above(2.0)``, ``chans.any("tripped")``) and
evaluated against a machine *instance*. Predicates compose with ``|``, ``&`` and ``~`` and
work both as ``cond=`` guards and in ``.when(...)``.

Evaluation never fires on stale information: a relationship whose state is ``UNKNOWN``
matches no state, and a parameter whose quality is not ``"ok"`` satisfies no comparison.
"""

from __future__ import annotations

import logging
import operator
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ._compat import FunctionLike
from .errors import RuleLoopError

if TYPE_CHECKING:
    from .params import Param
    from .proxies import Relationship

__all__ = [
    "MAX_AUTOMATIC_TRANSITIONS",
    "ParamPredicates",
    "Predicate",
    "Rule",
    "RuleEngine",
]

log = logging.getLogger("labfsm.rules")

MAX_AUTOMATIC_TRANSITIONS = 32
"""Loop guard: automatic transitions allowed per external trigger."""


Truth = bool | None
"""Three-valued truth: ``None`` means *unknown* (stale or missing information)."""


class Predicate(FunctionLike):
    """Condition over a machine instance, in three-valued (Kleene) logic.

    :meth:`evaluate` returns ``True``, ``False`` or ``None`` (unknown: the information it
    needs is stale — a relationship ``UNKNOWN``, a parameter with quality ``stale``,
    ``error`` or ``inactive``). ``|``, ``&`` and ``~`` follow Kleene logic, so ``~p`` is
    unknown when ``p`` is. Rules fire, and guards pass, only on a definite ``True``.
    """

    def __init__(self) -> None:
        """Make the predicate usable as a python-statemachine condition (``cond=``)."""
        self._init_function_like("pred")

    def evaluate(self, machine: Any) -> Truth:
        """Return ``True``, ``False`` or ``None`` (unknown) for ``machine``.

        Args:
            machine: The machine to evaluate on.
        """
        raise NotImplementedError

    def __call__(self, machine: Any) -> bool:
        """Whether the predicate is definitely ``True`` for ``machine`` (unknown is ``False``).

        Args:
            machine: The machine to evaluate on.
        """
        return self.evaluate(machine) is True

    def __or__(self, other: Predicate) -> Predicate:
        """``p | q``: Kleene OR (true if either is true, unknown if neither is but one is unknown).

        Args:
            other: The other predicate.
        """
        return _Any([self, _as_predicate(other)])

    def __and__(self, other: Predicate) -> Predicate:
        """``p & q``: Kleene AND (false if either is false, unknown if neither is but one is
        unknown).

        Args:
            other: The other predicate.
        """
        return _All([self, _as_predicate(other)])

    def __invert__(self) -> Predicate:
        """``~p``: Kleene NOT (unknown stays unknown)."""
        return _Not(self)

    def __bool__(self) -> bool:
        """Always raise: ``or``, ``and`` and ``not`` would not build a predicate.

        Raises:
            TypeError: always; combine predicates with ``|``, ``&`` and ``~``.
        """
        raise TypeError(
            "A predicate has no truth value at class level; combine predicates with "
            "| & ~ (not 'or', 'and', 'not')"
        )

    def describe(self) -> str:
        """Human-readable form, used in logs."""
        return type(self).__name__


def kleene_or(values: Iterable[Truth]) -> Truth:
    """True if any is True, else unknown if any is unknown, else False.

    Args:
        values: Three-valued truths.
    """
    unknown = False
    for v in values:
        if v is True:
            return True
        if v is None:
            unknown = True
    return None if unknown else False


def kleene_and(values: Iterable[Truth]) -> Truth:
    """False if any is False, else unknown if any is unknown, else True.

    Args:
        values: Three-valued truths.
    """
    unknown = False
    for v in values:
        if v is False:
            return False
        if v is None:
            unknown = True
    return None if unknown else True


def kleene_not(value: Truth) -> Truth:
    """Negation; unknown stays unknown.

    Args:
        value: A three-valued truth.
    """
    return None if value is None else not value


def _as_predicate(value: Any) -> Predicate:
    if not isinstance(value, Predicate):
        raise TypeError(f"expected a predicate, got {value!r}")
    return value


class _Any(Predicate):
    def __init__(self, parts: Sequence[Predicate]) -> None:
        super().__init__()
        self.parts = list(parts)

    def evaluate(self, machine: Any) -> Truth:
        return kleene_or(p.evaluate(machine) for p in self.parts)

    def describe(self) -> str:
        return "(" + " | ".join(p.describe() for p in self.parts) + ")"


class _All(Predicate):
    def __init__(self, parts: Sequence[Predicate]) -> None:
        super().__init__()
        self.parts = list(parts)

    def evaluate(self, machine: Any) -> Truth:
        return kleene_and(p.evaluate(machine) for p in self.parts)

    def describe(self) -> str:
        return "(" + " & ".join(p.describe() for p in self.parts) + ")"


class _Not(Predicate):
    def __init__(self, inner: Predicate) -> None:
        super().__init__()
        self.inner = inner

    def evaluate(self, machine: Any) -> Truth:
        return kleene_not(self.inner.evaluate(machine))

    def describe(self) -> str:
        return f"~{self.inner.describe()}"


class Lambda(Predicate):
    """Wrap ``fn(machine) -> bool | None`` as a predicate (escape hatch).

    ``uses`` names the machine's own parameters the function reads: if any of them is not
    of quality ``ok`` the predicate is unknown and ``fn`` is not called.
    """

    def __init__(
        self,
        fn: Callable[[Any], Truth],
        label: str | Callable[[], str] | None = None,
        uses: Sequence[str] = (),
    ) -> None:
        """
        Args:
            fn: Called with the machine; returns ``True``, ``False`` or ``None`` (unknown).
            label: Text used by :meth:`describe`, or a callable returning it (default: the
                function's name).
            uses: Names of the machine's own parameters ``fn`` reads.
        """
        super().__init__()
        self.fn = fn
        self.label = label or getattr(fn, "__name__", "lambda")
        self.uses = tuple(uses)

    def evaluate(self, machine: Any) -> Truth:
        """Unknown if a parameter in ``uses`` is not ``ok``; otherwise ``fn(machine)``.

        Args:
            machine: The machine to evaluate on.
        """
        if self.uses:
            from .params import param_state

            for name in self.uses:
                st = param_state(machine, name)
                if st.quality != "ok" or st.value is None:
                    return None
        result = self.fn(machine)
        return None if result is None else bool(result)

    def describe(self) -> str:
        """The label."""
        return self.label() if callable(self.label) else str(self.label)


# -- relationship predicates --------------------------------------------------------------

_UNKNOWN = "UNKNOWN"
_DEAD = "DEAD"


def _member_is(proxy: Any, states: Sequence[str]) -> Truth:
    """Three-valued ``proxy.is_(*states)``: unknown while the proxy is UNKNOWN (unless
    UNKNOWN itself is asked for)."""
    if proxy.state == _UNKNOWN and _UNKNOWN not in states:
        return None
    return bool(proxy.is_(*states))


class StateIs(Predicate):
    """``rel.is_(*states)``: the related machine is in one of ``states``.

    False for an excluded child; unknown while the related machine is UNKNOWN.
    """

    def __init__(self, rel: Relationship, states: Sequence[str]) -> None:
        """
        Args:
            rel: The relationship to the machine tested.
            states: State names, any of which makes the predicate true.
        """
        super().__init__()
        self.rel = rel
        self.states = tuple(states)

    def evaluate(self, machine: Any) -> Truth:
        """Whether the related machine of ``machine`` is in one of ``states``.

        Args:
            machine: The machine that holds the relationship.
        """
        proxy = self.rel.__get__(machine, type(machine))
        if proxy.excluded:
            return False
        return _member_is(proxy, self.states)

    def describe(self) -> str:
        """``rel.is_('on', ...)``."""
        return f"{self.rel.attr}.is_({', '.join(map(repr, self.states))})"


class IsDead(Predicate):
    """``rel.is_dead()``: the related machine is DEAD (unknown while UNKNOWN)."""

    def __init__(self, rel: Relationship) -> None:
        """
        Args:
            rel: The relationship to the machine tested.
        """
        super().__init__()
        self.rel = rel

    def evaluate(self, machine: Any) -> Truth:
        """Whether the related machine of ``machine`` is DEAD.

        Args:
            machine: The machine that holds the relationship.
        """
        proxy = self.rel.__get__(machine, type(machine))
        if proxy.excluded:
            return False
        if proxy.state == _UNKNOWN:
            return None
        return bool(proxy.is_dead())

    def describe(self) -> str:
        """``rel.is_dead()``."""
        return f"{self.rel.attr}.is_dead()"


class ChildrenPredicate(Predicate):
    """``chans.any(s)`` / ``chans.all(s)`` / ``chans.none(s)`` over non-excluded members,
    in three-valued logic."""

    def __init__(self, rel: Relationship, mode: str, states: Sequence[str]) -> None:
        """
        Args:
            rel: The :class:`~labfsm.Children` relationship.
            mode: ``"any"``, ``"all"`` or ``"none"``.
            states: State names a member is tested against.
        """
        super().__init__()
        self.rel = rel
        self.mode = mode
        self.states = tuple(states)

    def evaluate(self, machine: Any) -> Truth:
        """Combine the members' answers according to ``mode``.

        Args:
            machine: The machine that holds the relationship.
        """
        group = self.rel.__get__(machine, type(machine))
        values = [_member_is(m, self.states) for m in group.active]
        if self.mode == "any":
            return kleene_or(values)
        if self.mode == "all":
            return kleene_and(values)
        return kleene_not(kleene_or(values))  # none

    def describe(self) -> str:
        """``rel.any('on', ...)``."""
        return f"{self.rel.attr}.{self.mode}({', '.join(map(repr, self.states))})"


class CountExpr:
    """``chans.count("on")`` at class level; compare it to build a predicate.

    The comparison is decided only if it holds (or fails) whatever the UNKNOWN members'
    states turn out to be; otherwise it is unknown.
    """

    def __init__(self, rel: Relationship, states: Sequence[str]) -> None:
        """
        Args:
            rel: The :class:`~labfsm.Children` relationship.
            states: State names a member is counted in.
        """
        self.rel = rel
        self.states = tuple(states)

    def _cmp(self, op: Callable[[int, int], bool], sym: str, n: int) -> Predicate:
        rel, states = self.rel, self.states

        def fn(machine: Any) -> Truth:
            values = [_member_is(m, states) for m in rel.__get__(machine, type(machine)).active]
            known = sum(1 for v in values if v is True)
            unknown = sum(1 for v in values if v is None)
            outcomes = {op(c, n) for c in range(known, known + unknown + 1)}
            return outcomes.pop() if len(outcomes) == 1 else None

        return Lambda(fn, f"{rel.attr}.count({states!r}) {sym} {n}")

    def __ge__(self, n: int) -> Predicate:
        """Predicate: the count is ``>= n``.

        Args:
            n: The number to compare with.
        """
        return self._cmp(operator.ge, ">=", n)

    def __gt__(self, n: int) -> Predicate:
        """Predicate: the count is ``> n``.

        Args:
            n: The number to compare with.
        """
        return self._cmp(operator.gt, ">", n)

    def __le__(self, n: int) -> Predicate:
        """Predicate: the count is ``<= n``.

        Args:
            n: The number to compare with.
        """
        return self._cmp(operator.le, "<=", n)

    def __lt__(self, n: int) -> Predicate:
        """Predicate: the count is ``< n``.

        Args:
            n: The number to compare with.
        """
        return self._cmp(operator.lt, "<", n)

    def __eq__(self, n: object) -> Predicate:  # type: ignore[override]
        """Predicate: the count is ``== n``.

        Args:
            n: The number to compare with (an ``int``).
        """
        assert isinstance(n, int)
        return self._cmp(operator.eq, "==", n)

    def __ne__(self, n: object) -> Predicate:  # type: ignore[override]
        """Predicate: the count is ``!= n``.

        Args:
            n: The number to compare with (an ``int``).
        """
        assert isinstance(n, int)
        return self._cmp(operator.ne, "!=", n)

    __hash__ = None  # type: ignore[assignment]


# -- parameter predicates -----------------------------------------------------------------


class ParamPredicates:
    """Mixin providing ``above/below/between/equals/outside_limits/unreliable`` on
    parameter refs.

    Subclasses implement :meth:`_read` returning ``(value, quality, limits)``. A value
    whose quality is not ``ok`` makes the comparisons unknown; :meth:`unreliable` is what
    tells it apart.
    """

    label: str

    def _read(self, machine: Any) -> tuple[Any, str, tuple[float, float] | None]:
        raise NotImplementedError

    def _pred(
        self, test: Callable[[Any, tuple[float, float] | None], bool], text: str
    ) -> Predicate:
        reader = self._read

        def fn(machine: Any) -> Truth:
            value, quality, limits = reader(machine)
            if quality != "ok" or value is None:
                return None
            try:
                return bool(test(value, limits))
            except TypeError:
                return None

        return Lambda(fn, lambda: f"{self.label}.{text}")

    def above(self, x: float) -> Predicate:
        """Value strictly greater than ``x``.

        Args:
            x: The threshold.
        """
        return self._pred(lambda v, _: v > x, f"above({x!r})")

    def below(self, x: float) -> Predicate:
        """Value strictly lower than ``x``.

        Args:
            x: The threshold.
        """
        return self._pred(lambda v, _: v < x, f"below({x!r})")

    def between(self, a: float, b: float) -> Predicate:
        """``a <= value <= b``.

        Args:
            a: Lower bound (included).
            b: Upper bound (included).
        """
        return self._pred(lambda v, _: a <= v <= b, f"between({a!r}, {b!r})")

    def equals(self, x: Any) -> Predicate:
        """Value equal to ``x``.

        Args:
            x: The value to compare with.
        """
        return self._pred(lambda v, _: v == x, f"equals({x!r})")

    def outside_limits(self) -> Predicate:
        """Value outside the parameter's declared ``limits``."""

        def test(v: Any, limits: tuple[float, float] | None) -> bool:
            return limits is not None and not (limits[0] <= v <= limits[1])

        return self._pred(test, "outside_limits()")

    def unreliable(self) -> Predicate:
        """True when the reading cannot be trusted: its reader failed (quality
        ``error``), or its machine is DEAD.

        The comparisons are *unknown* on such a reading, so a rule on them does not fire
        when the sensor fails. Join this predicate to a trip so that it fails safe:
        ``trip = on.to(fault).when(current.above(2.0) | current.unreliable())`` trips when
        the current is too high *or* cannot be read.

        False while the value has simply not been read yet (just after start-up), while it
        is not polled in the machine's state (``polled_in``), and for an excluded child.
        Unknown only while a related machine is being resynchronised
        (``UNKNOWN``, usually milliseconds), so that a reconnection does not trip.
        """
        return Lambda(self._unreliable, lambda: f"{self.label}.unreliable()")

    def _unreliable(self, machine: Any) -> Truth:
        _, quality, _ = self._read(machine)
        return quality not in ("ok", "inactive")


class OwnParamRef(ParamPredicates):
    """A parameter of the machine itself (``current.above(2.0)`` in the class body)."""

    def __init__(self, param: Param[Any]) -> None:
        """
        Args:
            param: The parameter declared on the machine class.
        """
        self.param = param
        self.label = param.name

    def _read(self, machine: Any) -> tuple[Any, str, tuple[float, float] | None]:
        from .params import param_state

        st = param_state(machine, self.param.name)
        return st.value, st.quality, self.param.limits


# -- the rule engine ----------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    """An automatic transition: fire ``event`` when ``predicate`` holds in ``sources``."""

    event: str
    sources: frozenset[str]
    predicate: Predicate
    order: int
    interrupt: bool = True
    """Whether the rule interrupts a command whose callbacks are still running."""


class RuleEngine:
    """Evaluates a machine's rules in declaration order, one firing per cycle."""

    def __init__(self, rules: Sequence[Rule], limit: int = MAX_AUTOMATIC_TRANSITIONS) -> None:
        """
        Args:
            rules: The machine class's rules.
            limit: Automatic transitions allowed per external trigger before
                :class:`~labfsm.RuleLoopError`.
        """
        self.rules = sorted(rules, key=lambda r: r.order)
        self.limit = limit

    def enabled(self, machine: Any, active: set[str]) -> Rule | None:
        """First rule whose source is active and whose predicate holds, or ``None``.

        Args:
            machine: The machine.
            active: Ids of its active states.
        """
        for rule in self.rules:
            if rule.sources & active:
                try:
                    ok = rule.predicate.evaluate(machine) is True
                except Exception:
                    log.exception("predicate %s raised", rule.predicate.describe())
                    ok = False
                if ok:
                    return rule
        return None

    async def run(
        self,
        machine: Any,
        active: Callable[[], set[str]],
        fire: Callable[[Rule], Awaitable[bool]],
        name: str = "",
    ) -> list[str]:
        """Fire automatic transitions until none is enabled.

        ``fire(rule)`` sends the rule's event and returns whether a transition happened
        (``False`` when a guard rejected it, or a callback failed before it).
        Returns the fired events.

        Args:
            machine: The machine.
            active: Returns the ids of its active states (read again after each firing).
            fire: Sends a rule's event (see above).
            name: Machine name, for the error message.

        Raises:
            RuleLoopError: more than ``limit`` transitions fired for this trigger.
        """
        if not self.rules:
            return []
        fired: list[str] = []
        skipped: set[int] = set()
        while True:
            current = active()
            candidate = None
            for rule in self.rules:
                if rule.order in skipped or not (rule.sources & current):
                    continue
                try:
                    ok = rule.predicate.evaluate(machine) is True
                except Exception:
                    log.exception("%s: predicate %s raised", name, rule.predicate.describe())
                    ok = False
                if ok:
                    candidate = rule
                    break
            if candidate is None:
                return fired
            if len(fired) >= self.limit:
                msg = (
                    f"{name}: more than {self.limit} automatic transitions for one trigger "
                    f"(last events: {fired[-5:]}); stopping in state {sorted(current)}"
                )
                log.error(msg)
                raise RuleLoopError(msg)
            if await fire(candidate):
                fired.append(candidate.event)
                skipped.clear()
            else:
                skipped.add(candidate.order)
