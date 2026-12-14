"""``DistributedStateMachine`` and the domain registry.

A ``DistributedStateMachine`` *is* a python-statemachine ``StateMachine``: without a
runtime it behaves exactly like one. Hosted by a runtime it additionally publishes its
state and parameters, polls ``read_*`` methods, serves commands, evaluates ``.when()``
rules, and runs synchronous action callbacks in its own worker thread.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar

from statemachine import StateMachine
from statemachine.exceptions import InvalidDefinition
from statemachine.factory import StateMachineMetaclass
from statemachine.transition_list import TransitionList

from ._compat import (
    StateNamespace,
    WhenTransitionList,
    action_callback_names,
    label_predicate_guards,
    make_offloaded,
)
from .params import Param, param_state
from .proxies import (
    ChildProxy,
    ChildrenProxy,
    PeerProxy,
    Relationship,
)
from .rules import Rule

if TYPE_CHECKING:
    from .runtime import MachineHost

__all__ = [
    "DistributedStateMachine",
    "MachineRegistry",
    "MachineSpec",
    "binding",
    "instance",
    "registry",
]

log = logging.getLogger("fsm.machine")

R = TypeVar("R")


# -- registry ---------------------------------------------------------------------------------


class MachineRegistry:
    """The explicit registry of machine classes declared with ``domain=``.

    This is the only global mutable state of the package. Tests get a fresh registry via
    the ``fsm_registry`` fixture (see :mod:`fsm.testing`).
    """

    def __init__(self) -> None:
        self._classes: dict[str, type[DistributedStateMachine]] = {}

    def register(self, cls: type[DistributedStateMachine]) -> None:
        """Register ``cls`` under its default full name (later definitions win)."""
        if cls.fsm_domain is None:
            return
        self._classes[cls.fsm_default_name()] = cls

    def classes(self, domain: str | None = None) -> list[type[DistributedStateMachine]]:
        """Registered classes, optionally filtered by domain."""
        return [c for c in self._classes.values() if domain is None or c.fsm_domain == domain]

    def get(self, name: str) -> type[DistributedStateMachine]:
        """Class registered under full name ``name``."""
        return self._classes[name]

    def domains(self) -> list[str]:
        """Every domain with at least one registered class."""
        return sorted({c.fsm_domain for c in self._classes.values() if c.fsm_domain})

    def clear(self) -> None:
        """Forget every class."""
        self._classes.clear()

    def save(self) -> dict[str, type[DistributedStateMachine]]:
        """Copy of the current contents (for test isolation)."""
        return dict(self._classes)

    def restore(self, saved: dict[str, type[DistributedStateMachine]]) -> None:
        """Restore contents saved with :meth:`save`."""
        self._classes = dict(saved)


registry = MachineRegistry()


# -- instance specs ---------------------------------------------------------------------------


@dataclass
class MachineSpec:
    """How to build one hosted machine: class, instance name, constructor kwargs."""

    cls: type[DistributedStateMachine]
    name: str | None = None
    kwargs: dict[str, Any] = field(default_factory=dict)
    domain: str | None = None

    @property
    def full_name(self) -> str:
        """``DOMAIN::name``."""
        domain = self.domain or self.cls.fsm_domain
        if domain is None:
            raise ValueError(f"{self.cls.__name__} has no domain (use domain= in the class)")
        return f"{domain}::{self.name or self.cls.fsm_basename}"

    @property
    def domain_name(self) -> str:
        """The machine's domain."""
        return self.full_name.split("::", 1)[0]


def instance(
    cls: type[DistributedStateMachine],
    name: str | None = None,
    *,
    domain: str | None = None,
    **kwargs: Any,
) -> MachineSpec:
    """Describe one hosted instance: ``instance(HVChannel, name="ch03", channel=3)``."""
    return MachineSpec(cls, name, kwargs, domain)


def as_spec(item: MachineSpec | type[DistributedStateMachine]) -> MachineSpec:
    """Accept a class or a :class:`MachineSpec`."""
    if isinstance(item, MachineSpec):
        return item
    if isinstance(item, type) and issubclass(item, DistributedStateMachine):
        return MachineSpec(item)
    raise TypeError(f"expected a DistributedStateMachine class or instance(...), got {item!r}")


# -- hosting context --------------------------------------------------------------------------


@dataclass
class _Hosting:
    host: MachineHost
    name: str


_HOSTING: contextvars.ContextVar[_Hosting | None] = contextvars.ContextVar(
    "fsm_hosting", default=None
)


