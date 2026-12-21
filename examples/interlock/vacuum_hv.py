"""An interlock between two machines: the high voltage may only ramp up while the vacuum is
good, and trips by itself when the vacuum is lost — or when the gauge's process dies.

Run it:

    python examples/interlock/vacuum_hv.py
    labfsm run examples/interlock/vacuum_hv.py --ui

or across two processes (start `nats-server -js` first):

    labfsm run examples/interlock/vacuum_hv.py --bus nats://127.0.0.1:4222 -d VAC
    labfsm run examples/interlock/vacuum_hv.py --bus nats://127.0.0.1:4222 -d HV
"""

from __future__ import annotations

import asyncio
import math
import time

from statemachine import State

from labfsm import (
    DistributedStateMachine,
    Monitored,
    Peer,
    Setting,
    TransitionNotAllowed,
    Tree,
)


# --8<-- [start:gauge]
class VacuumGauge(DistributedStateMachine, domain="VAC", name="gauge"):
    """A pumping station with its gauge. `good` below 1e-5 mbar, lost above 1e-4."""

    vented = State(initial=True)
    pumping = State()
    good = State()

    pump = vented.to(pumping)
    vent = pumping.to(vented) | good.to(vented)

    pressure = Monitored(float, unit="mbar", every=0.1)

    # hysteresis between the two thresholds keeps the state from chattering
    reached = pumping.to(good).when(pressure.below(1e-5))
    lost = good.to(pumping).when(pressure.above(1e-4))

    def __init__(self, pump_time: float = 0.3) -> None:
        self.tau = pump_time  # simulated: e-folding time of the pressure, in seconds
        self.pumping_since: float | None = None
        super().__init__()

    def read_pressure(self) -> float:
        if self.pumping_since is None:
            return 1000.0
        elapsed = time.monotonic() - self.pumping_since
        return max(1000.0 * math.exp(-elapsed / self.tau), 1e-7)

    def on_pump(self) -> None:
        self.pumping_since = time.monotonic()

    def on_vent(self) -> None:
        self.pumping_since = None


# --8<-- [end:gauge]
# --8<-- [start:hv]
class HighVoltage(DistributedStateMachine, domain="HV", name="supply"):
    """A high-voltage supply interlocked on the vacuum gauge (a Peer: read-only)."""

    off = State(initial=True)
    ramping = State()
    on = State()
    tripped = State()

    vacuum = Peer("VAC::gauge")

    # a guard: refused unless the vacuum is good right now
    ramp_up = off.to(ramping, cond=vacuum.is_("good"))
    ramp_down = (ramping.to(off) | on.to(off)).interrupts()  # never waits for another command
    reset = tripped.to(off)

    voltage = Monitored(float, unit="V", every=0.1)
    setpoint = Setting(float, unit="V", range=(0, 3000), default=1000.0, allowed_in=["off"])

    # rules: finish the ramp, and trip whenever the vacuum is not good. A DEAD gauge is
    # "not good" too; an UNKNOWN one (briefly, while resynchronising) is neither: rules
    # never fire on stale information.
    ramped = ramping.to(on).when(voltage.above(990))
    trip = (ramping.to(tripped) | on.to(tripped)).when(~vacuum.is_("good"))

    def __init__(self, ramp_rate: float = 4000.0) -> None:
        self.rate = ramp_rate  # V/s, simulated
        self.target = 0.0
        self.since = time.monotonic()
        self.start_v = 0.0
        super().__init__()

    def read_voltage(self) -> float:
        elapsed = time.monotonic() - self.since
        if self.target > self.start_v:
            return min(self.start_v + self.rate * elapsed, self.target)
        return max(self.start_v - self.rate * elapsed, self.target)

    def _ramp_to(self, target: float) -> None:
        self.start_v, self.target, self.since = self.read_voltage(), target, time.monotonic()

    def on_ramp_up(self) -> None:
        self._ramp_to(float(self.setpoint))

    def on_enter_off(self) -> None:
        self._ramp_to(0.0)

    def on_enter_tripped(self) -> None:
        self.start_v, self.target = 0.0, 0.0  # a trip drops the output at once


# --8<-- [end:hv]
MACHINES = [VacuumGauge, HighVoltage]


async def main() -> None:
    async with Tree.local(VacuumGauge, HighVoltage, hb_interval=0.2) as tree:
        gauge = await tree.get("VAC::gauge")
        hv = await tree.get("HV::supply")

        try:
            await hv.send("ramp_up")
        except TransitionNotAllowed as err:
            print("ramp_up refused while vented:", err)

        await gauge.send("pump")
        await gauge.wait_for("good", timeout=10)
        print(f"vacuum good: {gauge.params.pressure.value:.1e} mbar")

        await hv.send("ramp_up")
        await hv.wait_for("on", timeout=10)
        print(f"HV on at {hv.params.voltage.value:.0f} V")

        await gauge.send("vent")
        await hv.wait_for("tripped", timeout=5)
        print("vacuum lost -> HV", hv.state)

        await hv.send("reset")
        await gauge.send("pump")
        await gauge.wait_for("good", timeout=10)
        await hv.send("ramp_up")
        await hv.wait_for("on", timeout=10)

        print("killing the gauge's process...")
        await tree.kill("VAC")
        await gauge.wait_for("DEAD", timeout=5)  # 3 missed heartbeats
        await hv.wait_for("tripped", timeout=5)
        print("gauge", gauge.state, "-> HV", hv.state)


if __name__ == "__main__":
    asyncio.run(main())
