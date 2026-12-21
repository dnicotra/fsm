"""The example lab: a power supply, a chiller, a digitizer and four HV channels, each
wrapped by its own state machine, coordinated by a ``Measurement`` machine.

Run it all in one process::

    labfsm run examples/lab/lab.py --ui

or split across PCs (any split works; user code is identical)::

    labfsm run lab.py --domain PSU --domain TEMP --bus nats://pc-a:4222 --ui
    labfsm run lab.py --domain DAQ --domain HV --domain LAB --bus nats://pc-a:4222

Every instrument here is simulated (``sim://...`` resources). The ``sim_*`` Settings are
simulation knobs, there so the tests and the UI can provoke faults from anywhere.
"""

from __future__ import annotations

from typing import Any

from lab_devices import open_instrument
from statemachine import State

from labfsm import (
    Child,
    Children,
    DistributedStateMachine,
    Monitored,
    Peer,
    Setting,
    instance,
    predicate,
)
from labfsm.ui.panels import Big, Buttons, Input, Row, StateBadge, Trend

POLL = 0.2  # seconds; a real lab would poll every second or so


# --8<-- [start:psu]
class PowerSupply(DistributedStateMachine, domain="PSU"):
    """Bench power supply with an over-current trip."""

    off = State(initial=True)
    on = State()
    fault = State()

    switch_on = off.to(on)
    switch_off = on.to(off)
    reset = fault.to(off)

    voltage = Monitored(float, unit="V", every=POLL)
    current = Monitored(float, unit="A", every=POLL, limits=(0, 2.0))
    v_set = Setting(float, unit="V", range=(0, 30), allowed_in=["off", "on"], default=0.0)
    sim_load = Setting(
        float, unit="Ω", range=(0.1, 1000), default=10.0, description="simulation: load resistance"
    )

    trip = on.to(fault).when(current.above(2.0))  # automatic, rule-driven

    class Panel:
        title = "Bench PSU"
        layout = [
            Row(StateBadge(), Big("voltage"), Big("current")),
            Row(Input("v_set"), Buttons()),
            Trend("voltage", "current", span="2m"),
        ]
        hide = ["sim_load"]

    def __init__(self, resource: str = "sim://psu") -> None:
        self.dev = open_instrument(resource)
        super().__init__()

    def read_voltage(self) -> float:  # blocking: runs in the machine's worker thread
        return float(self.dev.query("MEAS:VOLT?"))

    def read_current(self) -> float:
        return float(self.dev.query("MEAS:CURR?"))

    def write_v_set(self, value: float) -> None:
        self.dev.write(f"VOLT {value}")

    def write_sim_load(self, value: float) -> None:
        self.dev.set("LOAD", value)

    def on_switch_on(self) -> None:
        self.dev.write("OUTP 1")

    def on_enter_off(self) -> None:
        self.dev.write("OUTP 0")

    def on_enter_fault(self) -> None:
        self.dev.write("OUTP 0")

    def reconnect(self) -> None:
        self.dev.reconnect()


# --8<-- [end:psu]
class Chiller(DistributedStateMachine, domain="TEMP"):
    """Chiller: ``stable`` once the temperature is within ±0.3 K of the setpoint."""

    idle = State(initial=True)
    cooling = State()
    stable = State()

    cool_down = idle.to(cooling)
    warm_up = cooling.to(idle) | stable.to(idle)

    temp = Monitored(float, unit="°C", every=POLL / 2, limits=(-30, 40))
    setpoint = Setting(float, unit="°C", range=(-20, 30), default=15.0)

    # `uses=` makes the predicate *unknown* while `temp` is not readable, so neither
    # `settle` nor `drift` fires on a stale temperature.
    temp_on_target = predicate(
        lambda m: abs(m.temp - m.setpoint) <= 0.3, "temp on target", uses=["temp"]
    )
    settle = cooling.to(stable).when(temp_on_target)
    drift = stable.to(cooling).when(~temp_on_target)

    def __init__(self, resource: str = "sim://chiller", **sim: Any) -> None:
        self.dev = open_instrument(resource, **sim)
        super().__init__()

    def read_temp(self) -> float:
        return float(self.dev.query("TEMP?"))

    def write_setpoint(self, value: float) -> None:
        self.dev.write(f"SETP {value}")

    def on_cool_down(self) -> None:
        self.dev.write("MODE 1")

    def on_warm_up(self) -> None:
        self.dev.write("MODE 0")


