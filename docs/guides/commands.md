# Long commands and interruption

Some commands take time: ramping high voltage, configuring a digitizer, cooling down. This
page explains what a machine does while such a command runs, how a rule, a `stop` or an
`abort` cuts it short, and how to write callbacks that can be cut short safely.

The [HV ramp example](../examples/ramp.md) shows everything on this page in about a
hundred lines.

## In short

While a command's callbacks run:

| | |
|---|---|
| **the published state** | follows the machine: a callback running in the target state is published in that state |
| **readings** | keep being polled (from `async` callbacks, and from blocking ones that wait with `fsm_sleep()`) |
| **rules** | keep being evaluated; one that becomes enabled **interrupts** the command, then fires |
| **events marked `.interrupts()`** | interrupt the command, if they are allowed in the current state |
| **`abort`** | interrupts the command and drops the commands waiting behind it |
| **other commands and setting writes** | wait in line, except writes of [`immediate` settings](parameters.md#adjusting-a-setting-while-a-command-runs), which are made at once |

Rule-fired transitions, setting writes and control actions are never interrupted.

## How a machine runs its commands

A hosted machine does **one thing at a time**: one command, or one cascade of automatic
transitions. Commands are taken in arrival order. When the machine is free again it takes,
in this order:

1. the **rules** enabled by what just happened (a cascade, until no rule applies);
2. **interrupting events** waiting (see [below](#interrupting-events));
3. **ordinary commands**, in arrival order.

```mermaid
flowchart LR
    cmd(["commands"]) --> S{"scheduler"}
    urgent(["stop, abort"]) --> S
    changes(["parameter and<br/>related-machine changes"]) --> S
    S -- "one at a time" --> A["running action<br/>(a command, or a rule cascade)"]
    S -. "interrupts a command:<br/>enabled rule, interrupting event, abort" .-> A
    A --> pub(["state publications"])
```

The scheduler keeps working while an action runs: it publishes state changes, evaluates
the rules after every relevant change, and serves interrupting events and `abort` at once.

## Where long work goes

python-statemachine calls a transition's callbacks in a fixed order, and the machine is in
the **source** state for the first ones and in the **target** state for the others:

| callback | the machine is in |
|---|---|
| `before_<event>()` | the source state |
| `on_exit_<source>()` | the source state |
| `on_<event>()` | the source state |
| `on_enter_<target>()` | the target state |
| `after_<event>()` | the target state |

This decides what the rest of the system sees and which rules apply while the callback
runs. Put long work in the target state's callbacks, `on_enter_<target>()` or
`after_<event>()`, and give it a target state that says what is happening:

```python
ramp_up = off.to(ramping)                                    # a transitional state
trip    = ramping.to(tripped).when(current.above(100))       # applies during the ramp

def after_ramp_up(self) -> None:                             # runs in `ramping`
    ...
```

A ramp written in `on_ramp_up()` runs while the machine still says `off`: the UI shows `off`,
and the rules of `ramping` (the trip) do not apply.

For operations that take more than a few seconds, or whose duration you don't control (a
DAQ configuring, a cryostat cooling), don't make the command wait at all: let the callback
start the operation and return, and let a rule end the transitional state when the device
reports that it is done. See [transitional states](rules.md#transitional-states).

## Rules interrupt commands

A rule that becomes enabled while a command's callback runs does not wait for the command
to finish. It **interrupts** the command, then fires:

```mermaid
sequenceDiagram
    participant Op as operator
    participant HV as HV::supply
    participant Dev as supply (hardware)
    Op->>HV: ramp_up
    HV->>HV: off → ramping, after_ramp_up() starts
    loop every 0.1 s
        HV->>Dev: VOLT +50
    end
    Dev-->>HV: current 500 µA (a spark)
    Note over HV: trip is enabled:<br/>after_ramp_up() is interrupted
    HV-->>Op: ramp_up → "ramping"
    HV->>HV: trip: ramping → tripped
    HV->>Dev: VOLT 0 (on_enter_tripped)
```

What the sender of the interrupted command gets depends on how far the command got:

| the rule interrupted the command... | the sender gets |
|---|---|
| after it entered its target state (`on_enter_`/`after_` callbacks) | **success**: the new state, as usual. The transition happened; the rule took over sooner than it would have anyway |
| before (in `before_`/`on_` callbacks, still in the source state) | **`CommandInterrupted`**; the machine is still in the source state, and the rule fires from there |

A rule that **completes** the command's work, rather than protecting against something,
should let the command finish. Opt it out with `interrupt=False`:

```python
ramped = ramping.to(on).when(voltage_at_target, interrupt=False)    # let the last step finish
trip   = ramping.to(tripped).when(current.above(100))               # interrupts (default)
```

Rules interrupt only while a callback of yours is running: a command that has finished its
callbacks and is completing is let to complete. "Yours" means the callbacks found by name
(`on_ramp_up`, `after_ramp_up`, `on_enter_ramping`...); callbacks attached with a decorator
(`@ramp_up.on`) are not tracked, so rules do not interrupt them. Interrupting events and
`abort` cut them short all the same.

Rule-fired transitions are never interrupted, by rules or by anything else: the protective
action of a trip (`on_enter_tripped()` dropping the output) always runs to the end.

## Interrupting events

Commands normally wait in line. Mark the events that must not wait:

```python
ramp_down = (ramping.to(off) | on.to(off)).interrupts()
```

or, inside nested state bodies, with the function form:

```python
from labfsm import interrupts

ramp_down = interrupts(ramping.to(off) | on.to(off))
```

Sent while another command runs, an interrupting event goes through the usual checks first
(ownership, manual mode). Then:

- if it is **allowed in the current state**, it interrupts the running command and runs at
  once. The interrupted sender gets `CommandInterrupted`;
- otherwise it waits for the running action to end, and then runs before any ordinary
  command.

A running rule cascade is not interrupted: an interrupting event waits for it.

Good candidates are the events that make things safe: `stop`, `ramp_down`, `power_off`,
`emergency_off`, `disarm`. Don't mark events that start work: two operators pressing
different buttons would keep cutting each other's commands short.

## Abort

`abort` interrupts the running command without a transition, and drops the commands
waiting behind it:

```python
interrupted = await hv.abort()        # True if a command was running
```

```console
$ labfsm abort HV::supply
HV::supply: interrupted
ramping
```

In the UI, the generated button rows (`<sm-buttons>` without `only=`) end with an **abort**
button.

- The interrupted sender, and every sender whose command was dropped, gets
  `CommandInterrupted` ("aborted by alice before it ran" for the dropped ones).
- Waiting interrupting events are not dropped.
- Rule cascades, setting writes and control actions are not interrupted.
- `abort` obeys ownership like any command. A parent's `abort` (`self.psu.abort()`) is
  skipped if the child is excluded, and ignored by a child in manual mode.

`abort` stops the *work*, not the state. A machine aborted in the middle of a ramp stays in
`ramping`, with nothing ramping. Make sure every transitional state has a way out that an
operator can send (here `ramp_down` from `ramping`).

## What an interruption does and does not undo

- **The state.** Interrupted before entering its target, the machine stays in its source
  state. Interrupted after, it is in the target state. It is never in between.
- **Side effects are not undone.** Commands already sent to the hardware stay sent, and exit
  callbacks that already ran are not rolled back. Put the "make it safe" actions in the
  transition that interrupts (`on_enter_off()` setting 0 V, `on_enter_tripped()` dropping
  the output), or in a `finally:` block of the interrupted callback.
- **Timeouts are not interruptions.** A caller whose `send()` timed out
  (`CommandTimeout`) stops waiting, but the command runs on. Use `abort` to stop it.

## Writing callbacks that can be interrupted

### `async` callbacks

An interrupted `async` callback gets `asyncio.CancelledError` at its next `await`:

```python
async def after_ramp_up(self) -> None:
    try:
        for volts in range(0, 1001, 50):
            await self.run_blocking(self.dev.write, f"VOLT {volts}")
            await asyncio.sleep(0.1)          # interrupted here...
    finally:
        await self.run_blocking(self.dev.unlock_front_panel)   # ...cleanup still runs
```

- A `finally:` block runs, so use it for cleanup.
- **Never swallow `CancelledError`.** An `except Exception:` is fine, since
  `CancelledError` is not an `Exception`. A bare `except:` or `except BaseException:` that
  does not re-raise keeps the callback running: the interruption then waits for it, and
  after 1 s labfsm logs "still running 1 s after being interrupted".
- An interrupted `await self.run_blocking(...)` returns at once, but the driver call itself
  finishes in the worker thread. Driver calls cannot be cut short.

### Blocking callbacks

A plain (non-`async`) callback runs in the machine's worker thread, and nothing can stop it
from outside. It has to cooperate:

```python
def after_ramp_up(self) -> None:
    volts = 0.0
    while volts < self.target:
        volts = min(volts + self.step, self.target)
        self.dev.write(f"VOLT {volts}")
        self.fsm_sleep(0.1)          # not time.sleep()
```

`self.fsm_sleep(seconds)`

:   Sleeps, but raises `CommandInterrupted` as soon as the command is interrupted. Don't
    catch it: let it end the callback. It also lets the machine's **readings** through
    while it waits: the parameter reads queued for the worker thread run inside the sleep.
    Without that, a blocking ramp would freeze the very readings (current, voltage) that
    its rules watch.

`self.fsm_interrupted`

:   `True` once the command has been interrupted. Check it between steps that are not
    sleeps (`if self.fsm_interrupted: return`).

!!! warning "`fsm_sleep()` is a yield point"

    Other calls for the same instrument run inside `fsm_sleep()`. Don't call it in the
    middle of a transaction, or while holding the driver's lock: a `threading.Lock` would
    deadlock, and an `RLock` would let a read slip into your transaction. Sleep between
    transactions:

    ```python
    with self.lock:                    # one transaction
        self.port.write(b"VOLT 500\n")
        reply = self.port.readline()
    self.fsm_sleep(0.1)                # then wait, lock released
    ```

A blocking callback that uses `time.sleep()` or a long driver call cannot be cut short,
and that matters more than it seems. The interruption still takes effect at once on the
state machine — the interrupting event runs and the state changes — but **the hardware does
not follow**: the worker thread stays busy until the old callback returns, so the new
state's blocking callbacks (`on_enter_off()` zeroing the output) wait for it, and so do the
readings. In the [ramp example](../examples/ramp.md#things-to-try) with `time.sleep()`, the
supply keeps ramping up for a second and a half while it says `off`, and a trip fires only
once the ramp is over. labfsm logs "a blocking callback is still running in the worker thread"
when this happens. Use `fsm_sleep()`.

Outside a command (in a reader, or without a runtime), `fsm_sleep()` is a plain sleep and
`fsm_interrupted` is `False`.

## Testing interruptions

Start the long command as a task, act while it runs, then check both sides:

```python
--8<-- "examples/ramp/test_hv_ramp.py:ramp_down"
```

Trigger faults through the simulated hardware, as the
[example's tests](https://github.com/dnicotra/labfsm/blob/main/examples/ramp/test_hv_ramp.py)
do. A `Setting` write is a command: it waits in line behind the command you are testing.

## Upgrading from earlier versions

Machines written before interruptible commands keep working, with these differences:

- **Rules now interrupt commands.** A rule enabled while a command's callback runs no
  longer waits for the callback to finish. If a rule completes the command's work and the
  callback still has something to do after it is enabled, add `interrupt=False` to it.
- **Rules joined with `|` now all fire.** `a.to(x).when(p) | b.to(x).when(q)` used to
  register no rule at all, silently. Check your definitions: rules that never fired before
  will fire now.
- **The published state is current during a command.** Before, a machine was shown in its
  old state until a command's callbacks had all run.
- **Peers running different versions.** An older runtime answers `abort` with "unknown
  control action". Messages are otherwise compatible both ways.

The reasoning behind these choices is in [decision D17](../notes/decisions.md#d17-commands-are-interruptible).
