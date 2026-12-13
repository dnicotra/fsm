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
from collections.abc import Awaitable, Callable, Sequence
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

log = logging.getLogger("statemachine_dist.rules")

MAX_AUTOMATIC_TRANSITIONS = 32
"""Loop guard: automatic transitions allowed per external trigger."""


class Predicate(FunctionLike):
    """Boolean condition over a machine instance."""

    def __init__(self) -> None:
        self._init_function_like("pred")

    def evaluate(self, machine: Any) -> bool:
        """Return the predicate's truth value for ``machine``."""
        raise NotImplementedError

    def __call__(self, machine: Any) -> bool:
        return bool(self.evaluate(machine))

    def __or__(self, other: Predicate) -> Predicate:
        return _Any([self, _as_predicate(other)])

    def __and__(self, other: Predicate) -> Predicate:
        return _All([self, _as_predicate(other)])

    def __invert__(self) -> Predicate:
        return _Not(self)

    def __bool__(self) -> bool:
        raise TypeError(
            "A predicate has no truth value at class level; combine predicates with "
            "| & ~ (not 'or', 'and', 'not')"
        )

    def describe(self) -> str:
        """Human-readable form, used in logs."""
        return type(self).__name__


def _as_predicate(value: Any) -> Predicate:
    if not isinstance(value, Predicate):
        raise TypeError(f"expected a predicate, got {value!r}")
    return value


class _Any(Predicate):
    def __init__(self, parts: Sequence[Predicate]) -> None:
        super().__init__()
        self.parts = list(parts)

    def evaluate(self, machine: Any) -> bool:
        return any(p.evaluate(machine) for p in self.parts)

    def describe(self) -> str:
        return "(" + " | ".join(p.describe() for p in self.parts) + ")"


class _All(Predicate):
    def __init__(self, parts: Sequence[Predicate]) -> None:
        super().__init__()
        self.parts = list(parts)

    def evaluate(self, machine: Any) -> bool:
        return all(p.evaluate(machine) for p in self.parts)

    def describe(self) -> str:
        return "(" + " & ".join(p.describe() for p in self.parts) + ")"


class _Not(Predicate):
    def __init__(self, inner: Predicate) -> None:
        super().__init__()
        self.inner = inner

    def evaluate(self, machine: Any) -> bool:
        return not self.inner.evaluate(machine)

    def describe(self) -> str:
        return f"~{self.inner.describe()}"


class Lambda(Predicate):
    """Wrap a plain ``fn(machine) -> bool`` as a predicate (escape hatch)."""

    def __init__(self, fn: Callable[[Any], bool], label: str | Callable[[], str] | None = None):
        super().__init__()
        self.fn = fn
        self.label = label or getattr(fn, "__name__", "lambda")

    def evaluate(self, machine: Any) -> bool:
        return bool(self.fn(machine))

    def describe(self) -> str:
        return self.label() if callable(self.label) else str(self.label)


# -- relationship predicates --------------------------------------------------------------


class StateIs(Predicate):
    """``rel.is_(*states)``: the related machine is in one of ``states``."""

    def __init__(self, rel: Relationship, states: Sequence[str]) -> None:
        super().__init__()
        self.rel = rel
        self.states = tuple(states)

    def evaluate(self, machine: Any) -> bool:
        proxy = self.rel.__get__(machine, type(machine))
        if proxy.excluded:
            return False
        return any(proxy.is_(s) for s in self.states)

    def describe(self) -> str:
        return f"{self.rel.attr}.is_({', '.join(map(repr, self.states))})"


class IsDead(Predicate):
    """``rel.is_dead()``: the related machine is DEAD."""

    def __init__(self, rel: Relationship) -> None:
        super().__init__()
        self.rel = rel

    def evaluate(self, machine: Any) -> bool:
        proxy = self.rel.__get__(machine, type(machine))
        return (not proxy.excluded) and proxy.is_dead()

    def describe(self) -> str:
        return f"{self.rel.attr}.is_dead()"


class ChildrenPredicate(Predicate):
    """``chans.any(s)`` / ``chans.all(s)`` / ``chans.none(s)`` over non-excluded members."""

    def __init__(self, rel: Relationship, mode: str, states: Sequence[str]) -> None:
        super().__init__()
        self.rel = rel
        self.mode = mode
        self.states = tuple(states)

    def evaluate(self, machine: Any) -> bool:
        group = self.rel.__get__(machine, type(machine))
        fn = getattr(group, self.mode)
        return bool(fn(*self.states))

    def describe(self) -> str:
        return f"{self.rel.attr}.{self.mode}({', '.join(map(repr, self.states))})"


