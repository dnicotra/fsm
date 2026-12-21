"""Simulated instruments for the example lab.

Each behaves like a (blocking) SCPI instrument driver; ``open_instrument("sim://psu")``
returns a simulator, any other resource string is opened with PyVISA (``[visa]`` extra).
"""

from __future__ import annotations

import math
import time
from typing import Any

from labfsm.sim import FakeInstrument

LATENCY = 0.005  # seconds per call: real drivers block, so do these


# --8<-- [start:psu]
class FakePSU(FakeInstrument):
    """Bench power supply: current = voltage / load while the output is on."""

    def __init__(self) -> None:
        super().__init__(latency=LATENCY, volt=0.0, outp=0.0, load=10.0)

    def compute(self, key: str) -> Any:
        on = float(self.registers["OUTP"]) > 0
        volt = float(self.registers["VOLT"]) if on else 0.0
        if key == "MEAS:VOLT":
            return volt
        if key == "MEAS:CURR":
            return volt / float(self.registers["LOAD"])
        return super().compute(key)


# --8<-- [end:psu]
class FakeChiller(FakeInstrument):
    """Chiller: the temperature relaxes exponentially (time constant ``tau``) towards the
    setpoint while cooling, towards ambient otherwise."""

    def __init__(self, tau: float = 0.4, ambient: float = 22.0) -> None:
        super().__init__(latency=LATENCY, setp=15.0, mode=0.0)
        self.tau = tau
        self.ambient = ambient
        self.temp = ambient
        self._t = time.monotonic()

    def _advance(self) -> None:
        now = time.monotonic()
        dt, self._t = now - self._t, now
        target = float(self.registers["SETP"]) if float(self.registers["MODE"]) else self.ambient
        self.temp = target + (self.temp - target) * math.exp(-dt / self.tau)

    def compute(self, key: str) -> Any:
        if key == "TEMP":
            self._advance()
            return round(self.temp, 3)
        return super().compute(key)

    def write(self, line: str) -> None:
        with self._lock:
            self._advance()
        super().write(line)


class FakeDigitizer(FakeInstrument):
    """Digitizer counting triggers at ``RATE`` Hz while acquiring."""

    def __init__(self) -> None:
        super().__init__(latency=LATENCY, acq=0.0, rate=1000.0)
        self._count = 0.0
        self._t = time.monotonic()

    def compute(self, key: str) -> Any:
        if key == "COUNT":
            now = time.monotonic()
            if float(self.registers["ACQ"]):
                self._count += (now - self._t) * float(self.registers["RATE"])
            self._t = now
            return int(self._count)
        return super().compute(key)

    def write(self, line: str) -> None:
        if line.startswith("ACQ"):
            self.compute("COUNT")
        super().write(line)


class FakeHV(FakeInstrument):
    """One high-voltage channel; ``LEAK`` (µA) adds to the monitored current."""

    def __init__(self, channel: int) -> None:
        super().__init__(latency=LATENCY, vset=0.0, on=0.0, leak=0.0)
        self.channel = channel

    def compute(self, key: str) -> Any:
        on = float(self.registers["ON"]) > 0
        v = float(self.registers["VSET"]) if on else 0.0
        if key == "VMON":
            return v
        if key == "IMON":
            return round(v / 1000.0 + (float(self.registers["LEAK"]) if on else 0.0), 3)
        return super().compute(key)


def open_instrument(resource: str, **kwargs: Any) -> Any:
    """Open ``resource``: ``sim://psu|chiller|digitizer|hv/<n>`` or a VISA resource."""
    if resource.startswith("sim://"):
        kind = resource[len("sim://") :]
        if kind == "psu":
            return FakePSU()
        if kind == "chiller":
            return FakeChiller(**kwargs)
        if kind == "digitizer":
            return FakeDigitizer()
        if kind.startswith("hv/"):
            return FakeHV(int(kind.split("/", 1)[1]))
        raise ValueError(f"unknown simulated instrument {resource!r}")
    import pyvisa  # pragma: no cover - real hardware only

    return pyvisa.ResourceManager().open_resource(resource)  # pragma: no cover
