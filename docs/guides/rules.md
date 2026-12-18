# Rules and interlocks

A **rule** is a transition the machine takes by itself. You declare it with `.when()`:

```python
trip     = on.to(fault).when(current.above(2.0))
to_error = (ready.to(error) | running.to(error)).when(
    psu.is_("fault") | chiller.is_dead() | chans.any("tripped")
)
```

The rule fires whenever its predicate **holds** while the machine is in one of the
transition's source states. The event (`trip`, `to_error`) is still an ordinary event:
you can also send it by hand.

Joining transitions with `|` keeps each part's rule: `ramping.to(fault).when(p) |
on.to(fault).when(q)` gives each source its own predicate, and `a.to(x).when(p) | b.to(x)`
makes only `a → x` automatic (`b → x` stays a manual transition).

## Predicates

Predicates are written in the class body and evaluated on the instance, against the latest
known state of the other machines.

| on | predicate | meaning |
|---|---|---|
| `Child`, `Peer` | `rel.is_("a", "b")` | in state `a` or `b` |
| | `rel.is_dead()` | DEAD |
| | `rel.params.x.above(v)` | parameter `x` of that machine above `v` (also `below`, `between`, `equals`, `outside_limits`) |
| `Children` | `group.any("s")`, `group.all("s")`, `group.none("s")` | over the non-excluded members |
| | `group.count("s") >= n` | also `>`, `<=`, `<`, `==`, `!=` |
| | `group.any_dead()` | at least one member DEAD |
| own parameter | `x.above(v)`, ... | |
| anything | `predicate(fn, "label", uses=["x"])` | your own function of the machine |

Combine them with `|`, `&` and `~`:

```python
vacuum_bad = ~vacuum.is_("good") | vacuum.is_dead()     # a named predicate, reusable

ramp_up = off.to(running, cond=~vacuum_bad)              # as a guard
abort = running.to(error).when((chans.count("tripped") >= 3) & ~vacuum_bad)
```

!!! danger "Use `| & ~`, never `or and not`"

    Python's `or`/`and`/`not` would try to turn the predicate into a single `True`/`False`
    at class-definition time. fsm raises a `TypeError` if you try.

!!! warning "Parenthesise comparisons"

    In Python, `&` and `|` bind more tightly than `>=`: write
    `(chans.count("tripped") >= 3) & ~vacuum_bad`. Without the parentheses Python computes
    `3 & ~vacuum_bad` first and fails with
    `TypeError: unsupported operand type(s) for &: 'int' and '_Not'`.

### Your own predicates

For anything the built-ins don't cover, wrap a function of the machine:

```python
from fsm import predicate

temp_on_target = predicate(
    lambda m: abs(m.temp - m.setpoint) <= 0.3, "temp on target", uses=["temp"]
)
settle = cooling.to(stable).when(temp_on_target)
drift = stable.to(cooling).when(~temp_on_target)
```

`uses=["temp"]` names the parameters the function reads: while `temp` is not readable
(quality not `ok`), the predicate is *unknown* instead of being computed from a stale value.

## Guards and rules

The same predicate can be a guard or a rule:

| | written as | means |
|---|---|---|
| guard | `ramp_up = off.to(ramping, cond=vacuum.is_("good"))` | when someone sends `ramp_up`, refuse it unless the vacuum is good |
| rule | `trip = on.to(tripped).when(~vacuum.is_("good"))` | whenever the vacuum is not good, trip |

A refused guard raises python-statemachine's `TransitionNotAllowed` at the sender, wherever
it is. A rule whose transition is refused by a guard is skipped for that round.

## When rules are evaluated

After any change of:

- the state or a parameter of a related machine (child, children, peer),
- one of the machine's own parameters,
- the machine's own state (after every transition),

the machine looks at its rules **in declaration order** and takes the first one whose
source state is active and whose predicate is true. Then it looks again from the top, until
no rule applies.

## Rules interrupt commands

Rules keep being evaluated while a command's callbacks run. If a rule becomes enabled in
the machine's current state meanwhile, it **interrupts** the command and fires:

```python
start = off.to(ramping)
trip  = ramping.to(fault).when(current.above(2.0))

async def after_start(self) -> None:      # runs in `ramping`
    for v in range(0, 1000, 10):
        await self.run_blocking(self.dev.write, f"VOLT {v}")
        await asyncio.sleep(0.5)          # cancelled here when `trip` fires
