# Parameters

Parameters are the values that belong to a machine: what you read from the instrument
(**`Monitored`**) and what you set on it (**`Setting`**). They are declared on the class,
travel with the machine's state, show up in the UI and the CLI, and can drive rules.

```python
from enum import Enum
from typing import Literal

class Mode(Enum):
    SLOW = "slow"
    FAST = "fast"

class PowerSupply(DistributedStateMachine, domain="PSU"):
    voltage  = Monitored(float, unit="V", every=1.0, deadband=0.01)
    current  = Monitored(float, unit="A", every=1.0, limits=(0, 2.0))
    v_set    = Setting(float, unit="V", range=(0, 30), allowed_in=["off", "on"], default=0.0)
    mode     = Setting(Mode, default="slow")                  # the UI shows a select
    polarity = Setting(Literal["pos", "neg"], default="pos")  # so does this
    remote   = Setting(bool, default=False)                   # and a checkbox for this

    def read_voltage(self) -> float: ...
    def read_current(self) -> float: ...
    def write_v_set(self, value: float) -> None: ...
```

The link is by name: parameter `x` is read by `read_x()` and written by `write_x(value)`.
Either may be a plain function (it runs in the machine's worker thread) or `async def`.

## Monitored

| option | meaning |
|---|---|
| `type` | the value's type: `float`, `int`, `bool`, `str`, an `Enum`, a `Literal`, `list[float]`, a pydantic model... |
| `unit` | shown next to the value |
| `every` | poll period in seconds; `None` for a value your code computes (see below) |
| `deadband` | publish only changes larger than this (numbers only) |
| `limits` | `(low, high)`: the UI shows the value red outside, `outside_limits()` tests it — not enforced |
| `default` | the value before the first reading |
| `description` | shown as a tooltip |

What happens on each poll:

1. `read_x()` is called.
2. The result is converted to the declared type (an integer for a `float` parameter, a
   numpy array for a `list[float]`...).
3. If it differs from the last value (by more than `deadband`), it is **published**:
   every proxy, rule, UI and exporter sees it.
4. If `read_x()` raises, the value is kept, the quality becomes **`error`**, and the
   exception's message is shown in the UI and the local expert view (logged once, not on
   every poll). The next successful read restores quality `ok`.

**Computed values.** With `every=None` nothing is polled; assign the value in your code and
it is published:

```python
runs = Monitored(int, every=None, default=0)

async def on_stop(self) -> None:
    self.runs = self.runs + 1
```

## Setting

A `Setting` has the options of a `Monitored`, plus:

| option | meaning |
|---|---|
| `range` | `(low, high)`: values outside are refused |
| `allowed_in` | states in which the setting may be written; refused otherwise |

Whoever writes a setting — `await proxy.params.v_set.set(12)`, `fsm set PSU::PowerSupply.v_set 12`,
the UI, a parent machine — the write goes to the machine's own process and runs as a
command: in line with the others (behind a command that is running), never interrupted:

1. **ownership** is checked (`NotOwner` if someone else owns the machine);
2. the **state** must be in `allowed_in`;
3. the value must convert to the **type** (`"abc"` is not a float; `"warp"` is not a `Mode`);
4. it must lie within **`range`**;
5. `write_x(value)` is called — if it raises, the caller gets the error and the value
   doesn't change;
6. the new value is published, and `set()` returns it (converted: `12` → `12.0`).

Any failure in 2–4 raises **`SettingRejected`** with a readable message, before the
instrument is touched. A setting is not polled unless it has a `read_x()` and an `every`, in
which case the actual value is read back.

## Reading parameters

| where | how |
|---|---|
| in the machine itself | `self.voltage` — the current value |
| through a proxy or a handle | `psu.params.voltage.value`, `.quality`, `.error`, `.ts`, `.limits` |
| command line | `fsm get PSU::PowerSupply` or `fsm get PSU::PowerSupply.voltage` |
| UI | every panel; `<sm-value param="PSU::PowerSupply.voltage">` in HTML panels |

**Quality** is one of:

`ok`
:   a fresh value.

`error`
:   the reader is failing; the value is the last good one.

`stale`
:   the machine is DEAD or UNKNOWN, or the value is still being fetched; the value is the
    last one seen.

Rules see `error` and `stale` values as *unknown*, so they never act on them (see
[stale information](rules.md#stale-information)).

## Parameters in rules

```python
trip      = on.to(fault).when(current.above(2.0))                  # own parameter
overload  = ok.to(warn).when(psu.params.current.between(1.5, 2.0)) # a child's parameter
out       = ok.to(warn).when(current.outside_limits())             # declared limits
```

Every published change re-evaluates the rules of the machine and of every machine that
watches it.

## Large values

Parameters are meant for a machine's *key* values. Arrays work, within limits:

- **Size.** A value must fit in one bus message: NATS's `max_payload`, 1 MiB by default.
  The in-memory bus applies the same limit, so you find out on your laptop. A value too
  large is not published: the parameter gets quality `error` with the reason ("value too
  large (2.15 MiB > 1.00 MiB): send bulk data out of band"), logged once, and the machine
  keeps the value locally and keeps working. A command too large raises `PayloadTooLarge`
  at the caller. `Tree.local(..., max_payload=...)` mirrors a server configured with
  another limit.
- **Speed.** Values above 64 KB are validated, encoded and compared in the worker thread,
  in chunks, then kept encoded; returning a **numpy array** from `read_x()` is the cheapest.
  `self.frame` then decodes the value on each access, so read it sparingly.
- **Rules** should test summary parameters (a maximum, a mean, a count), not the array.

For images, waveforms and event data, keep the data out of fsm and publish a pointer:

```python
frame_max  = Monitored(float, every=0.5)       # a summary for rules and trends
last_frame = Monitored(str, every=0.5)         # a file name or frame id: where the data is
```

The [DAQ guide](daq.md) shows the full pattern.

## Watching every change

A runtime calls `on_parameter_change` callbacks for every published change of the machines
it hosts — that is how the [exporters](exporters.md) work:

```python
runtime.on_parameter_change(lambda change: print(change.machine, change.param, change.value))
```

## Names to avoid

A parameter cannot use a name python-statemachine already uses on the class (`events`,
`states`, `send`, `model`...). fsm refuses such a class at definition time with a clear
message — rename the parameter (`event_count`).
