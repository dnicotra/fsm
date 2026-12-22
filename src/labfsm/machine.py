"""``DistributedStateMachine`` and the domain registry.

A ``DistributedStateMachine`` *is* a python-statemachine ``StateMachine``: without a
runtime it behaves exactly like one. Hosted by a runtime it additionally publishes its
state and parameters, polls its readers (``read_*`` methods), serves commands, evaluates ``.when()``
rules, and runs synchronous action callbacks in its own worker thread.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
import threading
import time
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
from .arguments import EventSignature, collect_event_signatures
from .errors import CommandInterrupted
from .params import Param, Setting, check_states, param_state
from .proxies import (
    ChildProxy,
    ChildrenProxy,
    PeerProxy,
    Relationship,
)
from .readers import Reader, collect_readers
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

log = logging.getLogger("labfsm.machine")

R = TypeVar("R")


# -- registry ---------------------------------------------------------------------------------


class MachineRegistry:
    """The explicit registry of machine classes declared with ``domain=``.

    This is the only global mutable state of the package. Tests get a fresh registry via
    the ``fsm_registry`` fixture (see :mod:`labfsm.testing`).
    """

    def __init__(self) -> None:
        """Create an empty registry."""
        self._classes: dict[str, type[DistributedStateMachine]] = {}

    def register(self, cls: type[DistributedStateMachine]) -> None:
        """Register ``cls`` under its default full name (later definitions win).

        Args:
            cls: A machine class; ignored if it has no domain.
        """
        if cls.fsm_domain is None:
            return
        self._classes[cls.fsm_default_name()] = cls

    def classes(self, domain: str | None = None) -> list[type[DistributedStateMachine]]:
        """Registered classes, optionally filtered by domain.

        Args:
            domain: Keep only the classes of this domain (``None``: all).
        """
        return [c for c in self._classes.values() if domain is None or c.fsm_domain == domain]

    def get(self, name: str) -> type[DistributedStateMachine]:
        """Class registered under full name ``name``.

        Args:
            name: Full name, ``"DOMAIN::name"``.
        """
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
        """Restore contents saved with :meth:`save`.

        Args:
            saved: What :meth:`save` returned.
        """
        self._classes = dict(saved)


registry = MachineRegistry()


# -- instance specs ---------------------------------------------------------------------------


@dataclass
class MachineSpec:
    """How to build one hosted machine: class, instance name, constructor kwargs."""

    cls: type[DistributedStateMachine]
    """The machine class."""
    name: str | None = None
    """Instance name (``None``: the class's default name)."""
    kwargs: dict[str, Any] = field(default_factory=dict)
    """Keyword arguments of the constructor."""
    domain: str | None = None
    """Domain to host it in (``None``: the class's domain)."""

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
    """Describe one hosted instance: ``instance(HVChannel, name="ch03", channel=3)``.

    Args:
        cls: The machine class.
        name: Instance name (default: the class's ``name=`` keyword, or its name).
        domain: Domain to host it in (default: the class's ``domain=`` keyword).
        **kwargs: Passed to the class constructor.
    """
    return MachineSpec(cls, name, kwargs, domain)


def as_spec(item: MachineSpec | type[DistributedStateMachine]) -> MachineSpec:
    """Accept a class or a :class:`MachineSpec`.

    Args:
        item: A machine class (hosted under its default name) or a spec.
    """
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
        """
        Args:
            machine: The machine.
            host: The runtime host of the machine, or ``None`` when it is not hosted.
            name: Full name of the machine.
        """
        self.machine = machine
        self.host = host
        self.name = name
        self._proxies: dict[str, Any] = {}

    def token(self) -> str | None:
        """Owner token to attach to commands this machine sends to its children."""
        return None if self.host is None else self.host.effective_owner()

    def is_excluded(self, child: str) -> bool:
        """Whether this machine excluded ``child``.

        Args:
            child: Full name of the child.
        """
        return self.host is not None and child in self.host.excluded

    def proxy(self, rel: Relationship) -> Any:
        """The instance-level proxy for relationship ``rel`` (cached).

        Args:
            rel: A relationship declared on the machine's class.
        """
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
    """Return the machine's :class:`MachineBinding` (creating an unhosted one).

    Args:
        machine: A machine instance.
    """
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

    Args:
        machine: The machine that has the parameter.
        name: Parameter name.
        value: New value, already coerced to the parameter's type.
        quality: ``"ok"``, ``"error"``, or ``"inactive"`` (not polled in this state).
        error: Error message when quality is ``"error"``, else ``None``.
        packed: ``value`` already encoded, if done.
        changed: Whether ``value`` differs from the last one, if already compared.
        large: Keep the value encoded only (``packed`` is then required).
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
    if host is not None:
        host.sync_polling()  # a value assigned on entering a state is not marked inactive after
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
    parameters, their readers, relationships and rules."""

    @classmethod
    def __prepare__(
        mcs, cls_name: str, bases: tuple[type, ...], /, **kwargs: Any
    ) -> StateNamespace:
        """Use a namespace that upgrades plain ``State`` objects to labfsm states.

        Args:
            cls_name: Name of the class being defined.
            bases: Its base classes.
            **kwargs: Class keywords (``domain=``, ``name=``).
        """
        return StateNamespace()

    def __new__(
        mcs, cls_name: str, bases: tuple[type, ...], namespace: dict[str, Any], /, **kwargs: Any
    ) -> DistributedMeta:
        # positional-only: `name=` is a class keyword of DistributedStateMachine
        """Create the class (the arguments are positional-only, so that ``name=`` stays free).

        Args:
            cls_name: Name of the class being defined.
            bases: Its base classes.
            namespace: Its body.
            **kwargs: Class keywords (``domain=``, ``name=``).
        """
        return super().__new__(mcs, cls_name, bases, dict(namespace), **kwargs)

    def __init__(
        cls, cls_name: str, bases: tuple[type, ...], namespace: dict[str, Any], /, **kwargs: Any
    ) -> None:
        """Collect the class's parameters, readers, relationships and rules, and register it.

        Args:
            cls_name: Name of the class being defined.
            bases: Its base classes.
            namespace: Its body.
            **kwargs: Class keywords (``domain=``, ``name=``).
        """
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
        interrupting: set[str] = set(getattr(cls, "fsm_interrupting", ()))
        order = len(rules)
        for key, value in namespace.items():
            if isinstance(value, Param):
                params[key] = value
            elif isinstance(value, Relationship):
                rels[key] = value
            elif isinstance(value, WhenTransitionList):
                if value.fsm_interrupts:
                    interrupting.add(key)
                for part in value.fsm_parts:
                    rules.append(
                        Rule(
                            event=key,
                            sources=frozenset(t.source.id for t in part.transitions),
                            predicate=part.predicate,
                            order=order,
                            interrupt=part.interrupt,
                        )
                    )
                    order += 1
        for attr in list(params) + list(rels):
            if attr in namespace and hasattr(StateMachine, attr):
                raise InvalidDefinition(
                    f"{name}.{attr}: the name is used by python-statemachine; rename it"
                )
        for key, param in params.items():
            if isinstance(param, Setting):
                check_states(cls, key, "allowed_in", param.allowed_in)
        cls.fsm_params = params
        cls.fsm_readers = collect_readers(cls, params)
        cls.fsm_relationships = rels
        cls.fsm_rules = rules
        cls.fsm_interrupting = frozenset(interrupting)
        cls.fsm_event_args = collect_event_signatures(cls) if cls.states else {}
        for rule in rules:
            signature = cls.fsm_event_args.get(rule.event, EventSignature(rule.event))
            for source in sorted(rule.sources):
                needed = signature.required.get(source)
                if needed:
                    raise InvalidDefinition(
                        f"{name}.{rule.event}: a .when() rule sends no arguments, but from "
                        f"{source!r} this event needs {min(needed)!r}: give it a default"
                    )
        registry.register(cls)  # type: ignore[arg-type]


class DistributedStateMachine(StateMachine, metaclass=DistributedMeta):
    """A python-statemachine ``StateMachine`` that can be hosted in a distributed tree.

    Class keywords:
        domain: the domain this machine belongs to (required to host it).
        name: default instance name (default: the class name). The full name is
            ``"DOMAIN::name"``.

    Conventions: a :class:`~labfsm.Monitored` ``x`` is read by ``read_x()``, or together
    with others by a method decorated with :func:`~labfsm.reads`; a
    :class:`~labfsm.Setting` ``x`` is written by ``write_x(value)``. The parameters of an
    event's callbacks (``on_start(self, run: int)``) are the event's arguments: a runtime
    refuses an event sent without them, or with invalid ones, before it starts. Synchronous
    callbacks, readers and writers run in the machine's worker thread when hosted.
    """

    fsm_domain: ClassVar[str | None] = None
    fsm_basename: ClassVar[str] = ""
    fsm_params: ClassVar[dict[str, Param[Any]]] = {}
    fsm_readers: ClassVar[dict[str, Reader]] = {}
    """The methods polled to read the parameters, by name."""
    fsm_relationships: ClassVar[dict[str, Relationship]] = {}
    fsm_rules: ClassVar[list[Rule]] = []
    fsm_interrupting: ClassVar[frozenset[str]] = frozenset()
    """Events marked ``.interrupts()``."""
    fsm_event_args: ClassVar[dict[str, EventSignature]] = {}
    """The arguments of each event, collected from the callbacks it runs."""

    def __init_subclass__(
        cls, domain: str | None = None, name: str | None = None, **kwargs: Any
    ) -> None:
        """Record the class keywords ``domain=`` and ``name=`` (see the class docstring).

        Args:
            domain: Domain of the class's machines.
            name: Default instance name (default: the class name).
            **kwargs: Passed on to ``super().__init_subclass__``.
        """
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
        """Construct the machine, binding it to the domain that hosts it, if any.

        When hosted and no ``model`` is given, :meth:`fsm_resume` picks the starting state.

        Args:
            *args: Passed on to python-statemachine's ``StateMachine``.
            **kwargs: Passed on to python-statemachine's ``StateMachine``.
        """
        hosting = _HOSTING.get()
        if hosting is not None:
            self.__dict__["_fsm_binding"] = MachineBinding(self, hosting.host, hosting.name)
            host = hosting.host
            for attr in action_callback_names(type(self), include_async=True):
                if attr in self.__dict__:
                    continue
                method = getattr(self, attr)
                self.__dict__[attr] = make_offloaded(method, host.run_callback)
            if not args and "model" not in kwargs:
                model = _resume_model(self, host, kwargs.get("state_field", "state"))
                if model is not None:
                    kwargs["model"] = model
        else:
            binding(self)
        super().__init__(*args, **kwargs)

    # -- lifecycle hooks (override them) --------------------------------------------------

    def fsm_resume(self) -> str | None:
        """Override to start a hosted machine in the state its hardware is in.

        Called once, while the machine is constructed — after your ``__init__`` opened the
        instrument, from ``super().__init__()`` — so it must be a plain ``def`` (it may
        block). Return the id of the state to start in (``"on"``), or ``None`` for the
        initial state. A resumed machine starts in that state **without** running its
        entry callbacks: the hardware is already there. If it raises, or returns an
        unknown state, the machine starts in its initial state and the error is logged.

        The default returns ``None``: the machine starts in its initial state and runs its
        entry callbacks, as on a first start. Not called outside a runtime.
        """
        return None

    def fsm_shutdown(self) -> Any:
        """Override to leave the hardware in a safe state when the process stops normally
        (Ctrl+C, ``SIGTERM``, closing the tree).

        Called once, after the machine stopped taking commands, its running command was
        interrupted and its polling stopped; a plain ``def`` runs in the worker thread, an
        ``async def`` on the event loop. It does not change the state (nobody would see
        it): call the driver directly. The runtime waits for it up to its
        ``shutdown_timeout`` (10 s by default). Not called after a crash, nor outside a
        runtime. The default does nothing.
        """
        return None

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

    @property
    def fsm_interrupted(self) -> bool:
        """Whether the command whose callback is running has been interrupted.

        A blocking (synchronous) callback runs in the worker thread and cannot be cut
        short from outside: a long one should check this flag between steps, or wait
        with :meth:`fsm_sleep`, and return early. Always ``False`` outside a command.
        """
        token = _INTERRUPT.get()
        return token is not None and token.is_set()

    def fsm_sleep(self, seconds: float) -> None:
        """Sleep in a blocking callback, waking at once if the command is interrupted.

        Raises :class:`~labfsm.errors.CommandInterrupted` when interrupted. Use it instead of
        ``time.sleep`` in long synchronous callbacks (ramps, settling waits) so that an
        interruption takes effect without waiting for the sleep to end. In ``async``
        callbacks use ``asyncio.sleep``: they are cancelled directly.

        Args:
            seconds: How long to sleep.
        """
        token = _INTERRUPT.get()
        host = binding(self).host
        if host is not None and host.on_worker_thread():
            host.sleep_in_thread(seconds, token)  # serves parameter reads meanwhile
            return
        if token is None:
            time.sleep(seconds)
            return
        if token.wait(seconds):
            raise CommandInterrupted(f"{self.fsm_name}: command interrupted")

    async def run_blocking(self, fn: Callable[..., R], *args: Any, **kwargs: Any) -> R:
        """Run blocking ``fn(*args, **kwargs)`` in this machine's worker thread
        (or a default thread when not hosted) without blocking the event loop.

        Args:
            fn: The blocking function.
            *args: Its positional arguments.
            **kwargs: Its keyword arguments.
        """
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


_INTERRUPT: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "fsm_interrupt", default=None
)
"""Interrupt flag of the command being run in this context (task or worker thread)."""


def set_interrupt_token(token: threading.Event | None) -> None:
    """Bind the interrupt flag read by ``fsm_interrupted``/``fsm_sleep`` in this context.

    Args:
        token: The flag set when the running command is interrupted, or ``None``.
    """
    _INTERRUPT.set(token)


def _resume_model(machine: DistributedStateMachine, host: MachineHost, field: str) -> Any:
    """Ask ``machine.fsm_resume()`` where to start; a python-statemachine model already in
    that state (the library then skips the initial entry), or ``None``."""
    cls = type(machine)
    hook = cls.fsm_resume
    if hook is DistributedStateMachine.fsm_resume:
        return None
    if inspect.iscoroutinefunction(hook):
        raise TypeError(f"{cls.__name__}.fsm_resume() must be a plain def (it runs in __init__)")
    try:
        state_id = machine.fsm_resume()
    except Exception as err:
        host.log("error", f"fsm_resume() failed ({type(err).__name__}: {err}); initial state")
        return None
    if state_id is None:
        return None
    state = next((s for s in cls.states_map.values() if s.id == state_id), None)
    if state is None or state.parent is not None or not state.is_atomic:
        host.log(
            "error",
            f"fsm_resume() returned {state_id!r}, not a top-level atomic state; initial state",
        )
        return None
    from statemachine.model import Model

    model = Model()  # type: ignore[no-untyped-call]
    setattr(model, field, state.value)
    host.resumed = True
    return model


def hosting(host: MachineHost, name: str) -> contextvars.Token[_Hosting | None]:
    """Enter the hosting context used while constructing a hosted machine.

    Args:
        host: The runtime host that constructs the machine.
        name: Full name of the machine.
    """
    return _HOSTING.set(_Hosting(host, name))


def end_hosting(token: contextvars.Token[_Hosting | None]) -> None:
    """Leave the hosting context.

    Args:
        token: What :func:`hosting` returned.
    """
    _HOSTING.reset(token)


def relationships_targets(cls: type[DistributedStateMachine]) -> Iterable[tuple[str, str]]:
    """``(kind, full_name)`` of every relationship target of ``cls``.

    Args:
        cls: The machine class.
    """
    for rel in cls.fsm_relationships.values():
        for n in rel.names:
            yield rel.kind, n
