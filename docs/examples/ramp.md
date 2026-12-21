# HV ramp

A high-voltage supply that ramps in steps, the way most drivers do it: a blocking loop that
sets a voltage, waits, and sets the next. While the ramp runs the machine still publishes its
state, polls its readings and evaluates its rules, so a spark trips it in the middle of the
ramp, `ramp_down` does not wait for the ramp to end, and `abort` stops it where it is.
[`examples/ramp/hv_ramp.py`](https://github.com/dnicotra/labfsm/blob/main/examples/ramp/hv_ramp.py)

**Shows:** [interruptible commands](../guides/commands.md): a long blocking callback in the
transitional state's `after_` callback, `self.fsm_sleep()`, a rule that interrupts the ramp
and one that lets it finish (`interrupt=False`), an interrupting event (`.interrupts()`),
`abort`, a custom `predicate`, and [tests](https://github.com/dnicotra/labfsm/blob/main/examples/ramp/test_hv_ramp.py)
of all of it.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> off
    off --> ramping : ramp_up
    ramping --> on : ramped (when voltage at target, does not interrupt)
    ramping --> tripped : trip (when current > 100 µA or unreadable)
    on --> tripped : trip
    ramping --> off : ramp_down (interrupts)
    on --> off : ramp_down (interrupts)
    tripped --> off : reset
```

## Run it

```console
$ python examples/ramp/hv_ramp.py
ramp_up -> ramping
on at 1000 V
ramp_down during the ramp -> off
ramp_up raised CommandInterrupted
spark -> tripped: the ramp stopped at 600 V, output 0 V
ramp_up -> ramping (the transition happened; the rule took over)
abort -> True
ramp_up raised CommandInterrupted
held in ramping at 300 V
ramp_down -> off
$ labfsm run examples/ramp/hv_ramp.py --ui
$ pytest examples/ramp
```

(The runtime also logs each interruption, for example
`HV::supply: event 'ramp_up' interrupted by rule 'trip' ((current.above(100) | current.unreliable())) in state ramping`.)

In the UI, press **ramp up**, then **ramp down** (in red: it interrupts) or **abort** while
the voltage climbs. Set `sim_spark_at` to 600 first to see the trip.

## The machine

```python
--8<-- "examples/ramp/hv_ramp.py:machine"
```

Things to notice:

- **The ramp is in `after_ramp_up()`**, which runs once the machine is in `ramping`. The
  rules of `ramping` (the trip) apply while it runs, and the UI shows `ramping`. In
  `on_ramp_up()` it would run while the machine still said `off`.
- **It waits with `self.fsm_sleep()`**, not `time.sleep()`. When the command is
  interrupted, the sleep raises `CommandInterrupted` and the loop ends. While it sleeps, the
  machine's `read_voltage()` and `read_current()` run in the same worker thread, so the
  readings stay fresh and driver calls never overlap.
- **`trip` interrupts the ramp**, as rules do by default, and **fails safe**: with
  `| current.unreliable()` it also trips when the current cannot be read. `ramped` ends the
  ramp with `interrupt=False`: it completes the command's work, so the last step is let to
  finish.
- **`ramp_down` is marked `.interrupts()`.** An operator pressing it during a ramp does not
  wait two seconds in line.
- **The safe state is set where it is entered:** `on_enter_off()` and `on_enter_tripped()`
  zero the output, whatever interrupted what.
- **`abort` leaves the machine in `ramping`**, with nothing ramping. `ramp_down` from
  `ramping` is the way out.

## The session

```python
--8<-- "examples/ramp/hv_ramp.py:session"
```

## The tests

```python
--8<-- "examples/ramp/test_hv_ramp.py"
```

## Things to try

- Replace `self.fsm_sleep(self.dwell)` with `time.sleep(self.dwell)` and run the example,
  to see why it matters. `ramp_down` still interrupts the ramp and the state turns `off` at
  once, but `on_enter_off()` (which zeroes the output) waits for the worker thread, which
  the ramp holds until its last step: the supply keeps climbing for a second and a half
  while it says `off` (labfsm logs a warning). The trip fires only once the ramp is over, at
  1000 V, because the readings are stuck behind it too.
- `labfsm run examples/ramp/hv_ramp.py --ui`, then `labfsm abort HV::supply` from another terminal
  during a ramp.
