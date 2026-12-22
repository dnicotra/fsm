---
hide:
  - navigation
---

# labfsm

**A lightweight, pure-Python way to run hierarchical, distributed state machines with their
key parameters — for when Tango Controls or EPICS is too much.**

You have a lab: a power supply here, a chiller there, a digitizer on another PC. Each one
has a few states (*off*, *on*, *fault*), a few values worth watching (voltage, temperature,
event rate) and a few settings. Something has to switch them on in the right order, stop
the run when one of them trips, and show everybody what is going on.

`labfsm` lets you write each instrument as a [python-statemachine](https://python-statemachine.readthedocs.io/)
class, run it on whichever PC the instrument is plugged into, and coordinate them with
higher-level machines — in the style of CERN's SMI++: **commands go down, states go up,
and rules react to what the children are doing.**

```python
from statemachine import State
from labfsm import Child, DistributedStateMachine, Monitored, Setting

class PowerSupply(DistributedStateMachine, domain="PSU"):
    off = State(initial=True); on = State(); fault = State()

    switch_on  = off.to(on)
    switch_off = on.to(off)
    reset      = fault.to(off)

    current = Monitored(float, unit="A", every=1.0)          # polled from read_current()
    v_set   = Setting(float, unit="V", range=(0, 30))         # written by write_v_set()

    trip = on.to(fault).when(current.above(2.0))             # fires by itself

    def read_current(self) -> float:
        return float(self.dev.query("MEAS:CURR?"))           # blocking is fine

    def write_v_set(self, value: float) -> None:
        self.dev.write(f"VOLT {value}")


class Measurement(DistributedStateMachine, domain="LAB"):
    idle = State(initial=True); ready = State(); error = State()
    psu = Child("PSU::PowerSupply")                          # may run on another PC

    configure = idle.to(ready)
    recover   = error.to(idle)
    to_error  = ready.to(error).when(psu.is_("fault") | psu.is_dead())

    async def on_configure(self):
        await self.psu.params.v_set.set(12.0)                # commands go down...
        await self.psu.send("switch_on")                     # ...states come back up
```

The same code runs **in one process** while you develop and test it, and **across PCs** over
[NATS](https://nats.io) when you deploy it. Nothing in it mentions the network.

<div class="grid cards" markdown>

-   :material-rocket-launch: **Get started**

    ---

    Install it, write a first machine, connect machines, spread them over processes.

    [:octicons-arrow-right-24: Tutorial](getting-started/index.md)

-   :material-book-open-variant: **Learn the concepts**

    ---

    Domains, children and peers, `.when()` rules, parameters, liveness, ownership.

    [:octicons-arrow-right-24: Concepts](concepts.md)

-   :material-flask: **See examples**

    ---

    A heater, a vacuum interlock, an HV crate, a serial instrument, a DAQ, a whole lab.

    [:octicons-arrow-right-24: Examples](examples/index.md)

-   :material-console: **Look things up**

    ---

    The command line, configuration files, the Python API, the wire protocol.

    [:octicons-arrow-right-24: Reference](reference/index.md)

</div>

## What you get

<div class="grid" markdown>

:material-state-machine: **It is python-statemachine**
{ .card }

States, transitions, guards, callbacks, `TransitionNotAllowed`, diagrams: everything keeps
working. Without a runtime, a `DistributedStateMachine` *is* a `StateMachine`.

:material-sitemap: **Hierarchy**
{ .card }

`Child`, `Children("HV::ch{00..15}")` and read-only `Peer` relationships; commands down,
states up, group aggregates such as `chans.any("tripped")`.

:material-lightning-bolt: **Rules**
{ .card }

`.when(predicate)` makes a transition automatic. Predicates compose with `| & ~`, double
as guards, and never fire on stale information.

:material-gauge: **Parameters**
{ .card }

`Monitored` values polled from your driver, one by one or several per call, `Setting`s
validated before they reach it,
with units, limits, quality and live trends.

:material-lan-disconnect: **Robust distribution**
{ .card }

Heartbeats, `DEAD` and `UNKNOWN`, sequence numbers, snapshot resynchronisation — tested by
killing processes and cutting the network at random.

:material-account-lock: **Ownership**
{ .card }

Take and release machines, ownership flowing down the tree, excluding a child, manual mode
— the SMI++ way of sharing a lab.

:material-monitor-dashboard: **Web UI**
{ .card }

Generated panels for every machine, per-machine layouts, and hand-drawn HTML synoptics with
hot reload. No JavaScript build step.

:material-console-line: **Command line**
{ .card }

`labfsm run`, `labfsm tree`, `labfsm send`, `labfsm watch`, `labfsm take`, `labfsm diagram`... everything
the UI can do, scriptable.

</div>

![The example lab's synoptic](assets/screenshots/ui-synoptic.png){ .screenshot }
*The example lab's synoptic page: a chiller, a power supply, a digitizer and four HV
channels, coordinated by a `Measurement` machine — all of it simulated, so you can run it
right now.*

## Is it for you?

`labfsm` is for small to medium setups: a test bench, a detector prototype, a lab with a handful
of instruments on a few PCs, run by the people who also write the analysis code. It is
deliberately small: no historian, no alarm system, no free-standing datapoints, no
authentication. If you need those, you probably need [Tango or EPICS](why-not-tango-epics.md).

```console
$ pip install "labfsm[nats,ui]"
$ git clone https://github.com/dnicotra/labfsm.git && cd labfsm      # for the examples
$ labfsm run examples/lab/lab.py --ui                               # open http://localhost:8080
```