class MachineBinding:
    """Per-instance link to the runtime (or to nothing, for a plain local machine)."""

    def __init__(self, machine: DistributedStateMachine, host: MachineHost | None, name: str):
        self.machine = machine
        self.host = host
        self.name = name
        self._proxies: dict[str, Any] = {}

    def token(self) -> str | None:
        """Owner token to attach to commands this machine sends to its children."""
        return None if self.host is None else self.host.effective_owner()

    def is_excluded(self, child: str) -> bool:
        """Whether this machine excluded ``child``."""
        return self.host is not None and child in self.host.excluded

    def proxy(self, rel: Relationship) -> Any:
        """The instance-level proxy for relationship ``rel`` (cached)."""
        p = self._proxies.get(rel.attr)
        if p is not None:
            return p
        directory = None if self.host is None else self.host.runtime.directory

        def remote(name: str) -> Any:
            return None if directory is None else directory.get(name)

        if rel.kind == "peer":
            p = PeerProxy(remote(rel.names[0]), rel.names[0])
        elif rel.kind == "child":
            p = ChildProxy(
                remote(rel.names[0]), rel.names[0], self.name, self.token, self.is_excluded
            )
        else:
            p = ChildrenProxy(
                [
                    ChildProxy(remote(n), n, self.name, self.token, self.is_excluded)
                    for n in rel.names
                ]
            )
        self._proxies[rel.attr] = p
        return p


def binding(machine: Any) -> MachineBinding:
    """Return the machine's :class:`MachineBinding` (creating an unhosted one)."""
    b: MachineBinding | None = machine.__dict__.get("_fsm_binding")
    if b is None:
        b = MachineBinding(machine, None, type(machine).fsm_default_name())
        machine.__dict__["_fsm_binding"] = b
    return b


def publish_param(
    machine: Any,
    name: str,
    value: Any,
    quality: str,
    error: str | None,
    *,
    packed: bytes | None = None,
    changed: bool | None = None,
    large: bool = False,
) -> bool:
    """Record a new parameter value/quality; publish it if hosted. Returns whether it
    changed.

    ``packed`` (the value already encoded) and ``changed`` (already compared) let the
    runtime do that work for large values in the machine's worker thread; with ``large``
    the value is kept encoded only (``value`` is ignored). Safe to call from any thread:
    off the runtime's event loop the update is handed over to it.
    """
    host = binding(machine).host
    if host is not None and not host.on_loop():
        host.call_soon_threadsafe(
            lambda: publish_param(
                machine,
                name,
                value,
                quality,
                error,
                packed=packed,
                changed=changed,
                large=large,
            )
        )
        return True
    param: Param[Any] = type(machine).fsm_params[name]
    st = param_state(machine, name)
    if changed is None:
        changed = (
            st.too_large
            or st.quality != quality
            or st.error != error
            or param.changed(st.value, value)
        )
    if not changed:
        return False
    import time

    if large:
        st.value, st.packed, st.packed_only = None, packed, True
    elif (quality == "ok" or value is not None) and value is not st.value:
        st.value = value
        st.packed = packed  # None: encoded when published
        st.packed_only = False
    st.quality = quality  # type: ignore[assignment]
    st.error = error
    st.ts = time.time()
    if host is not None:
        host.param_changed(name)
    return True


# -- the metaclass and base class ---------------------------------------------------------------


_RESERVED_EVENT_NAMES = ("prepare",)
"""Names python-statemachine uses as class attributes (an event there breaks dispatch)."""


class DistributedMeta(StateMachineMetaclass):
    """Metaclass: accepts ``domain=``/``name=`` keywords, enables ``.when()`` and collects
    parameters, relationships and rules."""

    @classmethod
    def __prepare__(
        mcs, cls_name: str, bases: tuple[type, ...], /, **kwargs: Any
    ) -> StateNamespace:
        return StateNamespace()

    def __new__(
        mcs, cls_name: str, bases: tuple[type, ...], namespace: dict[str, Any], /, **kwargs: Any
    ) -> DistributedMeta:
        # positional-only: `name=` is a class keyword of DistributedStateMachine
        return super().__new__(mcs, cls_name, bases, dict(namespace), **kwargs)

    def __init__(
        cls, cls_name: str, bases: tuple[type, ...], namespace: dict[str, Any], /, **kwargs: Any
    ) -> None:
        name = cls_name
        for reserved in _RESERVED_EVENT_NAMES:
            value = namespace.get(reserved)
            if isinstance(value, TransitionList):
                raise InvalidDefinition(
                    f"{name}: an event cannot be called {reserved!r}: python-statemachine "
                    f"3.x uses that attribute internally (choose e.g. 'configure')"
                )
        super().__init__(cls_name, bases, dict(namespace))  # type: ignore[arg-type]
        if cls.states:
            label_predicate_guards(cls)
        params: dict[str, Param[Any]] = {}
        rels: dict[str, Relationship] = {}
        for base in reversed(cls.__mro__[1:]):
            params.update(getattr(base, "fsm_params", {}))
            rels.update(getattr(base, "fsm_relationships", {}))
        rules: list[Rule] = list(getattr(cls, "fsm_rules", []))
        order = len(rules)
        for key, value in namespace.items():
            if isinstance(value, Param):
                params[key] = value
            elif isinstance(value, Relationship):
                rels[key] = value
            elif isinstance(value, WhenTransitionList) and value.fsm_when is not None:
                rules.append(
                    Rule(
                        event=key,
                        sources=frozenset(t.source.id for t in value.transitions),
                        predicate=value.fsm_when,
                        order=order,
                    )
                )
                order += 1
        for attr in list(params) + list(rels):
            if attr in namespace and hasattr(StateMachine, attr):
                raise InvalidDefinition(
                    f"{name}.{attr}: the name is used by python-statemachine; rename it"
                )
        cls.fsm_params = params
        cls.fsm_relationships = rels
        cls.fsm_rules = rules
        registry.register(cls)  # type: ignore[arg-type]


