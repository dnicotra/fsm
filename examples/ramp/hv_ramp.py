"""Interruptible commands: a high-voltage supply that ramps in steps.

A ramp takes seconds. While it runs the machine keeps publishing its state, polling its
readings and evaluating its rules, so:

* a trip interrupts the ramp (rules interrupt commands by default);
* ``ramp_down`` is marked ``.interrupts()``: it does not wait for the ramp to finish;
* ``abort`` stops the ramp where it is.

Run it:

    python examples/ramp/hv_ramp.py               # a scripted session, in one process
    fsm run examples/ramp/hv_ramp.py --ui         # press "ramp up", then "ramp down" or "abort"
"""

from __future__ import annotations

import asyncio
import time

from statemachine import State

from fsm import (
    CommandInterrupted,
    DistributedStateMachine,
    Monitored,
    Setting,
    Tree,
    predicate,
)


class SimulatedSupply:
    """Stands in for the hardware: a voltage that is set in steps, and a leakage current
    that jumps when the simulated electrode sparks."""

    def __init__(self) -> None:
        self.voltage = 0.0
        self.peak = 0.0  # highest voltage since the last zero
        self.spark_at: float | None = None

    def set_voltage(self, volts: float) -> None:
        time.sleep(0.005)  # a serial round trip
        self.voltage = volts
        self.peak = max(self.peak, volts) if volts else self.peak

    def current(self) -> float:  # µA
        if self.spark_at is not None and self.voltage >= self.spark_at:
            return 500.0
        return self.voltage * 0.01


# --8<-- [start:machine]
class HVSupply(DistributedStateMachine, domain="HV", name="supply"):
    """A supply that ramps in steps of ``step`` volts every ``dwell`` seconds."""

    off = State(initial=True)
    ramping = State()
    on = State()
    tripped = State()

    ramp_up = off.to(ramping)
    # an interrupting event: sent during a ramp, it cuts the ramp short instead of waiting
    ramp_down = (ramping.to(off) | on.to(off)).interrupts()
    reset = tripped.to(off)

    voltage = Monitored(float, unit="V", every=0.05)
    current = Monitored(float, unit="µA", every=0.05, limits=(0, 100))
    target = Setting(float, unit="V", range=(0, 3000), default=1000.0, allowed_in=["off"])
    sim_spark_at = Setting(float, default=0.0, description="simulation: spark at (0: never)")

    # Ends the ramp. interrupt=False: this rule completes the command's work, so it lets
    # the last step finish instead of cutting the ramp short.
    at_target = predicate(lambda m: m.voltage >= m.target, "voltage at target", uses=["voltage"])
    ramped = ramping.to(on).when(at_target, interrupt=False)
    # Protects the electrode. Rules interrupt commands by default: a trip during the ramp
    # stops it at once. `unreliable()` makes it fail safe: it also trips when the current
    # cannot be read (a comparison alone is unknown then, and would not fire).
    trip = (ramping.to(tripped) | on.to(tripped)).when(
        current.above(100) | current.unreliable()
    )

    def __init__(self, step: float = 50.0, dwell: float = 0.1) -> None:
        self.hw = SimulatedSupply()
        self.step, self.dwell = step, dwell
        super().__init__()

    def read_voltage(self) -> float:
        return self.hw.voltage

    def read_current(self) -> float:
        return self.hw.current()

    def write_sim_spark_at(self, value: float) -> None:
        self.hw.spark_at = value or None

    # The ramp: a blocking loop, as with most drivers. It is an after_ callback, so it
    # runs in `ramping` and the rules of `ramping` (the trip) apply while it runs. It waits
    # with fsm_sleep(), not time.sleep(): an interruption ends the wait at once, and the
    # readings go on meanwhile.
    def after_ramp_up(self) -> None:
        volts = self.hw.voltage
        while volts < self.target:
            volts = min(volts + self.step, self.target)
            self.hw.set_voltage(volts)
            self.fsm_sleep(self.dwell)

    def on_enter_off(self) -> None:
        self.hw.set_voltage(0.0)

    def on_enter_tripped(self) -> None:  # fired by a rule: never interrupted
        self.hw.set_voltage(0.0)


# --8<-- [end:machine]
MACHINES = [HVSupply]


# --8<-- [start:session]
async def main() -> None:
    async with Tree.local(HVSupply) as tree:
        hv = await tree.get("HV::supply")

        async def ramp_to(volts: float) -> asyncio.Task[str | None]:
            """Start a ramp (without waiting for its reply) and wait until it passes ``volts``."""
            await hv.wait_param("voltage", lambda v: v == 0, timeout=5)  # back to 0 V first
            ramp = asyncio.create_task(hv.send("ramp_up"))
            await hv.wait_for("ramping", timeout=5)
            await hv.wait_param("voltage", lambda v: v is not None and v >= volts, timeout=5)
            return ramp

        # 1. A complete ramp: the command replies when the ramp is done, then the
        #    `ramped` rule takes the supply to `on`.
        print("ramp_up ->", await hv.send("ramp_up"))
        await hv.wait_for("on", timeout=5)
        print(f"on at {hv.params.voltage.value:.0f} V")
        await hv.send("ramp_down")

        # 2. ramp_down during a ramp: it does not wait in line.
        ramp = await ramp_to(300)
        print("ramp_down during the ramp ->", await hv.send("ramp_down"))
        try:
            await ramp
        except CommandInterrupted:
            print("ramp_up raised CommandInterrupted")

        # 3. A spark during the ramp: the trip interrupts it.
        await hv.params.sim_spark_at.set(600)
        tree.machine("HV::supply").hw.peak = 0.0
        ramp = await ramp_to(0)
        await hv.wait_for("tripped", timeout=5)
        hw = tree.machine("HV::supply").hw
        print(
            f"spark -> {hv.state}: the ramp stopped at {hw.peak:.0f} V, output {hw.voltage:.0f} V"
        )
        print("ramp_up ->", await ramp, "(the transition happened; the rule took over)")
        await hv.send("reset")
        await hv.params.sim_spark_at.set(0)

        # 4. abort: the ramp stops where it is, and so does the state.
        ramp = await ramp_to(300)
        print("abort ->", await hv.abort())
        try:
            await ramp
        except CommandInterrupted:
            print("ramp_up raised CommandInterrupted")
        await asyncio.sleep(0.2)
        print(f"held in {hv.state} at {hv.params.voltage.value:.0f} V")
        print("ramp_down ->", await hv.send("ramp_down"))


# --8<-- [end:session]
if __name__ == "__main__":
    asyncio.run(main())
