# Concepts

The vocabulary used throughout the server and these documents.

- [The one idea](#the-one-idea)
- [Machines and modules](#machines-and-modules)
- [States and configurations](#states-and-configurations)
- [Instances, context and revisions](#instances-context-and-revisions)
- [Events](#events)
- [Transitions, guards and actions](#transitions-guards-and-actions)
- [Effects](#effects)
- [Timers](#timers)
- [The log, snapshots and replay](#the-log-snapshots-and-replay)
- [What happens to one event](#what-happens-to-one-event)
- [Glossary](#glossary)

## The one idea

The engine is a single pure function:

```text
step(configuration, context, event)  →  (configuration', context', [effects])
```

Given which states are active, the data the instance carries and one event, it
returns the next active states, the next data, and a list of things that
should happen in the outside world. It does nothing else: no I/O, no clock,
no randomness. Everything else in the server exists to feed this function
events and to carry out its effects safely:

```mermaid
flowchart LR
  E[event] --> S["step (pure)"]
  C[configuration + context] --> S
  S --> C2[new configuration + context]
  S --> FX[effects]
  C2 --> LOG[(log)]
  FX --> OUT[(outbox)]
  OUT -->|after commit| W[outside world]
```

Because the step is pure, the same inputs always give the same outputs. That
is why a machine can be unit-tested without a server, why an instance can be
rebuilt by replaying its events, and why a step can be retried safely.

## Machines and modules

A **machine** is a type of state machine: a traffic light, an order, a
thermostat. It is defined by a **module**, a folder holding:

| File | Required | Holds |
| --- | --- | --- |
| `<name>.yaml` | yes | the **spec**: states, transitions, timers ([reference](spec-reference.md)) |
| `hooks.py` | if the spec names hooks | guards, actions and migrations in Python ([hooks](hooks.md)) |
| `<name>.schema.json` | no | a JSON Schema for the context |

The server compiles each spec and its hooks into an immutable **machine
definition**, keyed by `(machine, version)`. Several versions of one machine
can be loaded at once: an instance stays on the version it was created with,
and new instances use the latest. A spec file changes only with a new version
number; see [versioning](runtime.md#versions-and-migrations).

## States and configurations

States form a tree. There are four kinds:

| Kind | In YAML | Meaning |
| --- | --- | --- |
| **atomic** | no `states` | a leaf |
| **compound** | `states` and `initial` | exactly one child is active at a time |
| **parallel** | `type: parallel` | every child (a **region**) is active at once |
| **final** | `final: true` | a leaf that marks its parent as done |

The **configuration** is the set of active states: each active leaf plus all
its ancestors. In the order machine from the design,

```text
open                       fulfilment (parallel)
 ├─ draft                   ├─ payment
 └─ submitted               │   ├─ pending
                            │   └─ settled (final)
completed (final) …         └─ shipping
                                ├─ packing
                                ├─ in_transit
                                └─ delivered (final)
```

a new order's configuration is `{open, draft}`; an approved, paid order on its
way is `{fulfilment, payment, settled, shipping, in_transit}`. A configuration
always obeys three rules, which the property tests check after every step:
every active state's parent is active, an active compound state has exactly
one active child, and an active parallel state has all its regions active.

When a top-level final state becomes active the instance is **final**
(`"final": true` in the API). It is never deleted, but no further event can
change it unless a transition explicitly leads out of it, which validation
forbids.

## Instances, context and revisions

An **instance** is one running machine: one particular traffic light, one
order. It has:

| Field | Meaning |
| --- | --- |
| `id` | chosen by you or generated; instances are only ever reached by id |
| `machine`, `version` | its definition, pinned at creation |
| `configuration` | its active states |
| `context` | a JSON object of data the instance carries: counters, settings, readings |
| `revision` | how many changes it has had: 1 after creation, +1 for every accepted event |
| `timers` | its running timers |

The **context** is plain JSON. Actions return a new one; it is validated
against the machine's JSON Schema, if it has one, after every step. When you
create an instance, the context you pass is merged over the spec's
`initial_context`.

## Events

An **event** is a named input for one instance: `submit`, `reading`,
`door_opened`. It has a `name`, a JSON `payload`, a timestamp `ts`, and
optionally an **idempotency key**. Sending the same key twice returns the
first result and changes nothing, so a sender can retry safely.

Events come from:

- clients, over HTTP (`POST /instances/{id}/events`);
- timers, when they fire;
- other instances, through `Effect.send`;
- hardware, through adapters that call `runtime.send`;
- the engine itself: `done.state.<name>` is raised internally when a compound
  or parallel state completes ([semantics](statecharts.md#final-states-and-done-events)).

An instance processes **one event at a time, to completion**: an event and all
the internal events it causes finish before the next event starts. Different
instances run concurrently.

Each event ends in one of these statuses:

| Status | Meaning |
| --- | --- |
| `queued` | accepted, waiting in the instance's mailbox |
| `committed` | processed and stored; `revision` says which revision it produced |
| `rejected` | refused; `reason` says why (`no_transition`, `guards_failed`, `context_invalid`, `hook_error`, …) |
| `ignored` | refused quietly: the machine has `on_unhandled: ignore`, or a timer fired after its state was left |
| `failed` | the server itself failed (for example the database was unavailable); retry it |

Rejected and ignored events are not stored in the log.

## Transitions, guards and actions

A **transition** says: in this state, on this event, if this guard passes, run
these actions and go to that state.

```yaml
submit: { to: submitted, guard: has_items, actions: [stamp_submitted] }
```

- It can sit on any state, and applies to all its descendants: `cancel` on
  `open` works from both `draft` and `submitted`. A transition on a deeper
  state wins.
- Several transitions can share an event; the first whose guard passes is
  taken.
- Without `to` it is **targetless**: it runs its actions and changes no state.

A **guard** is a Python function `(ctx, event) -> bool`. An **action** is a
Python function `(ctx, event) -> (new_ctx, effects)`. Actions run on
transitions and also on entering (`entry`) and leaving (`exit`) states. The
exact order is in [statechart semantics](statecharts.md#the-order-of-actions).

## Effects

An **effect** is a request for something to happen outside the instance.
Actions return them; the engine adds timer effects. There are five kinds:

| Effect | Built with | Carried out by |
| --- | --- | --- |
| send an event to an instance | `Effect.send(id, name, payload)` | the router |
| notify subscribers | `Effect.notify(topic, payload)` | the event bus, and WebSocket subscribers |
| call an outside system | `Effect.call(adapter, payload)` | the named effect adapter: hardware, email, HTTP… |
| start a timer | (engine, from `after`) | the timer service |
| cancel a timer | (engine, on exit) | the timer service |

Effects are written to an **outbox** in the same database transaction as the
state change, and carried out only after it commits, **at least once**: a
failure is retried with backoff, and after a crash the outbox is still there.
Each delivery carries a stable idempotency key so the receiver can drop
repeats. See [effects and adapters](effects-and-adapters.md).

## Timers

`after: { 48h: expire }` on a state starts a durable timer when the state is
entered and cancels it when the state, or any ancestor, is exited. When it
fires, the instance receives the event `expire`. Timers are stored, so they
survive restarts; a timer whose state has already been left when it fires is
ignored; and a timer that fires twice after a crash is dropped by its
idempotency key.

## The log, snapshots and replay

The **log** is the source of truth. Every accepted event appends one record:
the revision, the event, the machine version and the transitions it caused.
A **snapshot** (configuration, context and timers at some revision) is written
every N records and when an idle instance is unloaded; it only saves replay
time. Loading an instance reads the latest snapshot and replays the records
after it.

So any instance can be rebuilt as it was at any revision
(`GET /instances/{id}/at/{revision}`), its history is an audit trail, and all
snapshots can be deleted without losing anything. `fsm-check` replays every
instance and compares it with its snapshot, which catches hooks that are not
deterministic.

## What happens to one event

```mermaid
sequenceDiagram
  participant C as Client
  participant R as Router
  participant A as Instance actor
  participant S as Store
  participant D as Dispatcher
  participant X as Adapter / bus / timers
  C->>R: POST /instances/o-1/events
  R->>A: queue in o-1's mailbox
  R-->>C: 202 Accepted (or wait for the commit)
  A->>A: check idempotency key, run step()
  A->>S: append log record + outbox + key (one transaction)
  S-->>A: committed
  A->>D: wake up
  D->>S: read outbox
  D->>X: carry out each effect
  D->>S: acknowledge
```

The details, including what happens when any of these steps fails, are in
[Runtime](runtime.md).

## Glossary

| Term | Meaning |
| --- | --- |
| actor | the asyncio task that owns one live instance and processes its mailbox |
| adapter | code that fills a port: a store, a bus, a clock; *effect adapter*: code that carries out `Effect.call` |
| configuration | the set of active states |
| context | the JSON data an instance carries |
| definition | a compiled, immutable machine version |
| effect | a request for I/O returned by a step, carried out after commit |
| hook | a guard, action or migration function in `hooks.py` |
| idempotency key | a key that makes repeating an event harmless |
| instance | one running machine, reached by id |
| microstep | one set of transitions taken together; an event can cause several through internal events |
| module | a folder with a spec, hooks and schema |
| outbox | effects waiting to be carried out, stored with the commit that produced them |
| region | a child of a parallel state |
| revision | the number of committed changes to an instance |
| run to completion | an event and its internal events finish before the next event starts |
| snapshot | a cached copy of an instance's state at a revision |
| spec | the YAML description of a machine |
