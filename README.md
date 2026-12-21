# labfsm

[![CI](https://github.com/dnicotra/labfsm/actions/workflows/ci.yml/badge.svg)](https://github.com/dnicotra/labfsm/actions/workflows/ci.yml)
[![Docs](https://github.com/dnicotra/labfsm/actions/workflows/docs.yml/badge.svg)](https://dnicotra.github.io/labfsm/)

**📖 Documentation: <https://dnicotra.github.io/labfsm/>**

**A lightweight, pure-Python way to run hierarchical, distributed state machines with their
key parameters — for when Tango Controls or EPICS is too much.**

`labfsm` extends [python-statemachine](https://github.com/fgmacedo/python-statemachine)
so that state machines can run in different processes or on different PCs and coordinate
in the style of CERN's SMI++: commands go down, states go up, and "when" rules react to
what the children are doing. Each instrument (power supply, chiller, digitizer...) gets its
own machine on whichever PC it is plugged into; higher-level machines coordinate them; a web
UI gives an overview and local expert access.

```python
from statemachine import State
from labfsm import Child, DistributedStateMachine, Monitored, Setting

class PowerSupply(DistributedStateMachine, domain="PSU"):
    off = State(initial=True); on = State(); fault = State()

    switch_on  = off.to(on)
    switch_off = on.to(off)
    reset      = fault.to(off)

    voltage = Monitored(float, unit="V", every=1.0)
    current = Monitored(float, unit="A", every=1.0, limits=(0, 2.0))
    v_set   = Setting(float, unit="V", range=(0, 30), allowed_in=["off", "on"])

    trip = on.to(fault).when(current.above(2.0))      # automatic, rule-driven

    def __init__(self, resource: str):
        self.dev = open_visa(resource)                 # your driver
        super().__init__()

    def read_voltage(self) -> float:                   # blocking is fine: runs in a
        return float(self.dev.query("MEAS:VOLT?"))     # worker thread, not the event loop

    def read_current(self) -> float:
        return float(self.dev.query("MEAS:CURR?"))

    def write_v_set(self, value: float) -> None:
        self.dev.write(f"VOLT {value}")


class Measurement(DistributedStateMachine, domain="LAB"):
    idle = State(initial=True); ready = State(); error = State()
    psu = Child("PSU::PowerSupply")

    configure = idle.to(ready)
    recover   = error.to(idle)
    to_error  = ready.to(error).when(psu.is_("fault") | psu.is_dead())

    async def on_configure(self):
        await self.psu.params.v_set.set(12.0)
        await self.psu.send("switch_on")
```

The same code runs in one process (in-memory bus) or across machines (NATS), unchanged.

## Quickstart

Python 3.11 or later. From a clone of this repository:

```console
$ python -m venv .venv && . .venv/bin/activate
$ pip install -e ".[nats,ui]"
$ labfsm run examples/lab/lab.py --ui
labfsm: UI on http://0.0.0.0:8080/ (local view: http://127.0.0.1:8081/local)
labfsm: hosting LAB::Measurement, PSU::PowerSupply, TEMP::Chiller, ... on memory://
```

Open <http://localhost:8080/>: the example lab's synoptic. Press **Configure**, wait for the
chiller to become *stable*, press **Start**. The lab is simulated: no hardware needed.

Then split it across processes. Start a [nats-server](https://github.com/nats-io/nats-server/releases)
with JetStream (`nats-server -js`), and in three terminals:

```console
$ labfsm run examples/lab/lab.py --bus nats://127.0.0.1:4222 -d PSU -d DAQ
$ labfsm run examples/lab/lab.py --bus nats://127.0.0.1:4222 -d TEMP
$ labfsm run examples/lab/lab.py --bus nats://127.0.0.1:4222 -d HV -d LAB --ui
```

and operate it from a fourth:

```console
$ labfsm tree
LAB::Measurement  idle
├─ PSU::PowerSupply  off
├─ TEMP::Chiller  idle
...
$ labfsm send LAB::Measurement configure
ready
$ labfsm watch 'TEMP::*'
$ labfsm take LAB::Measurement --as alice
```

Kill the `TEMP` process: the coordinator sees the chiller go `DEAD` within three heartbeats
and its `.when()` rule puts it in `error`. Restart it: everything resynchronises.

Or drive the tree from Python ([`examples/lab/drive.py`](examples/lab/drive.py)):

```python
from labfsm import Tree

async def main(bus=None):
    tree = Tree.connect(bus) if bus else Tree.local(*lab.MACHINES)   # same code either way
    async with tree:
        m = await tree.get("LAB::Measurement")
        await m.send("configure")
        await (await tree.get("TEMP::Chiller")).wait_for("stable", timeout=15)
        await m.send("start")
```

```console
$ python examples/lab/drive.py                          # everything in this process
$ python examples/lab/drive.py nats://127.0.0.1:4222    # against the processes above
```

## What you get

- **It is python-statemachine.** States, transitions, guards, callbacks,
  `TransitionNotAllowed` and diagrams keep working; without a runtime a
  `DistributedStateMachine` behaves exactly like a `StateMachine`.
- **Relationships**: `Child`, `Children("HV::ch{00..15}")`, `Peer`; proxies with `.state`,
  `.is_()`, `.send()`, `.params.x.value`, `.params.x.set()`.
- **Rules**: `.when(predicate)` makes a transition automatic; predicates compose with
  `| & ~`, work as `cond=` guards too, and never fire on stale information.
- **Interruptible commands**: a long command doesn't freeze its machine. Rules keep
  running and interrupt it (a trip in the middle of a ramp), `stop = (...).interrupts()`
  doesn't wait in line, and `abort` cuts it short.
- **Parameters belong to machines**: `Monitored` (polled), `Setting` (validated writes).
- **Robust distribution**: heartbeats, `DEAD`/`UNKNOWN`, sequence numbers, snapshot
  resync, reconnection — tested by a chaos test that kills processes and cuts the network.
- **Ownership** (SMI++ style): take/release leases, propagation down the tree,
  include/exclude, manual mode.
- **CLI** for everything, and a **web UI** with generated panels, per-machine layouts and
  free HTML synoptics with hot reload — no JavaScript build step.

Out of scope, on purpose: free-standing datapoints, archiving, alarm management, high-rate
DAQ, authentication. Parameters can be exported to InfluxDB or Prometheus.

## Documentation

The full documentation is at **<https://dnicotra.github.io/labfsm/>**:

- [Getting started](https://dnicotra.github.io/labfsm/getting-started/) — a one-hour tutorial,
  from one machine to a distributed lab.
- [Concepts](https://dnicotra.github.io/labfsm/concepts/) — how it works.
- [Guides](https://dnicotra.github.io/labfsm/guides/) — instruments, rules, parameters,
  ownership, panels, DAQ integration, testing, deployment.
- [Examples](https://dnicotra.github.io/labfsm/examples/) — runnable programs:

| example | shows |
|---|---|
| [`examples/hello`](examples/hello/heater.py) | the basics: states, a reading, a setting, a rule |
| [`examples/interlock`](examples/interlock/vacuum_hv.py) | a vacuum/HV interlock across two domains |
| [`examples/ramp`](examples/ramp/hv_ramp.py) | a long ramp that a trip, `ramp_down` or `abort` interrupts |
| [`examples/crate`](examples/crate/crate.py) | 16 HV channels coordinated with `Children` |
| [`examples/instrument`](examples/instrument/bench_psu.py) | a SCPI instrument on a serial port |
| [`examples/daq`](examples/daq/daq_machine.py) | wrapping a separate DAQ process |
| [`examples/lab`](examples/lab/lab.py) | everything together, with a synoptic UI |

To build the documentation locally: `uv run --only-group docs mkdocs serve`.

## Development

```console
$ uv sync --all-extras --group dev      # or: pip install -e ".[all]" pytest pytest-asyncio ...
$ uv run pytest -n auto --dist worksteal  # in parallel (--slow adds the chaos test);
                                          # NATS tests need nats-server on PATH
                                          # (or NATS_SERVER_BIN)
$ uv run ruff check src tests examples && uv run mypy
```
