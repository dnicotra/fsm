"""Drive the example lab from Python: python examples/lab/drive.py [nats://host:4222]

Without an argument the whole lab runs inside this process (in-memory bus); with a bus URL
it connects to a lab started with `statemachine-dist run ... --bus URL`.
"""

from __future__ import annotations

import asyncio
import sys

import lab
from statemachine_dist import Tree


async def main(bus: str | None) -> None:
    tree = Tree.connect(bus) if bus else Tree.local(*lab.MACHINES)
    async with tree:
        m = await tree.get("LAB::Measurement")
        # start from idle whatever state the lab is in
        back_to_idle = {"running": "stop", "ready": "shutdown", "error": "recover"}
        while m.state in back_to_idle:
            print(f"{m.state} -> {back_to_idle[m.state]} ->", await m.send(back_to_idle[m.state]))
        print("configure ->", await m.send("configure"))
        chiller = await tree.get("TEMP::Chiller")
        await chiller.wait_for("stable", timeout=15)
        print(f"chiller stable at {chiller.params.temp.value:.2f} °C")
        print("start ->", await m.send("start"))
        daq = await tree.get("DAQ::Digitizer")
        await daq.wait_param("count", lambda n: n > 500, timeout=10)
        print("events so far:", daq.params.count.value)
        print("stop ->", await m.send("stop"))
        print("shutdown ->", await m.send("shutdown"))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else None))
