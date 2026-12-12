"""Errors the runtime raises to callers. The API maps them to status codes."""

from __future__ import annotations


class UnknownInstance(LookupError):
    """No instance with this id (404)."""


class UnknownRevision(LookupError):
    """The instance never had this revision (404)."""


class InstanceExists(Exception):
    """An instance with this id already exists (409)."""


class MailboxFull(Exception):
    """The instance has too many queued events (429)."""


class ShuttingDown(Exception):
    """The runtime is stopping and accepts no new events (503)."""


class CreateRejected(Exception):
    """Entering the initial states failed: a hook raised or the context is invalid (422)."""

    def __init__(self, reason: str, detail: str | None) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


class ReplayError(Exception):
    """Replaying the log did not reproduce what was committed: a hook is not deterministic."""