class DistributedStateMachine(StateMachine, metaclass=DistributedMeta):
    """A python-statemachine ``StateMachine`` that can be hosted in a distributed tree.

    Class keywords:
        domain: the domain this machine belongs to (required to host it).
        name: default instance name (default: the class name). The full name is
            ``"DOMAIN::name"``.

    Conventions: a :class:`~fsm.Monitored` ``x`` is read by ``read_x()``; a
    :class:`~fsm.Setting` ``x`` is written by ``write_x(value)``. Synchronous
    callbacks, readers and writers run in the machine's worker thread when hosted.
    """

    fsm_domain: ClassVar[str | None] = None
    fsm_basename: ClassVar[str] = ""
    fsm_params: ClassVar[dict[str, Param[Any]]] = {}
    fsm_relationships: ClassVar[dict[str, Relationship]] = {}
    fsm_rules: ClassVar[list[Rule]] = []

    def __init_subclass__(
        cls, domain: str | None = None, name: str | None = None, **kwargs: Any
    ) -> None:
        super().__init_subclass__(**kwargs)
        if domain is not None:
            _check_token(domain, "domain")
            cls.fsm_domain = domain
        if name is not None:
            _check_token(name, "name")
        cls.fsm_basename = name or cls.__name__

    @classmethod
    def fsm_default_name(cls) -> str:
        """``DOMAIN::basename`` (or just the class name without a domain)."""
        return f"{cls.fsm_domain}::{cls.fsm_basename}" if cls.fsm_domain else cls.fsm_basename

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        hosting = _HOSTING.get()
        if hosting is not None:
            self.__dict__["_fsm_binding"] = MachineBinding(self, hosting.host, hosting.name)
            for attr in action_callback_names(type(self)):
                if attr in self.__dict__:
                    continue
                method = getattr(self, attr)
                self.__dict__[attr] = make_offloaded(method, self.run_blocking)
        else:
            binding(self)
        super().__init__(*args, **kwargs)

    # -- public helpers -------------------------------------------------------------------

    @property
    def fsm_name(self) -> str:
        """Full name ``DOMAIN::name`` of this instance."""
        return binding(self).name

    @property
    def active_state_ids(self) -> set[str]:
        """Ids of every active state."""
        return {s.id for s in self.configuration}

    @property
    def state_name(self) -> str:
        """Published form of the current configuration (comma-joined state ids)."""
        return ",".join(s.id for s in self.configuration)

    async def run_blocking(self, fn: Callable[..., R], *args: Any, **kwargs: Any) -> R:
        """Run blocking ``fn(*args, **kwargs)`` in this machine's worker thread
        (or a default thread when not hosted) without blocking the event loop."""
        host = binding(self).host
        call = functools.partial(fn, *args, **kwargs)
        if host is None:
            return await asyncio.to_thread(call)
        return await host.run_blocking(call)


def _check_token(value: str, what: str) -> None:
    if (
        not value
        or value.startswith("_")
        or any(c in value for c in ". *>:")
        or not value.isprintable()
    ):
        raise ValueError(f"invalid {what} {value!r}: no dots, spaces, ':', '*', '>' or leading '_'")


def hosting(host: MachineHost, name: str) -> contextvars.Token[_Hosting | None]:
    """Enter the hosting context used while constructing a hosted machine."""
    return _HOSTING.set(_Hosting(host, name))


def end_hosting(token: contextvars.Token[_Hosting | None]) -> None:
    """Leave the hosting context."""
    _HOSTING.reset(token)


def relationships_targets(cls: type[DistributedStateMachine]) -> Iterable[tuple[str, str]]:
    """``(kind, full_name)`` of every relationship target of ``cls``."""
    for rel in cls.fsm_relationships.values():
        for n in rel.names:
            yield rel.kind, n
