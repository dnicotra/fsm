# Modular FSM architecture: nodes of state machines

Dec 12, 2026. Revised after building the first version; [what changed](#what-changed-from-the-first-design) is listed at the end.

## Goals and non-goals

The system is built from **nodes**. A node is a logical unit, run as one
Python asyncio process, that contains **sub-machines** (statechart instances)
and talks to other nodes only through **events**. Nodes share nothing: each
has its own store, its own timers and its own outbox. A system scales by
adding nodes, and is made modular by giving each node a declared interface.

**Goals**

- Define machines and nodes in plain Python: a machine is a statechart with
  Python guards and actions; a node type declares its sub-machines and its
  public interface (the events it accepts).
- Process each node's events one at a time, to completion, across all its
  sub-machines, and commit all their changes in one transaction.
- Let nodes exchange events through a pluggable transport (HTTP first), with
  at-least-once delivery and idempotent receipt, so each event takes effect
  once even across crashes and retries.
- Keep durable state per node: the current state of every sub-machine, an
  append-only history, durable timers, and side effects delivered at least
  once after commit.
- Keep the transition logic pure, so a machine or a whole node can be tested
  without a server, and several nodes can be tested together in one process.
- Support hierarchical and parallel states with statechart semantics.
- Connect to hardware: effect adapters drive devices, and adapters that listen
  to devices feed events into their node.

**Non-goals for v1**

- Several processes sharing one store, or one node spread over several
  processes. A node is one process with one store.
- Transparent location: a machine addresses another node by its node id, not
  just by a sub-machine id.
- High availability of a single node (replication, failover). A node recovers
  by restarting from its store.
- Authentication between nodes; v1 assumes a private network.
- YAML or any other spec format; a visual editor.

## Core concepts

```text
system ──── node "hub" ─────────── node "garage-7" ──────── node "garage-8" ...
            ├─ campaign "rollout"   ├─ door                  ├─ door
            └─ campaign "beta"      └─ light                 └─ light
                    │                      ▲
                    └──── event "update" ──┘   (transport, at least once, idempotent)
```

| Concept | What it is | Key fields |
| --- | --- | --- |
| Machine | an immutable statechart definition with its hooks | name, version, state tree, transitions, initial context |
| Sub-machine | one instance of a machine inside a node | id, machine, configuration, context, timers, revision |
| Node type | Python definition of a logical unit | name, machines, static sub-machines, interface (accepted events and their routes), emitted events |
| Node | a running node type: one process, one store | node id, node type, peers |
| Interface | the events a node accepts from outside, and where each is routed | event name → sub-machine(s), or a key in the payload |
| Event | a named input | name, payload, source node, idempotency key, correlation id, timestamp |
| Local event | an event one sub-machine sends to another in the same node | processed in the same node step |
| Node event | an event sent to another node's interface | delivered through the outbox and the transport |
| Effect | a request for I/O, carried out after commit | send to a node, call an adapter, notify |
| Node step | processing one event to completion across a node's sub-machines | pure: node state + event → node state' + effects |

## Machines

A machine is a statechart built in Python. Guards and actions are plain
functions; targets are state names, checked when the machine is built.

```python
# garage/machines.py
from fsm import Effect, Machine, On, State


def motor(command):
    return Effect.call("garage", {"motor": command})


def motor_up(ctx, event):
    return ctx, [motor("up")]


def motor_down(ctx, event):
    return ctx, [motor("down")]


def motor_stop(ctx, event):
    return ctx, [motor("stop")]


def count_reversal(ctx, event):
    return ctx | {"reversals": ctx["reversals"] + 1}, [Effect.send("light", "flash")]


door = Machine(
    "door",
    version=2,
    initial="closed",
    context={"reversals": 0},
    states=[
        State("closed", on={"button": "opening"}),
        State("opening", entry=[motor_up], exit=[motor_stop], after={"20s": "travel_timeout"},
              on={"open_limit": "open", "button": "stopped", "travel_timeout": "fault"}),
        State("open", after={"5m": "auto_close"}, on={"button": "closing", "auto_close": "closing"}),
        State("closing", entry=[motor_down], exit=[motor_stop], after={"20s": "travel_timeout"},
              on={"closed_limit": "closed",
                  "obstruction": On("opening", actions=[count_reversal]),
                  "button": "opening",
                  "travel_timeout": "fault"}),
        State("stopped", on={"button": "closing"}),
        State("fault", on={"reset": "stopped"}),
    ],
)
```

- `State(name, states=[...], initial=..., parallel=False, final=False, on={...}, after={...}, entry=[...], exit=[...])`.
- `on` maps an event to a target, an `On(target, guard=..., actions=[...])`, or a
  list of them tried in order; `On(actions=[...])` without a target is
  targetless.
- `after` maps a delay (`"20s"`, `"5m"`, `"1h30m"`) to the event the timer
  sends.
- A guard is `guard(ctx, event) -> bool`. An action is
  `action(ctx, event) -> (ctx, [effects])`.
- `validate` (optional) is a callable that raises if a context is invalid; it
  runs after every step.

Building a machine checks it: unknown targets, compound states without an
initial child, parallel regions that are not compound, final states with
transitions, unreachable states, dead ends (non-final leaves with no way out),
timers whose event no state handles, and `done.state.<name>` handlers naming
no compound state. A machine that fails these checks cannot be built, so a
node that uses it cannot start.

**Hooks must be pure**: no I/O, no clock (use `event.ts`), no randomness, no
global state. They return effects instead of acting, which keeps steps
deterministic and safe to retry, and keeps machines testable without a server.

### Step semantics

The engine's machine step is unchanged from the first version and follows
SCXML without history states:

1. For each active leaf, search the leaf and then its ancestors for the first
   transition that matches the event and whose guard returns true. Inner states
   win over outer ones.
2. If nothing matches, the event is not handled by this sub-machine.
3. Keep at most one transition per parallel region: if two selected
   transitions would exit the same state, keep the one found first in document
   order.
4. For each transition, find the least common compound ancestor of source and
   target. Every active state below it is exited; the target, its ancestors
   below it and their initial children down to the leaves are entered,
   including every region of a parallel state.
5. Run exit actions innermost first, then transition actions in document order,
   then entry actions outermost first. Each action sees the context left by
   the one before.
6. Entering a final child of a compound state raises `done.state.<parent>`; a
   parallel state raises `done.state.<name>` once every region is final.
7. Process internal events to completion. Entering a state with `after` starts
   its timers; exiting it cancels them. A fired timer whose state was left in
   the meantime is ignored.

## Nodes

A node type puts machines together and declares what the outside world may
send it.

```python
# garage/node.py
from fsm import Node

from .machines import door, light

garage = Node(
    "garage",
    sub_machines={"door": door, "light": light},   # fixed sub-machines, created when the node first starts
    accepts={                                     # the interface: event -> where it goes
        "button": ["door", "light"],              # to both, in this order, in one step
        "open_limit": "door",
        "closed_limit": "door",
        "obstruction": "door",
        "reset": "door",
    },
    emits={"garage.fault"},                      # node events it may send
)
```

A node that holds many instances of a machine lists the machines it may
instantiate, routes by a key in the payload, and creates sub-machines on
demand:

```python
# orders/node.py
from fsm import Node, by_key, create

order_service = Node(
    "order_service",
    machines=[order],
    accepts={
        "place_order": create("order", key="order_id"),   # new sub-machine with id payload["order_id"]
        "submit": by_key("order_id"),
        "cancel": by_key("order_id"),
    },
)
```

Sub-machines are private: outsiders reach them only through the interface. An
event the interface does not declare is refused (`unknown_event`).

### Node step

One node step processes one event to completion:

1. **Route** the event through the interface (or, for timer events, adapter
   input and local events, straight to the named sub-machine).
2. **Step** each target sub-machine with the machine step.
3. **Local events**: `Effect.send(sub_machine, event, payload)` from any action
   queues an event for another sub-machine of the same node. Local events are
   processed in the same node step, in the order they were sent, until none
   are left (bounded: at most 100 sub-machine steps per node step).
4. **Commit** every changed sub-machine, the history record, the inbound
   event's idempotency key, the outbox entries and the timer rows in **one
   transaction**.
5. **Acknowledge** the sender, then carry out the outbox and publish
   notifications.

Atomicity: if any hook raises or any context fails validation anywhere in the
step, nothing is committed and the event is refused (`hook_error`,
`context_invalid`). A local event that its sub-machine does not handle is
dropped, like an internal event in SCXML. An external event that no target
handles is refused (`no_transition`, `guards_failed`), unless the node's
policy is to ignore unhandled events.

The node step is a pure function of the node's state and the event, so a node
can be unit-tested exactly like a machine:

```python
result = node_step(garage, state, Event("button"))
assert result.state["door"].configuration == {"opening"}
assert CallAdapter("garage", {"motor": "up"}) in result.effects
```

### Effects

| Effect | Goes to | Delivery |
| --- | --- | --- |
| `Effect.send(sub_machine, event, payload)` | a sub-machine of the same node | in the same node step, atomic |
| `Effect.send_to_node(node, event, payload)` | another node's interface | outbox, at least once, idempotent at the receiver |
| `Effect.reply(event, payload)` | the node that sent the current event | same as `send_to_node` |
| `Effect.call(adapter, payload)` | an effect adapter (hardware, email, HTTP...) | outbox, at least once, with an idempotency key |
| `Effect.notify(topic, payload)` | subscribers (WebSocket, in-process) | best effort, after commit |

Timers are not effects: entering and exiting states changes the sub-machine's
timers, which are committed with its state.

## Between nodes

```mermaid
sequenceDiagram
  participant C as campaign (node "hub")
  participant HO as hub outbox
  participant D as node "garage-7"
  C->>HO: send_to_node("garage-7", "update", {...}) committed with the hub's step
  HO->>D: POST /events, Idempotency-Key: hub@1042#35;0
  D->>D: node step, commit (key stored)
  D-->>HO: 200 committed
  HO->>HO: delete the outbox row
  Note over D: ...later...
  D->>C: reply("device_updated") via garage-7's outbox, same way back
```

- **Addresses.** A node has an id (`hub`, `garage-7`). Each node has a
  directory of its peers: node id → transport address. A machine names the
  destination node; usually the id comes from its context or from the event's
  source (`Effect.reply`).
- **At least once, then once.** Node events are written to the sender's outbox
  in the step's transaction and delivered after commit, retried with backoff
  until acknowledged. Each carries a stable idempotency key
  (`<node>@<seq>#<index>`); the receiver stores the keys it has committed and
  answers a repeat with the original result. So a node event takes effect
  exactly once, even when it is delivered twice.
- **Order.** Events from one node to another arrive in the order they were
  committed: the outbox delivers to each destination one at a time. Different
  destinations are served concurrently, so a slow node only delays events
  meant for it.
- **Acknowledged after commit.** A receiver answers only once the event is
  committed (or refused). Nothing is acknowledged that a crash could lose, so
  no durable inbox is needed: the sender's outbox is the queue.
- **Backpressure.** Each node has a bounded queue of events waiting for their
  step; when it is full, it answers `429` and the sender retries later.
- **Refusals.** If the receiver refuses an event (`unknown_event`,
  `no_transition`, ...), retrying will not help: the item moves to the
  sender's dead letters and the sending sub-machine receives the local event
  `fsm.delivery_failed` with the reason, so a machine can react to a partner
  that refused it. The same happens when a destination stays unreachable for
  longer than the delivery deadline (configurable, a day by default).
- **Correlation.** Every event carries a correlation id, inherited by the
  events and effects it causes, across nodes. Logs and history are tagged with
  it, so one workflow can be followed through every node.

**Transport interface.** Delivery and receipt go through a small interface,
so HTTP can later be joined by MQTT (devices behind NAT) or NATS without
changing machines:

```python
class Transport(Protocol):
    async def deliver(self, address: str, event: Event) -> Outcome: ...   # committed | duplicate | refused | retry
    async def serve(self, inbox: Callable[[Event], Awaitable[Outcome]]) -> None: ...
```

v1 ships two: **HTTP** (`POST /events` on each node; the peer directory maps
node ids to URLs) and **local** (nodes in one process, for tests and
single-process deployments).

## Node runtime

```mermaid
flowchart TD
  T["Transport inbox<br/>POST /events"] --> Q
  A["Adapters<br/>hardware input"] --> Q
  TS["Timer service<br/>due timer rows"] --> Q
  Q["Node queue<br/>bounded, one event at a time"] --> S["Node step (pure)<br/>route, sub-machine steps, local events"]
  S --> DB[("SQLite<br/>sub-machine state, history, idempotency key,<br/>outbox, timers: one transaction")]
  DB --> ACK["Acknowledge the sender"]
  DB --> D["Dispatcher<br/>outbox, per destination"]
  DB --> P["Subscribers<br/>best effort"]
  D --> N["Other nodes<br/>via the transport"]
  D --> X["Effect adapters"]
```

- **Queue.** Events from the transport, adapters and timers wait in one
  bounded queue and are processed one at a time. No per-instance actors or
  locks are needed: the node is the unit of concurrency.
- **Timers.** Running timers are part of each sub-machine's state and are
  written to a `timers` table in the same transaction. The timer service sleeps
  until the earliest due row and queues its event; the step that consumes the
  timer removes the row. A timer fired twice after a crash is dropped by its
  idempotency key; a timer whose state was left is ignored.
- **Dispatcher.** Carries out outbox items after commit: node events through
  the transport, adapter calls through the adapter. Items for one destination
  go in order; destinations are served concurrently. Each call has a timeout;
  failures retry with exponential backoff; items past the delivery deadline go
  to dead letters.
- **Adapters.** An effect adapter has `async call(payload, *, idempotency_key)`
  and optionally `start(node)` and `stop()`. An adapter that listens to
  hardware sends events into the node with `await node.send(event, payload)`,
  through the interface, or to a named sub-machine.
- **Startup.** Open the store, build the node type, reconcile versions (below),
  create missing static sub-machines, rebuild the timer heap, start adapters,
  the dispatcher and the transport.
- **Shutdown.** Stop accepting events, let the queue drain, stop the
  dispatcher and adapters, close the store. Undelivered outbox items and
  pending timers stay in the store.

### Versions

Each node runs one version of each machine: the one in its code. On startup,
every stored sub-machine whose version differs is checked against the new
definition:

- if all its active states still exist, it moves to the new version, and its
  timers are reconciled (kept if their state still declares them, cancelled
  otherwise, started for timed states without one);
- otherwise the machine's `migrate(configuration, context)` function, if it
  has one, maps it to the new states (returning leaves is enough);
- otherwise the node refuses to start and lists the sub-machines it cannot
  place, so a deploy never leaves an instance in a state that does not exist.

Moved contexts are validated against the new machine too.

The history keeps the version of every change. Because current state is
stored, not rebuilt, changing a hook never makes old history unreadable.

### Storage

One SQLite file per node, in WAL mode, used with the standard `sqlite3`
module (each transaction is small and local, so it runs on the event loop
without a worker thread).

| Table | Holds |
| --- | --- |
| `sub_machines` | id, machine, version, configuration, context, timers, revision: the current state |
| `history` | seq, time, event (with source and correlation id), and for each changed sub-machine its new revision, configuration, context and the transitions taken |
| `received` | idempotency keys of committed inbound events, with their outcome, kept for a retention period (7 days by default) |
| `outbox` | destination, effect, idempotency key, attempts, next attempt, created at |
| `dead_letters` | outbox items that were refused or expired, with the reason |
| `timers` | timer id, sub-machine, event, due at |

- The history is the audit trail; any sub-machine can be shown as it was after
  any step, by lookup rather than replay.
- `seq` is the node's commit counter. Every commit states the `seq` it expects,
  so a second writer would fail instead of overwriting. v1 never has one; the
  check keeps a shared-store design possible later.
- Values are stored as JSON with key order preserved.

## External API

Each node serves HTTP on its own address:

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/events` | the inbox: `{name, payload}` with `Idempotency-Key`, `X-Source-Node` and `X-Correlation-Id` headers; answers after commit with the outcome |
| `GET` | `/sub-machines` | sub-machines with their configuration and context |
| `GET` | `/sub-machines/{id}` | one sub-machine, its allowed events and timers |
| `GET` | `/sub-machines/{id}/history` | its changes, newest first |
| `GET` | `/interface` | the events the node accepts and emits, and a Mermaid diagram of each machine |
| `WS` | `/subscribe` | notifications and transition notices, best effort |
| `GET` | `/healthz`, `/metrics` | liveness; counters for events, refusals, outbox depth and age per destination, dead letters, timer lag |

Outcomes of `POST /events`: `200` committed (or a repeated key: the original
outcome); `404 unknown_event`; `409 no_transition`; `422 guards_failed`,
`hook_error`, `context_invalid`; `429` queue full; `503` shutting down.

A node is started from Python:

```python
# run_garage.py
from fsm import serve

from garage.node import garage
from garage.hardware import GpioGarage

serve(
    garage,
    node_id="garage-7",
    database="/var/lib/fsm/garage-7.db",
    adapters={"garage": GpioGarage(motor_pins=(17, 27), limit_pins=(22, 23))},
    peers={"hub": "http://hub.local:8000"},
    port=8000,
)
```

## Scaling and modularity

- **Scale out by nodes.** Nodes share nothing, so N nodes give N times the
  throughput, and a node's failure affects only its own sub-machines; events
  for it wait in their senders' outboxes.
- **A node is sequential.** Its throughput is bounded by one step plus one
  SQLite commit at a time: about 1 700 events per second measured on the first
  version, before batching commits. A logical unit that needs more is split
  into several nodes, each owning a share of the keys. v1 addresses such nodes
  explicitly; a directory entry that maps a node group to members by key hash
  is the planned extension.
- **Interfaces are contracts.** A node type's `accepts` and `emits` are its
  public interface. Inside, sub-machines can be added, changed and versioned
  freely; across nodes, adding an accepted event is safe, while removing or
  renaming one needs its senders updated first.
- **Topology for hardware.** Typically one node per site or device (a garage,
  a crossing, a building's heating), close to its hardware, plus coordinator
  nodes (a firmware campaign, a fleet dashboard) that talk to them by events.
  A site keeps working when the network is down; events to and from it wait in
  outboxes.

## Testing and observability

- **Unit:** `step(machine, state, event)` and `node_step(node_type, state, event)`
  are pure; tests need no server, store or event loop.
- **Integration:** `fsm.testing` runs several nodes in one process with the
  local transport, an in-memory SQLite store each, simulated adapters and a
  fake clock, so a fleet of nodes, their timers and their retries can be
  tested in milliseconds.
- **Properties:** Hypothesis drives random event sequences through machines,
  nodes and small clusters, checking that configurations stay valid, contexts
  validate, nothing gets stuck, timers belong to active states, refusals
  change nothing, steps are deterministic, and every node event is applied
  exactly once despite duplicated and reordered delivery attempts.
- **Logs:** structured JSON lines tagged with node, sub-machine, event, seq and
  correlation id. **Metrics:** the counters on `/metrics`. Tracing through the
  correlation id; OpenTelemetry can be added at the transport later.

## Project layout

```text
fsm/
  core/       machine.py (Machine, State, On, validation)  engine.py (machine step)
              node.py (Node, routing, node step)  effects.py  diagram.py
  runtime/    node.py (queue, commit, timers, dispatcher, startup, versions)
              store.py (SQLite)  transport.py (interface, HTTP, local)  api.py
  testing.py  fake clock, local cluster, simulated adapters
  __init__.py  Machine, State, On, Node, by_key, create, Effect, Event, serve
examples/     hardware nodes: garage, crossing, heating, vending, firmware hub and devices
tests/
```

Dependencies: Python 3.12+, Starlette and uvicorn (HTTP API and transport),
httpx (HTTP transport client), Hypothesis for tests.

## What changed from the first design

| First design | Now | Why |
| --- | --- | --- |
| one server hosting all instances, distribution later | nodes: logical units that each run as a process and talk by events | modularity and scale-out without a shared store |
| YAML specs plus hooks referenced by name | Python machines and node types | hooks are Python anyway; names were unchecked strings; two dependencies and a loader removed |
| an actor and mailbox per instance | one queue per node; the node step is atomic across sub-machines | simpler, and sub-machines of a unit change together |
| state rebuilt by replaying the log | current state stored; history kept for audit | a changed hook can no longer make instances unloadable; no snapshots or replay checks |
| instances pinned to their version, several versions loaded, live migration | one version per node; reconciled at startup | long-lived device instances must run new logic after a deploy |
| timers as effects, a separate timer table and an in-memory heap | timers in the sub-machine's state, written in the same commit | one source of truth, no cross-component callbacks |
| `202 Accepted` before commit; an in-memory status table | acknowledge after commit | an acknowledged event is never lost |
| notifications through the at-least-once outbox | best effort after commit | subscribers drop messages anyway; halves outbox writes |
| one sequential dispatcher, no timeouts, retries forever | per destination order, concurrent destinations, timeouts, dead letters, `fsm.delivery_failed` | one bad destination must not stall the rest |
| ports for store, bus, timers, placement, clock, adapters; memory and SQLite stores | concrete SQLite store via `sqlite3`; transport and clock interfaces only | the interfaces that vary are the transport and, for tests, the clock |
| OpenTelemetry, 13 metrics, TOML config, CLIs | correlation ids, JSON logs, a few counters, `serve(...)` in Python | proportionate to v1 |

## Open questions

- How should a node group (one logical unit split by key over several nodes)
  be addressed and rebalanced?
- Which authentication between nodes: a shared token per directory, or mutual
  TLS at the transport?
- Should history be pruned, or archived, after a retention period?

## Next steps

- [ ] Core: Python `Machine`, `State`, `On` with build-time validation; keep the engine; node types, routing and the pure node step with local events; delete the YAML modules
- [ ] Store: SQLite via `sqlite3` with current state, history, received keys, outbox, dead letters and timers; delete the memory store, snapshots and replay
- [ ] Node runtime: queue, commit, timer service, per-destination dispatcher with timeouts and dead letters, startup with version reconciliation; delete actors, router, status tracker, observer and OpenTelemetry
- [ ] Transport: interface, HTTP and local implementations, peer directory, idempotent inbox, `fsm.delivery_failed`
- [ ] API and `serve(...)`; delete the TOML config and CLIs
- [ ] `fsm.testing` cluster harness; port the examples to nodes (garage, crossing, heating, vending, firmware hub with device nodes); property tests across nodes; rewrite the docs
