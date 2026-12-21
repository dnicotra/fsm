"""Simulated instruments (no test dependencies): use them to develop and demo machines
without hardware. Also available from :mod:`labfsm.testing`."""

from __future__ import annotations

import threading
import time
from typing import Any

__all__ = ["FakeInstrument", "InstrumentError"]


class InstrumentError(IOError):
    """Raised by a :class:`FakeInstrument` when a fault is injected."""


class FakeInstrument:
    """A thread-safe, SCPI-flavoured simulated instrument.

    ``write("VOLT 5")`` stores register ``VOLT``; ``query("VOLT?")`` returns it as text.
    Subclasses add physics by overriding :meth:`compute` (called for unknown queries).
    Every call sleeps ``latency`` seconds (blocking, like a real driver), and faults can be
    injected with :meth:`fail` / :meth:`heal`.
    """

    def __init__(self, latency: float = 0.0, **registers: Any) -> None:
        """
        Args:
            latency: Seconds every call sleeps.
            **registers: Initial register values (names are upper-cased):
                ``FakeInstrument(volt=0.0)``.
        """
        self.latency = latency
        self.registers: dict[str, Any] = {k.upper(): v for k, v in registers.items()}
        self.log: list[str] = []
        self._lock = threading.Lock()
        self._fail: str | None = None
        self.connected = True

    def fail(self, message: str = "instrument not responding") -> None:
        """Make every following call raise :class:`InstrumentError`.

        Args:
            message: Message of the raised errors.
        """
        self._fail = message

    def heal(self) -> None:
        """Stop failing."""
        self._fail = None

    def _io(self, line: str) -> None:
        if self.latency:
            time.sleep(self.latency)
        if self._fail is not None or not self.connected:
            raise InstrumentError(self._fail or "disconnected")
        self.log.append(line)

    def write(self, line: str) -> None:
        """``"KEY value"`` stores ``value`` (converted to float when possible).

        Args:
            line: The command line, e.g. ``"VOLT 5"``.
        """
        with self._lock:
            self._io(line)
            key, _, raw = line.partition(" ")
            self.registers[key.upper()] = _parse(raw.strip())

    def query(self, line: str) -> str:
        """``"KEY?"`` returns the register (or :meth:`compute`'s answer) as text.

        Args:
            line: The query, e.g. ``"VOLT?"``.
        """
        with self._lock:
            self._io(line)
            key = line.strip().rstrip("?").upper()
            if key in self.registers:
                return str(self.registers[key])
            return str(self.compute(key))

    def compute(self, key: str) -> Any:
        """Answer queries for derived quantities; override in subclasses.

        Args:
            key: The upper-cased register name of the query.
        """
        raise InstrumentError(f"unknown query {key}?")

    def get(self, key: str, default: Any = None) -> Any:
        """Read a register directly (no latency, no faults).

        Args:
            key: Register name (any case).
            default: Returned for a register never set.
        """
        with self._lock:
            return self.registers.get(key.upper(), default)

    def set(self, key: str, value: Any) -> None:
        """Set a register directly (no latency, no faults).

        Args:
            key: Register name (any case).
            value: The value.
        """
        with self._lock:
            self.registers[key.upper()] = value

    def reconnect(self) -> None:
        """Simulate re-opening the connection."""
        self.connected = True
        self._fail = None


def _parse(raw: str) -> Any:
    try:
        return float(raw)
    except ValueError:
        return raw
