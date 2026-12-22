"""labfsm's side of a separate DAQ: a thin machine wrapping the DAQ's control interface, and a
run controller that hands down run numbers and a snapshot of the conditions.

The bulk data never touches labfsm: the DAQ process writes it to disk itself. labfsm carries the
control (configure / start / stop), the health (state, rate, events) and a pointer to the
data (the current file).

Run it (the script starts daq_server.py for you):

    python examples/daq/daq_machine.py

or by hand, with a UI:

    python examples/daq/daq_server.py --port 7531 --out /tmp/runs &
    labfsm run examples/daq/daq_machine.py --ui
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Annotated, Any

from statemachine import State

from labfsm import Arg, Child, DistributedStateMachine, Monitored, Setting, Tree, instance, reads


class DaqClient:
    """Blocking client for the DAQ's JSON-lines control socket (one connection per call:
    simple, and it survives DAQ restarts)."""

    def __init__(self, host: str, port: int) -> None:
        self.address = (host, port)

    def call(self, cmd: str, **args: Any) -> dict[str, Any]:
        with socket.create_connection(self.address, timeout=2.0) as sock:
            sock.sendall((json.dumps({"cmd": cmd, **args}) + "\n").encode())
            reply: dict[str, Any] = json.loads(sock.makefile().readline())
        if reply.get("ok") is False:
            raise RuntimeError(reply.get("error", "DAQ refused"))
        return reply


# --8<-- [start:digitizer]
class Digitizer(DistributedStateMachine, domain="DAQ", name="digitizer"):
    """The DAQ as a state machine. Slow operations are *states*, ended by rules on the
    DAQ's own status — never long callbacks."""

    idle = State(initial=True)
    configuring = State()
    ready = State()
    running = State()
    stopping = State()
    error = State()

    configure = idle.to(configuring) | ready.to(configuring)
    start = ready.to(running)
    stop = running.to(stopping)
    reset = error.to(idle)

    # health, all read by one status call: see read_status()
    daq_state = Monitored(str, default="UNKNOWN")  # the DAQ's own word
    event_count = Monitored(int, unit="evt")
    rate = Monitored(float, unit="Hz")
    current_file = Monitored(str)  # a pointer to the data, not the data
    trigger = Setting(float, unit="mV", range=(1, 500), default=25.0, allowed_in=["idle", "ready"])

    configured = configuring.to(ready).when(daq_state.equals("READY"))
    stopped = stopping.to(ready).when(daq_state.equals("READY"))
    failed = (configuring.to(error) | running.to(error) | stopping.to(error)).when(
        daq_state.equals("ERROR") | daq_state.unreliable()  # it says so, or does not answer
    )

    def __init__(self, host: str = "127.0.0.1", port: int = 7531) -> None:
        self.daq = DaqClient(host, port)
        super().__init__()

    @reads(daq_state, event_count, rate, current_file, every=0.2)
    def read_status(self) -> tuple[str, int, float, str]:
        # one call, one consistent set of values; if it raises (the DAQ is gone), all four
        # get quality `error`, and the `failed` rule sees it
        status = self.daq.call("status")
        return status["state"], status["events"], status["rate"], status["file"]

    def on_configure(self) -> None:  # returns at once; the `configured` rule ends it
        self.daq.call("configure", trigger=self.trigger)

    def on_start(
        self,
        run: Annotated[int, Arg(range=(1, 999_999), description="Run number")],
        conditions: dict[str, Any],
    ) -> None:
        self.daq.call("start", run=run, metadata={"conditions": conditions})

    def on_stop(self) -> None:
        self.daq.call("stop")


# --8<-- [end:digitizer]
class Bias(DistributedStateMachine, domain="BIAS", name="supply"):
    """Slow control whose values belong in every data file's header."""

    off = State(initial=True)
    on = State()
    switch_on = off.to(on)
    switch_off = on.to(off)
    voltage = Setting(float, unit="V", range=(0, 200), default=80.0)


# --8<-- [start:runcontrol]
class RunControl(DistributedStateMachine, domain="RUN", name="control"):
    """Numbers runs, records the conditions, and follows the DAQ."""

    idle = State(initial=True)
    configuring = State()
    ready = State()
    running = State()
    error = State()

    daq = Child("DAQ::digitizer")
    bias = Child("BIAS::supply")

    configure = idle.to(configuring)
    start = ready.to(running)
    stop = running.to(ready)
    recover = error.to(idle)

    configured = configuring.to(ready).when(daq.is_("ready"))
    daq_lost = (configuring.to(error) | ready.to(error) | running.to(error)).when(
        daq.is_("error") | daq.is_dead()
    )

    last_run = Monitored(int, every=None, default=0)

    async def on_configure(self) -> None:
        if self.bias.is_("off"):
            await self.bias.send("switch_on")
        await self.daq.send("configure")

    async def on_start(self, comment: str = "") -> None:  # an optional field in the UI
        run = (self.last_run or 0) + 1
        conditions = {  # a snapshot of the slow control, written into the data file
            "bias_V": self.bias.params.voltage.value,
            "bias_state": self.bias.state,
            "comment": comment,
            "taken": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        await self.daq.send("start", run=run, conditions=conditions)
        self.last_run = run

    async def on_stop(self) -> None:
        await self.daq.send("stop")


# --8<-- [end:runcontrol]
MACHINES = [RunControl, Digitizer, Bias]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def main(out_dir: Path) -> None:
    port = free_port()
    server = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).with_name("daq_server.py")),
            "--port",
            str(port),
            "--out",
            str(out_dir),
        ],
        stdout=subprocess.DEVNULL,
    )
    try:
        machines = [RunControl, Bias, instance(Digitizer, port=port)]
        async with Tree.local(*machines, hb_interval=0.2) as tree:
            control = await tree.get("RUN::control")
            daq = await tree.get("DAQ::digitizer")
            await daq.wait_param("daq_state", lambda s: s == "IDLE", timeout=10)

            await control.send("configure")
            print("configuring... DAQ is", daq.state)
            await control.wait_for("ready", timeout=10)
            print("ready")

            for run in (1, 2):
                await control.send("start")  # RunControl numbers the runs: 1, 2, ...
                await daq.wait_param("current_file", lambda f, r=run: f.endswith(f"{r:06d}.dat"))
                await daq.wait_param("event_count", lambda n: n > 2000, timeout=10)
                print(
                    f"run {run}: {daq.params.event_count.value} events"
                    f" at {daq.params.rate.value:.0f} Hz -> {daq.params.current_file.value}"
                )
                await control.send("stop")
                await daq.wait_for("ready", timeout=10)

            first = out_dir / "run_000001.dat"
            header = json.loads(first.open("rb").readline())
            print("header of run 1:", header["conditions"])
    finally:
        server.terminate()
        server.wait(5)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(main(Path(tmp)))
