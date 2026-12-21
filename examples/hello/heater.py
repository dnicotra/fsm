"""The smallest useful labfsm machine: a heater with a temperature reading, a target
temperature and an over-temperature trip.

Run it:

    python examples/hello/heater.py                 # a scripted session, in one process
    labfsm run examples/hello/heater.py --ui           # the same machine with a web UI
"""

from __future__ import annotations

import asyncio
import math
import time

from statemachine import State

from labfsm import DistributedStateMachine, Monitored, Setting, Tree


class SimulatedHeater:
    """Stands in for the real hardware: the temperature relaxes towards the target while
    the power is on, towards the room temperature otherwise."""

    def __init__(self, room: float = 21.0, tau: float = 0.5) -> None:
        self.room, self.tau = room, tau
        self.target = 40.0
        self.power = False
        self.runaway = False  # simulate a stuck relay
        self._temp, self._t = room, time.monotonic()

    def temperature(self) -> float:
        now = time.monotonic()
        dt, self._t = now - self._t, now
        goal = 120.0 if self.runaway else (self.target if self.power else self.room)
        self._temp = goal + (self._temp - goal) * math.exp(-dt / self.tau)
        return round(self._temp, 2)


# --8<-- [start:machine]
class Heater(DistributedStateMachine, domain="LAB"):
    """A heater: switch it on, choose a target, and it trips if it overheats."""

    # States and transitions: plain python-statemachine.
    off = State(initial=True)
    heating = State()
    overheated = State()

    switch_on = off.to(heating)
    switch_off = heating.to(off)
    reset = overheated.to(off)

    # Parameters: a reading polled every 0.2 s, and a validated setting.
    temperature = Monitored(float, unit="°C", every=0.2, limits=(0, 80))
    target = Setting(float, unit="°C", range=(20, 70), default=40.0)
    sim_runaway = Setting(bool, default=False, description="simulation: stuck relay")

    # A rule: fires by itself whenever the reading is above 75 °C while heating.
    overheat = heating.to(overheated).when(temperature.above(75))

    def __init__(self) -> None:
        self.hw = SimulatedHeater()
        super().__init__()

    def read_temperature(self) -> float:  # polled; a blocking driver call is fine here
        return self.hw.temperature()

    def write_target(self, value: float) -> None:  # called after validation
        self.hw.target = value

    def write_sim_runaway(self, value: bool) -> None:
        self.hw.runaway = value

    def on_switch_on(self) -> None:
        self.hw.power = True

    def on_enter_off(self) -> None:
        self.hw.power = False

    def on_enter_overheated(self) -> None:
        self.hw.power = False
        self.hw.runaway = False


# --8<-- [end:machine]
MACHINES = [Heater]


# --8<-- [start:main]
async def main() -> None:
    async with Tree.local(Heater) as tree:
        heater = await tree.get("LAB::Heater")
        print("state:", heater.state, "| events allowed:", heater.allowed_events)

        await heater.params.target.set(55)
        print("switch_on ->", await heater.send("switch_on"))
        t = await heater.wait_param("temperature", lambda v: v > 50, timeout=10)
        print(f"temperature {t:.1f} °C")

        try:
            await heater.params.target.set(90)
        except Exception as err:  # validated on the machine's side
            print("rejected:", err)

        print("simulating a stuck relay...")
        await heater.params.sim_runaway.set(True)
        await heater.wait_for("overheated", timeout=10)
        print("state:", heater.state, f"at {heater.params.temperature.value:.1f} °C")
        print("reset ->", await heater.send("reset"))


# --8<-- [end:main]
if __name__ == "__main__":
    asyncio.run(main())
