"""Wrapping a real instrument: a SCPI bench power supply on a serial port.

It shows the patterns you need for real hardware:

* blocking driver calls (pyserial, PyVISA) are fine: they run in the machine's own worker
  thread, never on the event loop;
* one lock around the port, because polling and commands share it;
* a reader that raises gives quality ``error`` (visible everywhere, but *unknown* to
  rules); to react to a lost link, expose the link status as a value of its own;
* slow multi-step operations as ``async`` callbacks using ``run_blocking``;
* a ``reconnect()`` method, offered by the local expert view.

Run it against the simulator, or a real supply:

    python examples/instrument/bench_psu.py
    labfsm run examples/instrument/bench_psu.py --ui
    labfsm run examples/instrument/bench_psu.py --config examples/instrument/deploy.yaml
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from typing import Protocol

from statemachine import State

from labfsm import DistributedStateMachine, Monitored, Setting, Tree


class Port(Protocol):
    """What we use of ``serial.Serial``."""

    def write(self, data: bytes) -> int | None: ...
    def readline(self) -> bytes: ...
    def close(self) -> None: ...


class SimulatedPort:
    """A serial port with a SCPI power supply behind it (20 ms per line)."""

    def __init__(self) -> None:
        self.volt, self.output, self.unplugged = 0.0, False, False
        self._reply = b""

    def write(self, data: bytes) -> int:
        time.sleep(0.02)
        if self.unplugged:
            raise OSError("write failed: device disconnected")
        cmd = data.decode().strip()
        head, _, arg = cmd.partition(" ")
        replies = {
            "*IDN?": "SIMCO,PSU-3005,0001,1.2",
            "VOLT?": f"{self.volt:.3f}",
            "MEAS:VOLT?": f"{self.volt if self.output else 0.0:.3f}",
            "MEAS:CURR?": f"{self.volt / 8.0 if self.output else 0.0:.4f}",
            "OUTP?": "1" if self.output else "0",
        }
        if head == "VOLT":
            self.volt = float(arg)
        elif head == "OUTP":
            self.output = arg == "1"
        self._reply = (replies[head] + "\n").encode() if head in replies else b""
        return len(data)

    def readline(self) -> bytes:
        time.sleep(0.02)
        if self.unplugged:
            raise OSError("read failed: device disconnected")
        reply, self._reply = self._reply, b""
        return reply

    def close(self) -> None:
        pass


def open_port(resource: str) -> Port:
    """``sim`` for the simulator, else a serial device such as ``/dev/ttyUSB0``."""
    if resource == "sim":
        return SIMULATOR
    import serial  # pip install "labfsm[visa]"

    port: Port = serial.Serial(resource, baudrate=9600, timeout=1.0)
    return port


SIMULATOR = SimulatedPort()  # module-level so the demo can "unplug the cable"


# --8<-- [start:scpi]
class Scpi:
    """Line-based SCPI over a port, safe to share between threads."""

    def __init__(self, resource: str) -> None:
        self.resource = resource
        self.lock = threading.Lock()
        self.port = open_port(resource)

    def write(self, cmd: str) -> None:
        with self.lock:
            self.port.write(cmd.encode() + b"\n")

    def query(self, cmd: str) -> str:
        with self.lock:
            self.port.write(cmd.encode() + b"\n")
            reply = self.port.readline().decode().strip()
        if not reply:
            raise TimeoutError(f"no reply to {cmd!r}")
        return reply

    def reopen(self) -> None:
        with self.lock:
            self.port.close()
            self.port = open_port(self.resource)


# --8<-- [end:scpi]
# --8<-- [start:machine]
class BenchPSU(DistributedStateMachine, domain="BENCH", name="psu"):
    """A bench supply that tracks its own link to the instrument."""

    off = State(initial=True)
    on = State()
    offline = State()

    switch_on = off.to(on)
    switch_off = on.to(off)

    link = Monitored(str, every=0.5, default="unknown")  # "ok" or "lost": never raises
    voltage = Monitored(float, unit="V", every=0.2)  # raises when the link is down
    current = Monitored(float, unit="A", every=0.2, limits=(0, 3))
    v_set = Setting(float, unit="V", range=(0, 30), default=5.0)

    # A failing reader makes comparisons on its value *unknown* (`voltage.unreliable()`
    # would see the failure), but going offline and coming back are about the link, not
    # one reading: the link has its own parameter, and rules on it.
    link_lost = (off.to(offline) | on.to(offline)).when(link.equals("lost"))
    link_back = offline.to(off).when(link.equals("ok"))

    def __init__(self, port: str = "sim") -> None:
        self.scpi = Scpi(port)
        self.identity = ""
        super().__init__()

    # -- readers (blocking: run in the worker thread) ---------------------------------
    def read_link(self) -> str:
        try:
            self.identity = self.scpi.query("*IDN?")
            return "ok"
        except (OSError, TimeoutError):
            return "lost"

    def read_voltage(self) -> float:
        return float(self.scpi.query("MEAS:VOLT?"))

    def read_current(self) -> float:
        return float(self.scpi.query("MEAS:CURR?"))

    def write_v_set(self, value: float) -> None:
        self.scpi.write(f"VOLT {value}")

    # -- callbacks ------------------------------------------------------------------------
    async def on_switch_on(self) -> None:
        # several driver calls with a pause in between: async + run_blocking, so the
        # machine's other work (polling) is not held up by the sleep
        await self.run_blocking(self.scpi.write, f"VOLT {self.v_set}")
        await asyncio.sleep(0.1)  # let the supply settle before enabling the output
        await self.run_blocking(self.scpi.write, "OUTP 1")

    def on_switch_off(self) -> None:
        self.scpi.write("OUTP 0")

    def on_enter_offline(self) -> None:
        pass  # nothing to send: the instrument is unreachable

    # -- expert action (local view) ---------------------------------------------------
    def reconnect(self) -> None:
        self.scpi.reopen()

    # -- lifecycle ------------------------------------------------------------------------
    def fsm_resume(self) -> str | None:
        # After a restart, believe the instrument: if its output is on, so is the machine
        # (without running on_switch_on again).
        try:
            return "on" if self.scpi.query("OUTP?") == "1" else "off"
        except (OSError, TimeoutError):
            return None  # unreachable: start in `off`; the link_lost rule takes it offline

    def fsm_shutdown(self) -> None:
        # A normal stop leaves the output off. (A policy choice: a lab that wants the
        # supply to keep running while the software restarts would leave this out.)
        with contextlib.suppress(OSError, TimeoutError):
            self.scpi.write("OUTP 0")


# --8<-- [end:machine]
MACHINES = [BenchPSU]


async def main() -> None:
    async with Tree.local(BenchPSU, hb_interval=0.2) as tree:
        psu = await tree.get("BENCH::psu")
        await psu.wait_param("link", lambda v: v == "ok")
        print("connected to", tree.machine("BENCH::psu").identity)

        await psu.params.v_set.set(12)
        await psu.send("switch_on")
        current = await psu.wait_param("current", lambda v: v > 1)
        print(f"output on: {psu.params.voltage.value} V, {current} A")

        print("unplugging the cable...")
        SIMULATOR.unplugged = True
        await psu.wait_for("offline", timeout=5)
        while psu.params.voltage.quality != "error":  # the next failed read
            await asyncio.sleep(0.05)
        print(
            "state",
            psu.state,
            "| voltage:",
            psu.params.voltage.quality,
            "-",
            psu.params.voltage.error,
        )

        SIMULATOR.unplugged = False
        await psu.control("reconnect")  # what the local expert view's button does
        await psu.wait_for("off", timeout=5)
        print("link back -> state", psu.state)

        await psu.send("switch_on")
        await tree.kill("BENCH")  # the process crashes; the supply keeps its output on
        await tree.revive("BENCH")  # restarted: fsm_resume() asks the instrument
        await psu.wait_for("on", timeout=5)
        print("after a crash and a restart -> state", psu.state, "(resumed from OUTP?)")
    # leaving the `async with` stops the tree normally: fsm_shutdown() switches off
    print("stopped normally -> output", "on" if SIMULATOR.output else "off")


if __name__ == "__main__":
    asyncio.run(main())
