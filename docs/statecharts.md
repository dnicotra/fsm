# Statechart semantics

Exactly what happens when an event reaches an instance. The rules follow
[SCXML](https://www.w3.org/TR/scxml/) without history states; the differences
are listed [at the end](#differences-from-scxml). Every trace below was
produced by the engine (`fsm.core.step`): `exited` and `entered` list states in
the order their actions ran.

- [The algorithm in brief](#the-algorithm-in-brief)
- [How a transition is chosen](#how-a-transition-is-chosen)
- [What is exited and entered](#what-is-exited-and-entered)
- [The order of actions](#the-order-of-actions)
- [Self-transitions, children and targetless transitions](#self-transitions-children-and-targetless-transitions)
- [Parallel states](#parallel-states)
- [Final states and done events](#final-states-and-done-events)
- [Timers](#timers)
- [Run to completion and microsteps](#run-to-completion-and-microsteps)
- [When an event is refused](#when-an-event-is-refused)
- [Differences from SCXML](#differences-from-scxml)

## The algorithm in brief

For one external event:

1. **Select.** For each active leaf, in document order, look at the leaf and
   then its ancestors for the first transition on this event whose guard
   passes. Inner states win over outer ones.
2. **Refuse** the event if nothing was selected anywhere.
3. **Resolve conflicts.** Drop a selected transition that would exit a state an
   earlier one already exits. At most one transition runs per parallel region.
4. **Exit** the active states below each transition's *domain* (the least
   common compound ancestor of source and target), innermost first, running
   their `exit` actions and cancelling their timers.
5. **Act.** Run the transitions' actions, in document order.
6. **Enter** the targets, their ancestors below the domain, and the default
   children down to the leaves, outermost first, running `entry` actions and
   starting timers. Entering a final state raises `done.state.<parent>`.
7. **Repeat** steps 1 to 6 for each internal event raised, until none is left.
8. **Validate** the context against the schema, then commit everything as one
   new revision.

Each action sees the context left by the one before. If any guard or action
raises, or the final context is invalid, the whole event is refused and
nothing changes.

## How a transition is chosen

**Inner beats outer.** In

```yaml
outer:
  initial: inner
  on: { go: a }
  states:
    inner:
      on: { go: b }
```

`go` from `inner` goes to `b`: the search starts at the leaf. `outer`'s
transition is a fallback for any of its children that do not handle `go`.

**A failing guard falls through.** If `inner`'s transition had a guard that
returned false, the search would continue to `outer`, and `go` would go to
`a`. Only when every candidate on the leaf and all its ancestors fails is the
event refused, with reason `guards_failed`.

**Several transitions for one event** are tried in order on each state:

```yaml
code_entered:
  - { to: unlocked, guard: code_matches }
  - { to: lockout, guard: last_attempt }
  - { actions: [count_failure] }      # no guard: always taken if reached
```

Guards are evaluated at most once per event and transition, even when several
regions share an ancestor.

## What is exited and entered

A transition's **domain** is the least compound state that is a proper
ancestor of both its source and its target (the machine's root at the top).
Every active state below the domain is exited; the target, its ancestors below
the domain, and their default children are entered.

Two compound states side by side, with entry and exit actions that log their
names:

```yaml
states:
  a:
    initial: a1
    states:
      a1:
        on: { go: { to: b2, actions: [t1, t2] } }
  b:
    initial: b1
    states:
      b1: {}
      b2: {}
```

```text
go: transitions [(a1, b2)]   exited [a1, a]   entered [b, b2]
log: exit a1, exit a, t1, t2, enter b, enter b2
```

The domain of `a1 → b2` is the root, so `a` and `a1` are exited, and `b` is
entered on the way to `b2`. `b1`, the initial child of `b`, is not entered,
because the target names `b2` explicitly.

## The order of actions

1. exit actions, innermost first (`exit a1`, then `exit a`);
2. transition actions, in the order written (`t1`, then `t2`);
3. entry actions, outermost first (`enter b`, then `enter b2`).

With several transitions in one step (in parallel regions), all exits happen
first, then all transition actions in document order, then all entries.

## Self-transitions, children and targetless transitions

All transitions with a target are *external*: they leave the source.

```yaml
p:
  initial: c1
  on:
    to_child: c2            # from p to its own child
    again: p                # from p to itself
    note: { actions: [note] }   # targetless
  states:
    c1: {}
    c2: {}
```

```text
to_child: transitions [(p, c2)]    exited [c1, p]   entered [p, c2]
again:    transitions [(p, p)]     exited [c2, p]   entered [p, c1]
note:     transitions [(p, None)]  exited []        entered []
```

- A transition from a state to its own child exits and re-enters the state.
- A self-transition exits and re-enters the state and resets it to its initial
  child. Its timers restart: this is how the thermostat's watchdog restarts its
  five minutes on every reading (`reading: fresh`).
- A **targetless** transition exits and enters nothing, so timers keep running
  and entry and exit actions do not run. Use it to update the context or emit
  effects in place.

## Parallel states

All regions of an active parallel state are active together, and one event
can move several of them at once:

```yaml
p:
  type: parallel
  states:
    r1:
      initial: x1
      states:
        x1: { on: { tick: y1, jump: y2 } }
        y1: {}
    r2:
      initial: x2
      states:
        x2: { on: { tick: y2 } }
        y2: {}
```

```text
tick: transitions [(x1, y1), (x2, y2)]   exited [x2, x1]   entered [y1, y2]
```

Each region's transition has the region as its domain, so neither disturbs the
other.

**A transition across regions** has a domain above the parallel state (a
parallel state is never a domain), so the whole parallel state is exited and
re-entered, and the other regions restart in their initial states:

```text
jump: transitions [(x1, y2)]
      exited  [x2, r2, x1, r1, p]
      entered [p, r1, x1, r2, y2]
```

**Targeting a state inside a parallel state** from outside enters that state
and the default state of every other region.

**Conflicts.** When two regions select transitions that would exit the same
state, the one found first in document order is kept, and the other dropped:

```yaml
p:
  type: parallel
  states:
    r1: { initial: x1, states: { x1: { on: { go: out } }, y1: {} } }
    r2: { initial: x2, states: { x2: { on: { go: y2 } }, y2: {} } }
out: {}
```

```text
go: transitions [(x1, out)]   exited [x2, r2, x1, r1, p]   entered [out]
```

`x1 → out` exits all of `p`, including `x2`, so `x2 → y2` is dropped. Had `r2`
been written first, `x2 → y2` would have been kept and `x1 → out` dropped.

A transition on the parallel state itself (`on:` of `p`) is found from every
region's leaf but taken once.

## Final states and done events

When a **final** child of a compound state is entered, the engine raises the
internal event `done.state.<compound>`. When every region of a parallel state
is in a final state, it also raises `done.state.<parallel>`. Handle these like
any event, usually on the completed state itself:

```yaml
job:
  type: parallel
  on:
    done.state.job: finished
  states:
    fetch:
      initial: fetching
      states:
        fetching: { on: { fetched: fetched_ok } }
        fetched_ok: { final: true }
    check:
      initial: checking
      states:
        checking: { on: { checked: checked_ok } }
        checked_ok: { final: true }
finished: { final: true }
```

```text
fetched: transitions [(fetching, fetched_ok)]   exited [fetching]   entered [fetched_ok]
         → raises done.state.fetch (nobody handles it: dropped)

checked: transitions [(checking, checked_ok)]   exited [checking]   entered [checked_ok]
         → raises done.state.check (dropped) and done.state.job
         done.state.job: transitions [(job, finished)]
                         exited [checked_ok, check, fetched_ok, fetch, job]   entered [finished]
```

Both microsteps belong to the one event `checked`: one revision, one log
record. An internal event no state handles is simply dropped; it never makes
the external event fail.

When a **top-level** final state is entered, the instance is finished
(`final: true` in the API). Final states have no outgoing transitions, so a
finished instance refuses every event.

## Timers

```yaml
unlocked:
  after: { 30s: auto_lock }
  on:
    auto_lock: locked
    door_opened: open
```

- **Start.** Entering `unlocked` starts a timer due 30 s after the entering
  event's timestamp. The engine emits a `StartTimer` effect and records the
  timer in the instance's state.
- **Cancel.** Exiting `unlocked`, or any ancestor of it, cancels the timer
  (`CancelTimer`). A timer started and cancelled within the same event never
  reaches the outside world at all.
- **Restart.** Re-entering the state starts a new timer with a new id.
- **Fire.** When due, the timer service sends `auto_lock` with the timer's id.
  If the timer is no longer active (its state was left, perhaps while the
  event waited in the mailbox), the event is `ignored` with reason
  `stale_timer`. So a late timer can never cut a fresh visit short.
- **Twice.** A fired timer uses its id as the idempotency key: firing again
  after a crash is a duplicate and changes nothing.
- A state can have several timers (`after: { 7s: min_green, 30s: next }`),
  each independent.

## Run to completion and microsteps

An instance processes one external event at a time. Each set of transitions
taken together is a **microstep**; internal events (`done.state.*`) cause more
microsteps; all of them finish before the next external event starts, and they
commit as one revision. The API's history shows every microstep.

A machine whose done events keep causing each other would never settle. After
100 microsteps (`max_microsteps` in the [runtime settings](configuration.md#runtime))
the event is refused with reason `too_many_microsteps`.

## When an event is refused

| Reason | When | HTTP |
| --- | --- | --- |
| `no_transition` | no active state or ancestor has a transition on this event | 409 |
| `guards_failed` | transitions exist, but every guard returned false | 422 |
| `hook_error` | a guard or action raised, or returned something other than `(context, [effects])` | 422 |
| `context_invalid` | the context after the step fails the JSON Schema | 422 |
| `too_many_microsteps` | internal events did not settle | 422 |
| `stale_timer` | a timer fired after its state was left (status `ignored`) | — (timers do not use HTTP) |

The first two become `ignored` instead of `rejected` when the machine has
`on_unhandled: ignore`. A refused event changes nothing and is not stored.

## Differences from SCXML

| SCXML | Here |
| --- | --- |
| history states | not supported (yet) |
| eventless transitions (`<transition cond=...>` without `event`) | not supported: transitions need an event; use `done.state.*` or a short timer |
| event descriptors match prefixes (`error` matches `error.send`) | event names match exactly |
| `type="internal"` transitions | not supported; a targetless transition covers most uses |
| a later transition whose source is a descendant of an earlier one's source replaces it | the transition found first in document order wins |
| datamodel and `<script>` | the context plus Python guards and actions |
| `<send>`, `<invoke>`, `<raise>` | effects: `Effect.send` to other instances; no raising of custom internal events |
| `done.state.id` carries `<donedata>` | done events have an empty payload |