class Digitizer(DistributedStateMachine, domain="DAQ"):
    """Digitizer; refuses to acquire unless the chiller (a peer) is stable."""

    idle = State(initial=True)
    armed = State()
    acquiring = State()

    chiller = Peer("TEMP::Chiller")  # read-only interlock

    arm = idle.to(armed)
    disarm = armed.to(idle)
    start_acq = armed.to(acquiring, cond=chiller.is_("stable"))
    stop_acq = acquiring.to(armed)

    count = Monitored(int, unit="evt", every=POLL)
    rate = Setting(float, unit="Hz", range=(1, 1e6), allowed_in=["idle", "armed"], default=1000.0)

    def __init__(self, resource: str = "sim://digitizer") -> None:
        self.dev = open_instrument(resource)
        super().__init__()

    def read_count(self) -> int:
        return int(self.dev.query("COUNT?"))

    def write_rate(self, value: float) -> None:
        self.dev.write(f"RATE {value}")

    def on_start_acq(self) -> None:
        self.dev.write("ACQ 1")

    def on_exit_acquiring(self) -> None:
        self.dev.write("ACQ 0")


class HVChannel(DistributedStateMachine, domain="HV"):
    """One high-voltage channel; trips on over-current."""

    off = State(initial=True)
    on = State()
    tripped = State()

    switch_on = off.to(on)
    switch_off = on.to(off)
    reset = tripped.to(off)

    vmon = Monitored(float, unit="V", every=POLL)
    imon = Monitored(float, unit="µA", every=POLL, limits=(0, 10))
    v_set = Setting(float, unit="V", range=(0, 2000), default=0.0)
    sim_leak = Setting(
        float, unit="µA", range=(0, 100), default=0.0, description="simulation: leakage current"
    )

    trip = on.to(tripped).when(imon.above(10))

    def __init__(self, channel: int = 0) -> None:
        self.dev = open_instrument(f"sim://hv/{channel}")
        super().__init__()

    def read_vmon(self) -> float:
        return float(self.dev.query("VMON?"))

    def read_imon(self) -> float:
        return float(self.dev.query("IMON?"))

    def write_v_set(self, value: float) -> None:
        self.dev.write(f"VSET {value}")

    def write_sim_leak(self, value: float) -> None:
        self.dev.set("LEAK", value)

    def on_switch_on(self) -> None:
        self.dev.write("ON 1")

    def on_exit_on(self) -> None:
        self.dev.write("ON 0")


# --8<-- [start:measurement]
class Measurement(DistributedStateMachine, domain="LAB"):
    """Top-level coordinator: commands go down, states come up."""

    idle = State(initial=True)
    ready = State()
    running = State()
    error = State()

    psu = Child("PSU::PowerSupply")
    chiller = Child("TEMP::Chiller")
    daq = Child("DAQ::Digitizer")
    chans = Children("HV::ch{00..03}")  # brace-range expansion

    configure = idle.to(ready)
    start = ready.to(running, cond=chiller.is_("stable"))
    stop = running.to(ready)
    shutdown = ready.to(idle)
    recover = error.to(idle)
    to_error = (ready.to(error) | running.to(error)).when(
        psu.is_("fault") | chiller.is_dead() | chans.any("tripped")
    )

    runs = Monitored(int, every=None, default=0, description="completed runs")

    async def on_configure(self) -> None:
        # Idempotent: after a restart of this process the children may already be on.
        if self.chiller.is_("idle"):
            await self.chiller.send("cool_down")
        await self.psu.params.v_set.set(12.0)
        if self.psu.is_("off"):
            await self.psu.send("switch_on")
        for ch in self.chans.active:
            await ch.params.v_set.set(500.0)
            if ch.is_("off"):
                await ch.send("switch_on")

    async def on_start(self) -> None:
        if self.daq.is_("idle"):
            await self.daq.send("arm")
        await self.daq.send("start_acq")

    async def on_stop(self) -> None:
        if self.daq.is_("acquiring"):
            await self.daq.send("stop_acq")
        if self.daq.is_("armed"):
            await self.daq.send("disarm")
        self.runs = (self.runs or 0) + 1

    async def on_shutdown(self) -> None:
        await self._all_off()

    async def on_enter_error(self) -> None:
        if self.daq.is_("acquiring"):
            await self.daq.send("stop_acq")

    async def on_recover(self) -> None:
        await self._all_off()

    async def _all_off(self) -> None:
        if self.psu.is_("on"):
            await self.psu.send("switch_off")
        elif self.psu.is_("fault"):
            await self.psu.send("reset")
        if self.chiller.is_("cooling", "stable"):
            await self.chiller.send("warm_up")
        if self.daq.is_("armed"):
            await self.daq.send("disarm")
        for ch in self.chans.active:
            if ch.is_("on"):
                await ch.send("switch_off")
            elif ch.is_("tripped"):
                await ch.send("reset")


# --8<-- [end:measurement]
HV_CHANNELS = [instance(HVChannel, name=f"ch{i:02d}", channel=i) for i in range(4)]

MACHINES = [Measurement, PowerSupply, Chiller, Digitizer, *HV_CHANNELS]
"""What ``labfsm run lab.py`` hosts (filtered by ``--domain``)."""
