# Wrapping instruments

Most machines wrap one instrument: a power supply on GPIB, a chiller on RS-232, a digitizer
behind a vendor library. This guide covers the patterns that make such a wrapper robust.
The complete example is
[`examples/instrument/bench_psu.py`](../examples/instrument.md): a SCPI power supply on a
serial port, with a simulator.

## Open the instrument in `__init__`

```python
class BenchPSU(DistributedStateMachine, domain="BENCH", name="psu"):
    def __init__(self, port: str = "sim") -> None:
        self.scpi = Scpi(port)          # open the driver first...
        super().__init__()              # ...then let python-statemachine set up
```

Constructor arguments come from `instance(BenchPSU, port="/dev/ttyUSB0")` in Python or from
[`deploy.yaml`](deployment.md#deployyaml) when you run it with `labfsm run`:

```yaml
--8<-- "examples/instrument/deploy.yaml"
```

Give every argument a default that works without hardware (a simulator), so the machine
also runs on a laptop and in tests.

## Blocking calls are fine — in the right places

PyVISA, pyserial and most vendor libraries block. labfsm runs these in **the machine's own
worker thread**, never on the event loop:

| your code | where it runs |
|---|---|
| `read_x()`, `@reads` methods, `write_x(value)` | the worker thread (or the event loop if `async def`) |
| plain callbacks: `on_switch_on`, `on_enter_off`, `before_*`, `after_*`... | the worker thread |
| `async def` callbacks | the event loop — use `await self.run_blocking(fn, *args)` for blocking calls |
| guards (`cond=` methods) | the event loop, inline: keep them fast and non-blocking |

One thread per machine means a hung instrument freezes only its own machine, and calls to
one instrument never overlap. If several machines share one physical bus (a GPIB adapter, a
daisy-chained RS-485 line), put a lock shared between them around each transaction.

### Lock around every transaction

Polling and commands share the port, so make each request/response atomic:

```python
--8<-- "examples/instrument/bench_psu.py:scpi"
```

## One call, several values

If a driver call returns several values, make the call once, in one
[`@reads`](parameters.md#reading-several-parameters-at-once) method:

```python
temp     = Monitored(float, unit="°C")
humidity = Monitored(float, unit="%")

@reads(temp, humidity, every=2.0)
def read_climate(self) -> tuple[float, float]:
    t, rh = self.scpi.query("READ?").split(",")      # "21.4,48.0"
    return float(t), float(rh)
```

The values belong to the same moment, and a failed call marks both. Don't assign the second
one from inside a reader of the first (`self.humidity = ...` in `read_temp()`): when the call
raises, `humidity` would keep its old value with quality `ok`. The
[DAQ example](../examples/daq.md) reads four parameters this way. For values that take one
query each, as in the supply above, write a `read_x()` for each.

## Lost connections

When a reader raises, the quality of every parameter it reads becomes `error`, the message is
shown in the local expert view and next to the value, and the last good value is kept. Readers
are retried at their normal interval, so the value recovers by itself when the instrument
answers again.

Comparisons on such a value are *unknown* to rules; only
[`unreliable()`](rules.md#failing-safe-unreliable) sees the failure, one reading at a time. To
act on the lost **connection**, expose the link status as a parameter that never raises:

```python
link = Monitored(str, every=0.5, default="unknown")     # "ok" or "lost"

def read_link(self) -> str:
    try:
        self.identity = self.scpi.query("*IDN?")
        return "ok"
    except (OSError, TimeoutError):
        return "lost"

link_lost = (off.to(offline) | on.to(offline)).when(link.equals("lost"))
link_back = offline.to(off).when(link.equals("ok"))
```

Now the machine *and its parents* know: a coordinator can treat `psu.is_("offline")` like
any fault.

## Reconnecting

Give the machine a `reconnect()` method. The local expert view shows a **reconnect driver**
button for machines that have one, and scripts can call it too:

```python
def reconnect(self) -> None:
    self.scpi.reopen()
```

```python
await psu.control("reconnect")
```

## Restarts and shutdown

The process hosting a machine can stop while its hardware carries on: it crashes, or you
restart it to upgrade. Two hooks decide what happens to the hardware, and both are optional.

**After a (re)start**, `fsm_resume()` says which state to start in. Without it, a machine
starts in its initial state and runs that state's entry callbacks, as on a first start. If
the initial state is your safe state (`off`, with an `on_enter_off()` that switches the
output off), that default *drives the hardware to safe*. If you would rather keep what the
hardware is doing, ask it:

```python
def fsm_resume(self) -> str | None:
    try:
        return "on" if self.scpi.query("OUTP?") == "1" else "off"
    except (OSError, TimeoutError):
        return None                     # can't tell: start in the initial state
```

The machine then starts in that state **without** running its entry callbacks: the hardware
is already there, so nothing is sent to it. `fsm_resume()` runs once, while the machine is
constructed, after your `__init__` opened the instrument. It must be a plain `def`, and it
may block. Return:

- the id of a **top-level state** that you can **verify on the hardware**: `on` when the
  output is on, `off` when it is off;
- `None` when you can't tell (the instrument does not answer): the default applies.

Be careful with transitional states. A supply found half-way up a ramp is in `ramping`, but
no ramp is running any more. Return the state you can stand behind (`on`, or `off` and
ramp down), or let a rule finish the job (`ramping.to(on).when(at_target)`). If
`fsm_resume()` raises, or returns an unknown state, the machine starts in its initial state
and the error goes to the log.

**On a normal stop** (Ctrl+C, `SIGTERM`, `systemctl stop`, closing a `Tree`), the runtime
stops taking commands, interrupts the running command, stops polling, and calls
`fsm_shutdown()`:

```python
def fsm_shutdown(self) -> None:
    with contextlib.suppress(OSError, TimeoutError):
        self.scpi.write("OUTP 0")
```

Call the driver directly: the machine does not change state any more, since nobody would
see it. A plain `def` runs in the worker thread, an `async def` on the event loop. The
runtime waits for the hooks of all its machines up to `shutdown_timeout` (10 s by default,
`DomainRuntime(..., shutdown_timeout=...)`). Whether a normal stop should switch things
off is a policy choice: leave the hook out if the hardware should keep running while the
software restarts.

| the process... | `fsm_shutdown()` | at the next start |
|---|---|---|
| is stopped (Ctrl+C, `SIGTERM`) | called | `fsm_resume()`, or the initial state |
| crashes, is killed (`SIGKILL`), loses power | not called | `fsm_resume()`, or the initial state |

A crash calls nothing, so hardware protection must not depend on `fsm_shutdown()`. It is a
courtesy for orderly stops. For crashes, use the hardware's own watchdog or interlock.

## Slow, multi-step operations

A callback that sets a voltage, waits for it to settle, then enables the output should not
`time.sleep()` in the worker thread (it would hold up polling, and could not be
interrupted). Make it `async`:

```python
async def on_switch_on(self) -> None:
    await self.run_blocking(self.scpi.write, f"VOLT {self.v_set}")
    await asyncio.sleep(0.1)                      # settle; polling carries on meanwhile
    await self.run_blocking(self.scpi.write, "OUTP 1")
```

or keep it blocking and wait with `self.fsm_sleep()` instead of `time.sleep()`:

```python
def after_ramp_up(self) -> None:
    for v in range(0, 1001, 50):
        self.scpi.write(f"VOLT {v}")
        self.fsm_sleep(0.5)        # readings go on meanwhile; returns early if interrupted
```

A command that takes a while can be **interrupted**: by a rule (a trip), by an event marked
`.interrupts()` (a `stop`), or by `abort`. Three habits make that safe:

- put long work in a callback of the *transitional* state (`after_ramp_up()`,
  `on_enter_ramping()`), not in `on_ramp_up()`, which runs while the machine still says
  `off`, so the rules of `ramping` would not apply to it;
- wait with `fsm_sleep()` (blocking) or `await` (async), never `time.sleep()`;
- make hardware safe where the safe state is *entered* (`on_enter_off()` zeroing the
  output), so it happens whatever was interrupted.

[Long commands and interruption](commands.md) explains all of it; the
[HV ramp example](../examples/ramp.md) puts it together.

For operations that take more than a few seconds, or whose duration you don't control
(configuring a digitizer), don't make the command wait at all: model them as
**transitional states** ended by a rule. See [Rules and interlocks](rules.md#transitional-states).

!!! warning "Command timeouts"

    `send()` waits 5 s by default for the owner side's verdict, which includes running the
    transition's callbacks. A longer callback makes the caller get `CommandTimeout`, but the
    command runs on (use `abort` to stop it). Pass `timeout=` for the occasional slow
    command, or use a transitional state.

## The whole machine

```python
--8<-- "examples/instrument/bench_psu.py:machine"
```

## Checklist

- [x] Every constructor argument has a simulator-friendly default.
- [x] One lock around each request/response.
- [x] Readers raise on failure (quality `error`) — and a `link` parameter for rules.
- [x] Slow sequences are `async` with `run_blocking`, or wait with `fsm_sleep()`, or are
      transitional states.
- [x] `stop`/`emergency_off` are marked `.interrupts()`.
- [x] A `reconnect()` method.
- [x] `fsm_resume()` if the machine should keep what the hardware is doing after a restart;
      `fsm_shutdown()` if a normal stop should leave it safe.
- [x] Interlocks that protect hardware are also in hardware.
