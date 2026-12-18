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
[`deploy.yaml`](deployment.md#deployyaml) when you run it with `fsm run`:

```yaml
--8<-- "examples/instrument/deploy.yaml"
```

Give every argument a default that works without hardware (a simulator), so the machine
also runs on a laptop and in tests.

## Blocking calls are fine — in the right places

PyVISA, pyserial and most vendor libraries block. fsm runs these in **the machine's own
worker thread**, never on the event loop:

| your code | where it runs |
|---|---|
| `read_x()`, `write_x(value)` | the worker thread (or the event loop if `async def`) |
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

## Lost connections

When a reader raises, the parameter's quality becomes `error`, the message is shown in the
local expert view and next to the value, and the last good value is kept. Readers are retried
at their normal interval, so the value recovers by itself when the instrument answers again.

But a rule cannot react to a failing reader: its predicates read the value as *unknown*. To
**act** on a lost connection, expose the link status as a parameter that never raises:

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
- [x] Interlocks that protect hardware are also in hardware.
