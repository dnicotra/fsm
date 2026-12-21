"""A crate of 16 high-voltage channels coordinated by one machine: `Children`, group
aggregates (`all`, `any`, `count`), concurrent commands, and excluding a bad channel.

Run it:

    python examples/crate/crate.py
    labfsm run examples/crate/crate.py --ui
"""

from __future__ import annotations

import asyncio

from statemachine import State

from labfsm import Children, DistributedStateMachine, Monitored, Setting, Tree, instance


# --8<-- [start:channel]
class Channel(DistributedStateMachine, domain="HV"):
    """One channel. It trips by itself on over-current."""

    off = State(initial=True)
    on = State()
    tripped = State()

    switch_on = off.to(on)
    switch_off = on.to(off)
    reset = tripped.to(off)

    current = Monitored(float, unit="µA", every=0.1, limits=(0, 10))
    sim_leak = Setting(
        float, unit="µA", range=(0, 100), default=0.0, description="simulation: leakage current"
    )

    trip = on.to(tripped).when(current.above(10))

    def __init__(self, number: int = 0) -> None:
        self.number = number
        self.powered = False
        self.leak = 0.0
        super().__init__()

    def read_current(self) -> float:
        return (1.0 + self.leak) if self.powered else 0.0

    def write_sim_leak(self, value: float) -> None:
        self.leak = value

    def on_switch_on(self) -> None:
        self.powered = True

    def on_exit_on(self) -> None:
        self.powered = False


# --8<-- [end:channel]
# --8<-- [start:crate]
class Crate(DistributedStateMachine, domain="CRATE", name="crate"):
    """Powers its channels as a group and summarises their health."""

    off = State(initial=True)
    ramping = State()
    on = State()
    partial = State()
    fault = State()

    chans = Children("HV::ch{00..15}")  # 16 machines: HV::ch00 ... HV::ch15

    power_on = off.to(ramping)
    # interrupting: pressed while power_on is still switching channels on, it doesn't wait
    power_off = (ramping.to(off) | on.to(off) | partial.to(off) | fault.to(off)).interrupts()

    # Rules read the group as a whole. Excluded channels are left out of every aggregate.
    all_on = ramping.to(on).when(chans.all("on"))
    degraded = on.to(partial).when(chans.any("off", "tripped"))
    recovered = partial.to(on).when(chans.all("on"))
    too_many_trips = (ramping.to(fault) | on.to(fault) | partial.to(fault)).when(
        chans.count("tripped") >= 3
    )

    async def on_power_on(self) -> None:
        # one command per channel, all at once; failures come back as an ExceptionGroup
        await asyncio.gather(*(ch.send("switch_on") for ch in self.chans.active if ch.is_("off")))

    async def on_power_off(self) -> None:
        for ch in self.chans.active:
            if ch.is_("on"):
                await ch.send("switch_off")
            elif ch.is_("tripped"):
                await ch.send("reset")


# --8<-- [end:crate]
MACHINES = [Crate, *[instance(Channel, name=f"ch{i:02d}", number=i) for i in range(16)]]


def summary(states: dict[str, str]) -> str:
    counts: dict[str, int] = {}
    for s in states.values():
        counts[s] = counts.get(s, 0) + 1
    return ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))


async def main() -> None:
    async with Tree.local(*MACHINES, hb_interval=0.2) as tree:
        crate = await tree.get("CRATE::crate")
        chans = tree.machine("CRATE::crate").chans  # the group as the crate sees it

        await crate.send("power_on")
        await crate.wait_for("on")
        print("crate", crate.state, "|", summary(chans.states))

        ch03 = await tree.get("HV::ch03")
        await ch03.params.sim_leak.set(20)  # over-current: ch03 trips by itself
        await crate.wait_for("partial")
        print("ch03", ch03.state, "-> crate", crate.state)

        await tree.exclude("CRATE::crate", "HV::ch03")  # take the bad channel out
        await crate.wait_for("on")
        print("ch03 excluded -> crate", crate.state, "| excluded:", chans.excluded)

        for n in (5, 7, 9):
            await (await tree.get(f"HV::ch{n:02d}")).params.sim_leak.set(20)
        await crate.wait_for("fault")
        print("three more trips -> crate", crate.state, "|", summary(chans.states))

        await crate.send("power_off")
        print("power_off -> crate", crate.state, "|", summary(chans.states))


if __name__ == "__main__":
    asyncio.run(main())