class CountExpr:
    """``chans.count("on")`` at class level; compare it to build a predicate."""

    def __init__(self, rel: Relationship, states: Sequence[str]) -> None:
        self.rel = rel
        self.states = tuple(states)

    def _cmp(self, op: Callable[[int, int], bool], sym: str, n: int) -> Predicate:
        rel, states = self.rel, self.states

        def fn(machine: Any) -> bool:
            return op(rel.__get__(machine, type(machine)).count(*states), n)

        return Lambda(fn, f"{rel.attr}.count({states!r}) {sym} {n}")

    def __ge__(self, n: int) -> Predicate:
        return self._cmp(operator.ge, ">=", n)

    def __gt__(self, n: int) -> Predicate:
        return self._cmp(operator.gt, ">", n)

    def __le__(self, n: int) -> Predicate:
        return self._cmp(operator.le, "<=", n)

    def __lt__(self, n: int) -> Predicate:
        return self._cmp(operator.lt, "<", n)

    def __eq__(self, n: object) -> Predicate:  # type: ignore[override]
        assert isinstance(n, int)
        return self._cmp(operator.eq, "==", n)

    def __ne__(self, n: object) -> Predicate:  # type: ignore[override]
        assert isinstance(n, int)
        return self._cmp(operator.ne, "!=", n)

    __hash__ = None  # type: ignore[assignment]


# -- parameter predicates -----------------------------------------------------------------


class ParamPredicates:
    """Mixin providing ``above/below/between/equals/outside_limits`` on parameter refs.

    Subclasses implement :meth:`_read` returning ``(value, quality, limits)``.
    """

    label: str

    def _read(self, machine: Any) -> tuple[Any, str, tuple[float, float] | None]:
        raise NotImplementedError

    def _pred(
        self, test: Callable[[Any, tuple[float, float] | None], bool], text: str
    ) -> Predicate:
        reader = self._read

        def fn(machine: Any) -> bool:
            value, quality, limits = reader(machine)
            if quality != "ok" or value is None:
                return False
            try:
                return bool(test(value, limits))
            except TypeError:
                return False

        return Lambda(fn, lambda: f"{self.label}.{text}")

    def above(self, x: float) -> Predicate:
        """Value strictly greater than ``x``."""
        return self._pred(lambda v, _: v > x, f"above({x!r})")

    def below(self, x: float) -> Predicate:
        """Value strictly lower than ``x``."""
        return self._pred(lambda v, _: v < x, f"below({x!r})")

    def between(self, a: float, b: float) -> Predicate:
        """``a <= value <= b``."""
        return self._pred(lambda v, _: a <= v <= b, f"between({a!r}, {b!r})")

    def equals(self, x: Any) -> Predicate:
        """Value equal to ``x``."""
        return self._pred(lambda v, _: v == x, f"equals({x!r})")

    def outside_limits(self) -> Predicate:
        """Value outside the parameter's declared ``limits``."""

        def test(v: Any, limits: tuple[float, float] | None) -> bool:
            return limits is not None and not (limits[0] <= v <= limits[1])

        return self._pred(test, "outside_limits()")


class OwnParamRef(ParamPredicates):
    """A parameter of the machine itself (``current.above(2.0)`` in the class body)."""

    def __init__(self, param: Param[Any]) -> None:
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


class RuleEngine:
    """Evaluates a machine's rules in declaration order, one firing per cycle."""

    def __init__(self, rules: Sequence[Rule], limit: int = MAX_AUTOMATIC_TRANSITIONS) -> None:
        self.rules = sorted(rules, key=lambda r: r.order)
        self.limit = limit

    def enabled(self, machine: Any, active: set[str]) -> Rule | None:
        """First rule whose source is active and whose predicate holds, or ``None``."""
        for rule in self.rules:
            if rule.sources & active:
                try:
                    ok = rule.predicate.evaluate(machine)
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
        (``False`` when a guard rejected it). Returns the fired events.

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
                    ok = rule.predicate.evaluate(machine)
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
