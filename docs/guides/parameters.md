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
One method can also [read several parameters](#reading-several-parameters-at-once).

## Monitored

| option | meaning |
|---|---|
| `type` | the value's type: `float`, `int`, `bool`, `str`, an `Enum`, a `Literal`, `list[float]`, a pydantic model... |
| `unit` | shown next to the value |
| `every` | poll period of `read_x()` in seconds (default 1.0); `None` for a value your code computes (see below) |
| `polled_in` | states in which `read_x()` is polled (default: all; [below](#polling-only-in-some-states)) |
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

## Polling only in some states

Some readings make sense, or are possible, only in some states: a board's temperature once
the board is found, a current while the output is on. Name those states in `polled_in`:

```python
temp = Monitored(float, unit="°C", every=1.0, polled_in=["found", "ready"])
```

- On entering one of these states from another, the value is read **at once**, then every
  `every` seconds.
- In the others `read_temp()` is not called. The parameter keeps its last value with quality
  **`inactive`**: comparisons on it are *unknown*, so no rule fires on an old value, and
  [`unreliable()`](rules.md#failing-safe-unreliable) is false, since nothing is wrong. A
  read that fails while polled still gives `error`.
- After entering, the value stays `inactive` until the first new reading: a rule never compares
  the one from last time.
- A read still running when the state changes is discarded, its failure included: switching
  a device off under its reader is not an error.
- A value your code assigns (`self.temp = 0.0` in `on_enter_off`) is published with quality
  `ok` as usual. Assign it in an `on_enter_` or `after_` callback; earlier ones run before the
  state changes, and leaving it then marks the value `inactive`.

The names are checked when the class is defined; a compound state stands for all its
substates. With `@reads`, `polled_in` goes on the decorator, like `every`. A `Setting` that is
read back may have one too: outside those states it is just not read back, and keeps its
value and quality `ok`.

Do not use it on a reading that must be watched in every state: a trip on it is blind in the
states left out.

## Reading several parameters at once

Often one hardware call yields several values. Decorate one method with `@reads`, naming the
parameters it reads, instead of writing a `read_x()` for each:

```python
from labfsm import DistributedStateMachine, Monitored, reads

class Daq(DistributedStateMachine, domain="DAQ"):
    board_online = Monitored(bool)
    board_name   = Monitored(str | None)

    @reads(board_online, board_name, every=5.0)
    def read_boards(self):
        boards = self.fastic.list_boards()
        return bool(boards), (boards[0] if boards else None)
```

The method's name is free, and it may be `async def`. It returns one of:

- a **tuple or list** with one value per parameter, in the order of the decorator (also for
  a single parameter: `return (value,)`);
- a **dict** keyed by parameter name. Parameters left out keep their value and quality.

What happens on each poll:

1. Each value is converted, compared (`deadband`) and published on its own. One that does
   not convert gives *that* parameter quality `error`; the others are published normally.
2. All of them are updated together: rules, in this machine or in one that watches it, never
   see some new values next to old ones. (One exception: after a reconnection, values too
   large for the machine's snapshot arrive one by one.)
3. If the method raises, or returns anything else (a wrong number of values, an unknown
   key), **every** parameter gets quality `error` with the same message, so
   [`unreliable()`](rules.md#failing-safe-unreliable) is true for each.

`every` (default 1.0) and `polled_in` belong to the reader: declaring them on one of the
parameters is an error when the class is defined. So is a parameter with two readers, be it two `@reads`
or a `@reads` and a `read_x()`. Changing the poll interval of one of the parameters at runtime
changes the reader's, hence that of all of them.

A `Setting` can be read back this way too; writes still go through `write_x()`. A subclass
that overrides the method without decorating it again (a simulated device, say) keeps the
declaration.

The [DAQ example](../examples/daq.md) reads its four health parameters from one status call.

## Setting

A `Setting` has the options of a `Monitored`, plus:

| option | meaning |
|---|---|
| `range` | `(low, high)`: values outside are refused |
| `allowed_in` | states in which the setting may be written; refused otherwise (the names are checked when the class is defined) |
| `immediate` | `True`: written at once even while a command runs ([below](#adjusting-a-setting-while-a-command-runs)) |

Whoever writes a setting — `await proxy.params.v_set.set(12)`, `labfsm set PSU::PowerSupply.v_set 12`,
the UI, a parent machine — the write goes to the machine's own process and runs as a
command: in line with the others (behind a command that is running, unless the setting is
`immediate`), never interrupted:

1. **ownership** is checked (`NotOwner` if someone else owns the machine);
2. the **state** must be in `allowed_in`;
3. the value must convert to the **type** (`"abc"` is not a float; `"warp"` is not a `Mode`);
4. it must lie within **`range`**;
5. `write_x(value)` is called — if it raises, the caller gets the error and the value
   doesn't change;
6. the new value is published, and `set()` returns it (converted: `12` → `12.0`).

Any failure in 2–4 raises **`SettingRejected`** with a readable message, before the
instrument is touched. A setting is not polled unless it has a `read_x()` and an `every`, in
which case the actual value is read back, or a
[`@reads`](#reading-several-parameters-at-once) method reads it back with other parameters.


### Adjusting a setting while a command runs

A write normally waits for a command that is running: changing `target` while a ramp to the
old target is half done would leave the ramp half-applied, or silently ignored. Settings
meant to be adjusted live opt out:

```python
ramp_rate = Setting(float, unit="V/s", range=(1, 100), default=10, immediate=True)
target    = Setting(float, unit="V", range=(0, 3000))             # waits for the command

def after_ramp_up(self) -> None:
    while self.voltage < self.target:
        self.step(self.ramp_rate)          # read at every step: a change applies at once
        self.fsm_sleep(1.0)
```

An `immediate` write:

- is checked as usual (ownership, `allowed_in` against the **current** state, type,
  `range`) and refused at once if it fails;
- calls `write_x()` through the machine's worker thread, so it never overlaps the running
  command's own driver calls;
- is published at once, and the running callback sees the new value the next time it reads
  `self.x`;
- does not interrupt anything: the command goes on. To stop, send `stop` or `abort`
  ([interrupting a command](commands.md#interrupting-events)).

Immediate writes keep their order among themselves. With a *blocking* callback, the write
reaches the driver at the callback's next `fsm_sleep()`; a callback that uses
`time.sleep()` holds the worker thread, and the write (and its reply) wait until it
returns. `async` callbacks free the thread at every `await`.

## Reading parameters

| where | how |
|---|---|
| in the machine itself | `self.voltage` — the current value |
| through a proxy or a handle | `psu.params.voltage.value`, `.quality`, `.error`, `.ts`, `.limits` |
| command line | `labfsm get PSU::PowerSupply` or `labfsm get PSU::PowerSupply.voltage` |
| UI | every panel; `<sm-value param="PSU::PowerSupply.voltage">` in HTML panels |

**Quality** is one of:

`ok`
:   a fresh value.

`error`
:   the reader is failing; the value is the last good one.

`inactive`
:   the value is [not polled](#polling-only-in-some-states) in the machine's current state; it is
    the last one read. Nothing is wrong.

`stale`
:   the machine is DEAD or UNKNOWN, or the value is still being fetched; the value is the
    last one seen.

Rules see `error`, `inactive` and `stale` values as *unknown*, so they never act on them (see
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

For images, waveforms and event data, keep the data out of labfsm and publish a pointer:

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

It is called once per parameter, also for the parameters of one `@reads` method: use the value
it is given, since the machine's other parameters may be about to change too.

## Names to avoid

A parameter cannot use a name python-statemachine already uses on the class (`events`,
`states`, `send`, `model`...). labfsm refuses such a class at definition time with a clear
message — rename the parameter (`event_count`).
