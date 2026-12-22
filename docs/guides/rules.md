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
    at class-definition time. labfsm raises a `TypeError` if you try.

!!! warning "Parenthesise comparisons"

    In Python, `&` and `|` bind more tightly than `>=`: write
    `(chans.count("tripped") >= 3) & ~vacuum_bad`. Without the parentheses Python computes
    `3 & ~vacuum_bad` first and fails with
    `TypeError: unsupported operand type(s) for &: 'int' and '_Not'`.

### Your own predicates

For anything the built-ins don't cover, wrap a function of the machine:

```python
from labfsm import predicate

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

Rules keep being evaluated while a command's callbacks run. A rule that becomes enabled
meanwhile **interrupts** the command and fires, so a trip is not held up by a 30-second
ramp:

```python
ramp_up = off.to(ramping)
trip    = ramping.to(tripped).when(current.above(100))        # interrupts the ramp
ramped  = ramping.to(on).when(at_target, interrupt=False)     # lets the ramp finish
```

If the command had already reached its target state, it still succeeds: the rule just took
over sooner. Otherwise its sender gets `CommandInterrupted`. Give `interrupt=False` to
rules that *complete* a command's work rather than protect against something. Rule-fired
transitions themselves are never interrupted: a trip's protective action always runs to the
end.

How this works, which callbacks rules can interrupt, and how to write callbacks that can be
interrupted: [Long commands and interruption](commands.md).

## Stale information

Distributed systems have moments when a machine's state is not known: right after start-up,
after a reconnection, while a restarted process is being resynchronised. labfsm makes this
explicit:

- a machine is `DEAD` when its process stopped answering (that's a fact, not a guess);
- it is `UNKNOWN` while its current state is being fetched;
- a parameter has quality `stale` (its machine is DEAD or UNKNOWN), `error` (its reader
  failed) or `inactive`
  ([not polled in the current state](parameters.md#polling-only-in-some-states)).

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

### Failing safe: `unreliable()`

The flip side: a comparison on a reading that **cannot be read** is unknown, so a trip on
it alone does not fire when its sensor fails. `current.above(2.0)` sees nothing wrong with
a current reader that raises on every poll. Say what a lost reading should do:

```python
trip = on.to(fault).when(current.above(2.0) | current.unreliable())   # too high, or blind
lost = ok.to(alarm).when(chiller.params.temp.unreliable())            # another machine's
```

`x.unreliable()` is true when the reading cannot be trusted:

| the reading | `x.above(2.0)` | `x.unreliable()` |
|---|---|---|
| a good value | true or false | false |
| not read yet (just after start-up) | unknown | false |
| not polled in the machine's state ([`polled_in`](parameters.md#polling-only-in-some-states)) | unknown | false |
| its reader raised (quality `error`) | unknown | **true** |
| its machine is `DEAD` | unknown | **true** |
| its machine is `UNKNOWN` (resynchronising, usually milliseconds) | unknown | unknown |
| a child the parent excluded | unknown | false |
| a parameter the machine does not have (a typo) | unknown | **true** |

When one [`@reads`](parameters.md#reading-several-parameters-at-once) method reads several
parameters and fails, `unreliable()` is true for each of them. If only one of its values is
bad, it is true for that one.

So start-ups and reconnections don't trip, and a dead or blind sensor does. A *frozen*
reading (a driver call that hangs) keeps its last value with quality `ok`, and
`unreliable()` cannot tell it from a stable one. That is one more reason for hardware
protection ([below](#interlocks-and-safety)).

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
failed     = configuring.to(error).when(daq_state.equals("ERROR") | daq_state.unreliable())

def on_configure(self) -> None:
    self.daq.call("configure")          # returns at once
```

This is the SMI++ habit: everything that takes time is a state, everything that ends it is
observed. It also covers things the device does on its own, like a run ending at a preset
count. The [DAQ example](../examples/daq.md) is built this way.

## Rule loops

Two rules can fight: `a.to(b).when(p)` and `b.to(a).when(p)` flip forever. After **32
automatic transitions for one trigger**, labfsm stops, logs a `RuleLoopError` (also shown in
the local expert view), leaves the machine in its last state, and **pauses its automatic
transitions until the next command**. Fix the rules — usually with hysteresis or a missing
`~`.

## Interlocks and safety

labfsm is the **operating layer** of a lab, not its protection. Rules are good for
*operational* interlocks: don't start the run without vacuum, ramp down when the chiller
stops, refuse a setting in the wrong state. They react within a few milliseconds of the
information reaching the machine. But that information comes from software on a PC, and
there are limits nothing in labfsm can remove:

- **a process that dies takes its rules with it**, and cannot act on its hardware. The
  others notice after three missed heartbeats (3 s by default);
- **a reading is only as fresh as its poll**: with `every=1.0` a trip can take a second;
  Python, the OS and the network give no real-time guarantee. Two readings polled by
  separate readers can also be up to a period apart: a rule that compares them needs them
  read by one `@reads` method;
- **a driver call that hangs** freezes that machine's readings and callbacks;
- **a normal stop** runs `fsm_shutdown()`; **a crash** runs nothing.

So anything whose failure could hurt someone or break something expensive needs its own
protection, independent of labfsm: the supply's built-in current and voltage limits, the HV
module's trip, an interlock loop, a PLC, a watchdog relay that drops the output when the
software stops talking to it. labfsm's rules then make the lab convenient and add a second
line of defence. For each hazard, ask: *what happens if labfsm freezes for ten seconds at the
worst moment?* If the answer is not "nothing bad", that hazard needs hardware protection
first.

Within that role, make the rules fail safe: join `unreliable()` to protective rules
([above](#failing-safe-unreliable)), make the initial state the safe one (a restart without
`fsm_resume()` enters it), and switch things off in `fsm_shutdown()` where a stopped
program should leave them off ([restarts and shutdown](instruments.md#restarts-and-shutdown)).

## Without `.when()` as a method

Inside nested `State.Compound` bodies, transitions do not get the `.when()` method; use the
function form, which works everywhere:

```python
from labfsm import when

overheat = when(heating.to(overheated), temperature.above(75))
```