```

If the commanded transition already reached its target (`ramping` here), the command still
succeeds — the rule just took over sooner. If it was cut before (in `before_`/`on_`
callbacks, while still in the source state), the sender gets `CommandInterrupted`.

A rule that should let commands finish — typically one that *completes* the command's
work — opts out:

```python
all_on = ramping.to(on).when(chans.all("on"), interrupt=False)
```

Rule-fired transitions themselves are never interrupted, by anything: the protective action
of a `trip` always completes. See [interrupting a command](#interrupting-a-command) for
`stop` and `abort`.

## Interrupting a command

Commands normally run one after the other. Mark the events that must not wait in line:

```python
stop = (ramping.to(off) | on.to(off)).interrupts()     # or: interrupts(ramping.to(off))
```

Sent while another command runs, `stop` interrupts it (if `stop` is allowed in the current
state; otherwise it waits and runs first). The interrupted sender gets `CommandInterrupted`.
`await handle.abort()` (CLI `fsm abort`, the **abort** button of the UI) interrupts the
running command without a transition and drops the commands waiting behind it. Both obey
ownership like any command.

`async` callbacks are cancelled at their next `await`. Blocking callbacks in the worker
thread cannot be cut from outside: wait with `self.fsm_sleep(seconds)` instead of
`time.sleep()` (it returns early by raising `CommandInterrupted`, and lets the machine's
own readings through meanwhile), or check `self.fsm_interrupted` between steps.

## Stale information

Distributed systems have moments when a machine's state is not known: right after start-up,
after a reconnection, while a restarted process is being resynchronised. fsm makes this
explicit:

- a machine is `DEAD` when its process stopped answering (that's a fact, not a guess);
- it is `UNKNOWN` while its current state is being fetched;
- a parameter has quality `stale` (its machine is DEAD or UNKNOWN) or `error` (its reader
  failed).

Predicates use **three-valued logic**: on stale information an atom is neither true nor
false but *unknown*, and

| | `p` true | `p` unknown | `p` false |
|---|---|---|---|
| `~p` | false | **unknown** | true |
| <code>p &#124; q</code> (q false) | true | unknown | false |
| `p & q` (q true) | true | unknown | false |
| <code>p &#124; q</code> (q true) | true | **true** | true |
| `p & q` (q false) | false | **false** | false |

A rule fires, and a guard passes, **only on a definite true**. So `~vacuum.is_("good")`
does not trip the HV during the few milliseconds the gauge is `UNKNOWN` — but it does when
the gauge is `DEAD`, because a dead gauge is definitely not good.

## Hysteresis

Two thresholds keep a state from chattering when a value hovers around one:

```python
reached = pumping.to(good).when(pressure.below(1e-5))
lost    = good.to(pumping).when(pressure.above(1e-4))
```

## Transitional states

A command should not wait for a 30-second operation. Instead, let the command start it and
move to a transitional state, and let a rule end it:

```python
configure  = idle.to(configuring)
configured = configuring.to(ready).when(daq_state.equals("READY"))
failed     = configuring.to(error).when(daq_state.equals("ERROR"))

def on_configure(self) -> None:
    self.daq.call("configure")          # returns at once
```

This is the SMI++ habit: everything that takes time is a state, everything that ends it is
observed. It also covers things the device does on its own, like a run ending at a preset
count. The [DAQ example](../examples/daq.md) is built this way.

## Rule loops

Two rules can fight: `a.to(b).when(p)` and `b.to(a).when(p)` flip forever. After **32
automatic transitions for one trigger**, fsm stops, logs a `RuleLoopError` (also shown in
the local expert view), leaves the machine in its last state, and **pauses its automatic
transitions until the next command**. Fix the rules — usually with hysteresis or a missing
`~`.

## Interlocks and safety

Rules react within a few milliseconds of the information reaching the machine, and a dead
process is noticed within three heartbeats. That is good for *operational* interlocks —
don't start the run without vacuum, ramp down when the chiller stops. It is **not** a
safety system: anything that protects people or valuable equipment must also be enforced in
hardware (an interlock loop, a PLC).

## Without `.when()` as a method

Inside nested `State.Compound` bodies, transitions do not get the `.when()` method; use the
function form, which works everywhere:

```python
from fsm import when

overheat = when(heating.to(overheated), temperature.above(75))
```
