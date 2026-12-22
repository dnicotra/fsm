"""labfsm: hierarchical, distributed state machines built on python-statemachine.

A lightweight, pure-Python way to run hierarchical, distributed state machines with their
key parameters — for when Tango Controls or EPICS is too much.
"""

from __future__ import annotations

from statemachine.exceptions import TransitionNotAllowed

from ._compat import DistState as State
from ._compat import interrupts, when
from .arguments import Arg
from .errors import (
    ArgumentRejected,
    CommandInterrupted,
    CommandRejected,
    CommandTimeout,
    DistError,
    MachineDead,
    NotOwner,
    PayloadTooLarge,
    RemoteError,
    RuleLoopError,
    SettingRejected,
    UnknownMachine,
)
from .machine import DistributedStateMachine, MachineSpec, instance, registry
from .params import Monitored, Setting
from .proxies import DEAD, UNKNOWN, Child, Children, MachineHandle, Peer
from .readers import reads
from .rules import Lambda as predicate
from .rules import Predicate
from .runtime import DomainRuntime, ParameterChange
from .tree import Tree

__version__ = "1.0.0"

__all__ = [
    "DEAD",
    "UNKNOWN",
    "Arg",
    "ArgumentRejected",
    "Child",
    "Children",
    "CommandInterrupted",
    "CommandRejected",
    "CommandTimeout",
    "DistError",
    "DistributedStateMachine",
    "DomainRuntime",
    "MachineDead",
    "MachineHandle",
    "MachineSpec",
    "Monitored",
    "NotOwner",
    "ParameterChange",
    "PayloadTooLarge",
    "Peer",
    "Predicate",
    "RemoteError",
    "RuleLoopError",
    "Setting",
    "SettingRejected",
    "State",
    "TransitionNotAllowed",
    "Tree",
    "UnknownMachine",
    "__version__",
    "instance",
    "interrupts",
    "predicate",
    "reads",
    "registry",
    "when",
]
