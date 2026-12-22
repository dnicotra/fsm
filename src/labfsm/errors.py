"""Exceptions raised by labfsm.

Transition rejections keep the library's own type,
:class:`statemachine.exceptions.TransitionNotAllowed`, so user code catches the same
exception whether the target machine is local or remote.
"""

from __future__ import annotations

from statemachine.exceptions import TransitionNotAllowed

__all__ = [
    "ArgumentRejected",
    "BusUnreachable",
    "CommandInterrupted",
    "CommandRejected",
    "CommandTimeout",
    "DistError",
    "MachineDead",
    "NoResponders",
    "NotOwner",
    "PayloadTooLarge",
    "RemoteError",
    "RuleLoopError",
    "SettingRejected",
    "TransitionNotAllowed",
    "TransportClosed",
    "TransportError",
    "TransportTimeout",
    "UnknownMachine",
]


class DistError(Exception):
    """Base class for every labfsm specific error."""


class TransportError(DistError):
    """A transport operation failed."""


class TransportTimeout(TransportError):
    """A request got no reply in time."""


class NoResponders(TransportError):
    """Nobody serves the requested subject."""


class TransportClosed(TransportError):
    """The transport is closed or disconnected."""


class BusUnreachable(TransportClosed):
    """The first connection to the bus could not be made in time (see the
    ``initial_connect_timeout`` of :meth:`labfsm.Tree.connect`)."""

    def __init__(self, url: str) -> None:
        """
        Args:
            url: The NATS server URL that could not be reached.
        """
        super().__init__(f"cannot reach the NATS server at {url}")
        self.url = url


class PayloadTooLarge(TransportError, ValueError):
    """A message is larger than the bus accepts (``max_payload``; 1 MiB by default).

    Bulk data does not belong on the bus: send it out of band and publish a reference.
    """

    def __init__(self, size: int, limit: int, what: str = "message") -> None:
        """
        Args:
            size: Size of the encoded message, in bytes.
            limit: Largest size the bus accepts, in bytes.
            what: What was too large, for the error message.
        """
        super().__init__(
            f"{what} too large ({size / 2**20:.2f} MiB > {limit / 2**20:.2f} MiB): "
            "send bulk data out of band"
        )
        self.size = size
        self.limit = limit


class CommandTimeout(DistError):
    """A command was sent but no reply arrived before the timeout."""


class MachineDead(DistError):
    """The target machine is DEAD (its domain stopped sending heartbeats)."""


class UnknownMachine(DistError, KeyError):
    """No machine with that name is known."""


class CommandInterrupted(DistError):
    """The command started, but its callbacks were cut short: an automatic transition
    became enabled, an interrupting event arrived, or someone sent ``abort``. The machine
    is in the state the reply (or the proxy) shows; side effects of the callbacks that
    already ran are not undone. Also raised by :meth:`DistributedStateMachine.fsm_sleep`
    inside an interrupted blocking callback."""


class CommandRejected(DistError):
    """The owner side refused a command for a reason other than a disallowed transition."""


class NotOwner(CommandRejected):
    """The sender does not own the machine (or an ancestor that owns it)."""


class SettingRejected(CommandRejected, ValueError):
    """A Setting write failed validation (type, range, choices or allowed states)."""


class ArgumentRejected(CommandRejected, ValueError):
    """An event was sent with a missing, unknown or invalid argument. It is refused before
    any callback runs: nothing happened."""


class RuleLoopError(DistError):
    """Automatic (``.when``) transitions kept firing past the loop guard."""


class RemoteError(DistError):
    """A callback on the remote side raised an exception.

    Attributes:
        error_type: Name of the remote exception class.
        error_msg: ``str()`` of the remote exception; if an event queued by a callback
            failed, preceded by the name of that event.
    """

    def __init__(self, error_type: str, error_msg: str) -> None:
        """
        Args:
            error_type: Name of the remote exception class.
            error_msg: ``str()`` of the remote exception.
        """
        super().__init__(f"{error_type}: {error_msg}")
        self.error_type = error_type
        self.error_msg = error_msg
