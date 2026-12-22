# 1. Your first machine

We'll wrap one instrument, a heater, as a labfsm machine. It has three states, a temperature
we read, a target we set, and a protective rule. The complete file is
[`examples/hello/heater.py`](https://github.com/dnicotra/labfsm/blob/main/examples/hello/heater.py).

```mermaid
stateDiagram-v2
    direction LR
    [*] --> off
    off --> heating : switch_on
    heating --> off : switch_off
    heating --> overheated : overheat (automatic)
    overheated --> off : reset
```

## The machine

```python
--8<-- "examples/hello/heater.py:machine"
```

Let's take it piece by piece.

### A python-statemachine class with a domain

```python
class Heater(DistributedStateMachine, domain="LAB"):
    off = State(initial=True)
    heating = State()
    overheated = State()

    switch_on = off.to(heating)
```

This is exactly how you write a [python-statemachine](https://python-statemachine.readthedocs.io/)
`StateMachine`; `DistributedStateMachine` is a subclass of it. The only new thing is
`domain="LAB"`: the machine's full name is `"LAB::Heater"`. A *domain* is the unit you
deploy — later, each process will host one or more domains.

Callbacks work as usual: `on_switch_on` runs when `switch_on` is taken, `on_enter_off` when
entering `off`, and so on.

### Parameters: what you read and what you set

```python
temperature = Monitored(float, unit="°C", every=0.2, limits=(0, 80))
target = Setting(float, unit="°C", range=(20, 70), default=40.0)
```

A **`Monitored`** parameter is a value read from the instrument. labfsm calls
`read_temperature()` every 0.2 s and publishes the value whenever it changes. The `limits`
are for display (the UI paints the value red outside them) and for the `outside_limits()`
predicate. (If one call to your instrument returns several values, one method can
[read them all](../guides/parameters.md#reading-several-parameters-at-once).)

A **`Setting`** is a value you write. Whoever sets it — a script, the command line, the
UI, another machine — the value is checked against its type and `range` first, then
`write_target(value)` is called. Out of range, the caller gets a `SettingRejected` and the
instrument is never touched.

!!! note "Blocking calls are fine"

    `read_temperature()` would normally talk to the hardware through PyVISA or pyserial and
    block for a few milliseconds. That's expected: labfsm runs your readers, writers and
    plain (non-`async`) callbacks in a worker thread dedicated to this machine, so a slow
    instrument never freezes anything else.

### A rule

```python
overheat = heating.to(overheated).when(temperature.above(75))
```

`.when(...)` turns a transition into an **automatic** one. Nobody sends `overheat`: the
machine takes that transition by itself as soon as it is `heating` and the temperature is
above 75 °C. Rules are re-checked whenever something they could depend on changes.

## Run it

The bottom of the file drives the heater from a script:

```python
--8<-- "examples/hello/heater.py:main"
```

```console
$ python examples/hello/heater.py
state: off | events allowed: ['switch_on']
switch_on -> heating
temperature 50.4 °C
rejected: target: 90.0 is outside range [20, 70]
simulating a stuck relay...
state: overheated at 88.9 °C
reset -> off
```

`Tree.local(Heater)` hosts the machine in this process, on an in-memory bus.
`tree.get(...)` returns a **handle**: the same object you would get for a machine running on
another PC. Through it you can:

- read the state, `heater.state`, and the events allowed in it, `heater.allowed_events`;
- send events with `await heater.send("switch_on")`, which returns the new state;
- read parameters with `heater.params.temperature.value` (and `.quality`, `.unit`...);
- write settings with `await heater.params.target.set(55)`;
- wait for things with `await heater.wait_for("overheated")` and
  `await heater.wait_param("temperature", lambda v: v > 50)`.

## Host it, with the web UI

`labfsm run` hosts every machine a file defines (here `MACHINES = [Heater]`):

```console
$ labfsm run examples/hello/heater.py --ui
```

Open <http://localhost:8080/>, click **LAB::Heater**: you get a panel generated from the
class — the state, a button for each event allowed right now, the temperature with its unit,
an input for the target that refuses values out of range, a live trend and the state
diagram.

![A generated panel](../assets/screenshots/ui-generated-panel.png){ .screenshot width="560" }

*A generated panel (this one is the example lab's digitizer).*

## Without labfsm

A `DistributedStateMachine` that no runtime hosts is just a python-statemachine
`StateMachine`, which makes unit tests easy:

```python
heater = Heater()
heater.switch_on()
assert heater.heating.is_active
assert heater.target == 40.0      # parameters read like attributes
```

**Next:** [machines working together →](coordinating.md)
