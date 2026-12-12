# Modular FSM server architecture

Dec 12, 2026

## Goals and non-goals

The server is a single Python asyncio process that hosts many finite-state-machine instances. Every external dependency sits behind an interface, so a distributed version can replace them later without changes to the engine or the machine modules.

**Goals**

- Host many machine types and many instances of each, addressed by instance id.
- Define each machine as a declarative YAML spec plus optional Python hooks for guards and actions.
- Process events with run-to-completion semantics: one event at a time per instance, many instances in parallel.
- Keep each instance as an append-only event log, rebuilt by replay, with durable timers, idempotent event handling and side effects delivered at least once.
- Expose an HTTP and WebSocket API for creating instances, sending events, querying state and subscribing to transitions.
- Keep the transition logic a pure function, so it can be tested without the server and replayed.
- Support hierarchical (nested) and parallel states with statechart semantics.

**Non-goals for v1**

- Running on several nodes. The design keeps this possible but v1 does not ship it.
- A visual editor or admin UI.

## Core concepts

The engine is one pure step function: given the active state configuration, the context and an event, it returns the next configuration, the next context and a list of effects. Everything else in the server exists to feed that function and carry out its effects.

```latex
\mathrm{step}(s, c, e) \rightarrow (s', c', [\mathit{effects}])
```

| Concept | What it is | Key fields |
| --- | --- | --- |
| Machine definition | Compiled, immutable form of a spec plus its hooks | type, version, state tree, transitions |
| State | A node in the state tree: atomic, compound, parallel or final | name, parent, children, initial child, entry and exit actions |
| Configuration | The set of active states: each active leaf plus all its ancestors | one active leaf per region of every active parallel state |
| Instance | One running machine | id, type, version, configuration, context, revision |
| Context | JSON-serialisable data the instance carries | validated against an optional JSON Schema |
| Event | A named input to one instance | name, payload, instance id, idempotency key, timestamp |
| Transition | Source state + event to target state; may sit on any ancestor | guard, actions, declared order |
| Guard | Pure predicate on context and event | returns bool |
| Action | Pure function on context and event | returns new context and effects |
| Effect | A request for I/O, carried out after commit | send event, start or cancel timer, notify, call adapter |

**Step semantics**

1. For each active leaf, search the leaf and then its ancestors for the first transition that matches the event and whose guard returns true. Inner states win over outer ones.
2. If nothing matches anywhere, reject the event, or ignore it, per machine policy.
3. Keep at most one transition per parallel region. If two selected transitions would exit the same state, keep the one found first in document order.
4. For each transition, find the least common compound ancestor of source and target. Every active state below it is exited; the target, its ancestors below it and their initial children down to the leaves are entered, including every region of a parallel state.
5. Run exit actions innermost first, then transition actions in document order, then entry actions outermost first. Each action sees the context left by the one before.
6. When a compound state's final child becomes active, raise the internal event `done.state.<name>`. A parallel state raises it once every region has reached a final state.
7. Process internal events to completion before the next external event. Then return the new configuration, the context and all effects; the revision increases by one.

Guards and actions never do I/O themselves. They return effects, and the runtime executes them only after the new state is committed. This rule makes steps deterministic, replayable and safe to retry.

## Module system

A machine module is a folder with a YAML spec and an optional Python hooks file. The spec holds the structure; the hooks hold the logic that YAML cannot express.

**Spec (`machines/order/order.yaml`)**

```yaml
machine: order
version: 4
initial: open
context_schema: order.schema.json
hooks: hooks            # Python module next to the spec
on_unhandled: reject    # or: ignore

states:
  open:                           # compound state
    initial: draft
    on:
      cancel: { to: cancelled }   # applies to every child of open
    states:
      draft:
        on:
          submit: { to: submitted, guard: has_items, actions: [stamp_submitted] }
      submitted:
        after: { 48h: expire }    # durable timer, fires event 'expire'
        on:
          approve: { to: fulfilment }
          reject:  { to: rejected }
          expire:  { to: expired }

  fulfilment:                     # parallel state: both regions run at once
    type: parallel
    on:
      done.state.fulfilment: { to: completed, actions: [notify_customer] }
    states:
      payment:
        initial: pending
        states:
          pending: { on: { paid: { to: settled } } }
          settled: { final: true }
      shipping:
        initial: packing
        states:
          packing:    { on: { shipped: { to: in_transit } } }
          in_transit: { on: { delivered: { to: delivered } } }
          delivered:  { final: true }

  completed: { final: true }
  rejected:  { final: true }
  cancelled: { final: true }
  expired:   { final: true }
```

A state with `states` is compound and must name its `initial` child. `type: parallel` makes each child a region, and all regions are active at once. A transition on a parent, like `cancel` on `open`, applies to every descendant unless a deeper state handles the event first. State names are unique in a machine, so targets use the bare name. The semantics follow SCXML, without history states for now.

**Hooks (`machines/order/hooks.py`)**

```python
from fsm import guard, action, Effect

@guard
def has_items(ctx, event) -> bool:
    return len(ctx.get("items", [])) > 0

@action
def stamp_submitted(ctx, event):
    return ctx | {"submitted_at": event.ts}, []

@action
def notify_customer(ctx, event):
    return ctx, [Effect.notify("order.completed", {"id": ctx["id"]})]
```

**Loading and the registry**

- The registry discovers modules from a machines directory and from installed packages that declare an `fsm.machines` entry point.
- Each spec is parsed into Pydantic models, its hooks are imported, and the pair is compiled into an immutable `MachineDefinition`.
- Definitions are keyed by (type, version). Several versions of one machine can be loaded at once.

**Validation at load time**

- Every state is reachable from the initial state, and final states have no outgoing transitions or children.
- State names are unique within a machine, and every transition target names an existing state.
- Every compound state names an initial child, and every region of a parallel state is a compound state.
- Every guard and action named in YAML exists in the hooks module with the right signature.
- Every `after` timer fires an event that the state, or one of its ancestors, handles.
- Context schema and initial context agree.
- A module that fails validation is refused; the previously loaded version keeps serving.

**Versioning**

- An instance stays pinned to the version it was created with. New instances use the latest version.
- A hooks module may define `migrate_from_<n>(configuration, ctx)` to move live instances forward explicitly.
- Reloading adds a new version beside the old one, so a reload never changes a running instance mid-flight.

## Runtime architecture

Each live instance is an actor: one asyncio task with its own bounded mailbox. The actor runs the engine step, commits the result, and only then lets the dispatcher carry out effects.

```mermaid
flowchart TD
  API["HTTP / WS API<br/>create, send, query; streams transitions"] -->|events| Router
  Timers["Timer service<br/>fires due timers as events"] --> Router
  Router["Router<br/>finds or starts the actor for the instance id"] -->|route| Actor
  Actor["Instance actor<br/>bounded mailbox, one event at a time"] -->|step| Engine["Engine step<br/>pure: new configuration, context, effects"]
  Engine -->|result| Actor
  Registry["Module registry<br/>YAML specs + hooks, validated"] -->|definitions| Engine
  Actor -->|append| Store["Event store (SQLite)<br/>one transaction: log record, outbox, idempotency key"]
  Store -->|outbox| Dispatcher["Effect dispatcher<br/>drains outbox after commit, at least once"]
  Dispatcher -->|notify| Bus["Event bus<br/>in-process; Kafka or NATS later"]
  Dispatcher -->|call| Adapters["Effect adapters<br/>HTTP, email, outside systems"]
  Dispatcher -->|start or cancel timers| Timers
  Bus -->|to WS subscribers| API
```

Events enter from the API or the timer service, pass through one actor at a time, and leave as effects only after the store commit.

**Event path**

1. The API or the timer service hands an event to the router.
2. The router finds the live actor for the instance id, or starts one and rebuilds the instance from its latest snapshot plus the log after it.
3. The actor takes the event from its `asyncio.Queue`, checks the idempotency key, and runs the engine step.
4. The actor appends the log record, outbox entries and the idempotency key in one transaction. On a revision conflict it reloads and retries once.
5. A caller that asked to wait gets the new configuration once the commit succeeds; every other caller already has its 202 and event id.
6. The dispatcher drains the outbox: notifications to the bus, timers to the timer table, calls to adapters, and events for other instances back through the router. Failed items retry with backoff.

**Concurrency and supervision**

- An instance never runs two steps at once; different instances run concurrently.
- Actors are evicted after a configurable idle time, with an LRU cap on the number of live actors.
- Hooks run on the event loop, so they must be fast. Slow or blocking work belongs in an effect adapter.
- Each subsystem runs under its own `asyncio.TaskGroup`. A crashed actor restarts from stored state.
- A hook that raises rejects the event and leaves the state unchanged.

**Timers**

- Entering a state with an `after` clause writes a timer row with its due time; leaving that state or any of its ancestors cancels it.
- The timer service keeps a heap of the next due timers, rebuilt from the table at startup.
- A fired timer uses its timer id as the idempotency key, so firing twice after a crash does no harm.

**Backpressure**

- A full mailbox returns `429` to the caller instead of queueing without limit.
- Outbox lag and timer lag are exported as metrics, so a slow adapter is visible before it backs up the system.

## Pluggable ports

The engine and runtime depend only on six interfaces, defined as `typing.Protocol` classes. v1 ships single-node adapters; distributed adapters slot in behind the same interfaces.

| Port | Responsibility | v1 adapter | Later adapter |
| --- | --- | --- | --- |
| `EventStore` | Append to each instance's event log; load by snapshot plus replay; outbox and dedup key in the same transaction | SQLite in WAL mode via aiosqlite | PostgreSQL, EventStoreDB, or a log per shard |
| `EventBus` | Publish transition notifications; deliver inbound events | In-process asyncio pub/sub | NATS JetStream, Kafka or Redis Streams |
| `TimerStore` | Persist timers and return the ones due | SQLite table plus an in-memory heap | Shared table with per-shard leases |
| `Placement` | Decide which worker owns an instance | Local dictionary | Consistent-hash ring or lease table |
| `Clock` | Current time | System clock | System clock; a fake clock in tests |
| `EffectAdapter` | Carry out effects that call outside systems (HTTP, email) | One adapter per effect kind | Unchanged |

The store is the most important port. Its append takes the expected revision and fails on mismatch, which gives optimistic concurrency now and fencing later.

```python
class EventStore(Protocol):
    async def load(self, instance_id: str) -> tuple[Snapshot | None, list[LogRecord]]: ...
    async def append(
        self,
        instance_id: str,
        records: list[LogRecord],        # event, machine version, transitions
        expected_revision: int,
        outbox: list[Effect],
        dedup_key: str | None,
    ) -> AppendResult: ...               # Appended | Conflict | Duplicate
    async def save_snapshot(self, snapshot: Snapshot) -> None: ...
    def read_log(self, instance_id: str, after: int = 0) -> AsyncIterator[LogRecord]: ...
    async def pending_outbox(self, limit: int) -> list[OutboxItem]: ...
    async def ack_outbox(self, ids: list[int]) -> None: ...
```

**Event sourcing**

- The log, not a state table, is the source of truth. Each accepted event is appended as one record: revision, event, machine version and the transitions it caused.
- A snapshot of configuration and context is written every N records (configurable) and when an actor is evicted. Loading reads the latest snapshot and replays the records after it.
- Replay runs the same pure step with the pinned machine version, so hooks must be deterministic: no clock, randomness or I/O. Time comes from `event.ts`.
- Snapshots are a cache. Deleting them all is safe, because every instance can be rebuilt from its log.
- Rejected events are not appended; they show only in the event status.
- A version migration appends a migration record, so the log still replays from the first event.
- Any instance can be rebuilt as it was at any revision, which gives an audit trail and time-travel debugging.

Adapters are chosen in one config file, so swapping SQLite for PostgreSQL changes no code outside the adapter.

## External API

The API is HTTP plus one WebSocket endpoint, served by Starlette on uvicorn. Sending an event returns `202 Accepted` with an event id as soon as the event is queued. With `?wait=true` the call waits for the commit and returns the new configuration instead. Callers follow async results on `/subscribe` or with `GET /events/{event_id}`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/machines` | List loaded machine types and versions |
| `GET` | `/machines/{type}/{version}` | Spec, plus the graph as Mermaid for documentation |
| `POST` | `/machines/{type}/instances` | Create an instance with an optional id and initial context |
| `GET` | `/instances/{id}` | Active configuration, context, revision and the events allowed now |
| `POST` | `/instances/{id}/events` | Send an event: name, payload, idempotency key; returns 202 and an event id |
| `GET` | `/events/{event_id}` | Status of a sent event: queued, committed or rejected, with the resulting revision |
| `GET` | `/instances/{id}/history` | Past events and transitions from the log, newest first |
| `GET` | `/instances/{id}/at/{revision}` | The instance rebuilt as it was at that revision |
| `WS` | `/subscribe` | Stream transitions, filtered by instance id or machine type |
| `POST` | `/admin/reload` | Load new module versions |
| `GET` | `/healthz`, `/metrics` | Liveness and Prometheus metrics |

**Errors**

- `404`: unknown instance or machine.
- `409`: no transition for this event in the current state, or a revision conflict.
- `422`: payload fails validation, or every matching guard returned false.
- `429`: the instance's mailbox is full (backpressure).
- A repeated idempotency key returns the original result with `200`, not an error.
- Without `?wait=true`, a `409` or `422` outcome is reported in the event status and on `/subscribe`, not in the 202 response.

## Path to distribution

Distribution becomes a matter of swapping adapters because v1 already keeps five invariants. Breaking any of them in v1 would make the later move a rewrite.

**Invariants v1 must keep**

1. One writer per instance at a time, enforced by the mailbox and by the revision check on commit.
2. Transition logic is pure, so any node can run any step and get the same result.
3. Every side effect goes through the transactional outbox, never directly from a hook.
4. Instances are reached only by id, never by in-memory reference.
5. Every event carries an idempotency key, so redelivery is harmless.

**Steps, in order**

1. **Shared store.** Replace SQLite with PostgreSQL. Several nodes can then run, each owning a subset of instances.
2. **Ownership.** `Placement` becomes a lease table or a consistent-hash ring keyed by instance id. The lease epoch is written with each commit as a fencing token, so a node that lost its lease cannot overwrite state.
3. **Routing.** A node that receives an event for an instance it does not own forwards it to the owner. A simpler alternative is a Kafka or NATS stream partitioned by instance id: each node consumes its partitions and so owns those instances.
4. **Timers and outbox.** Both are partitioned the same way, so each node fires only its own timers and drains only its own outbox.
5. **Cross-instance events.** Effects that send events to other instances go through the bus instead of the local router.
6. **High availability.** Rely on PostgreSQL replication first. Raft per shard is only worth it if the database becomes the bottleneck.

Nothing in the module format or the API changes across these steps.

## Observability, testing and layout

**Observability**

- Structured JSON logs, each line tagged with instance id, machine type, event name and revision.
- One OpenTelemetry span per event, from API receipt through commit to effect dispatch.
- Prometheus metrics: events per second, step latency, mailbox depth, rejected events, outbox lag, timer lag, active actors.

**Testing**

- Machine authors unit-test their module with the pure step function alone, with no server running.
- Property tests with Hypothesis send random event sequences and check invariants: no stuck non-final states, one active leaf per active region, context always valid.
- A spec linter runs the load-time validation in CI. A replay check rebuilds stored instances from their logs and compares them with their snapshots.
- Integration tests run the full runtime on in-memory adapters and a fake clock, so a 48-hour timer fires instantly.

**Project layout**

```text
fsm-server/
  fsm/
    core/        definition.py  engine.py  effects.py
    modules/     loader.py  registry.py  validate.py  spec_models.py
    runtime/     actor.py  router.py  timers.py  dispatcher.py
    ports/       store.py  bus.py  timers.py  placement.py  clock.py
    adapters/    sqlite_store.py  memory_bus.py  local_placement.py
    api/         http.py  ws.py
    config.py    main.py
  machines/
    order/       order.yaml  hooks.py  order.schema.json
  tests/
  pyproject.toml
```

Dependencies: Python 3.12 or later, Pydantic, Starlette, uvicorn, aiosqlite, PyYAML, opentelemetry-sdk, prometheus-client, Hypothesis for tests.

## Open questions and next steps

**Open questions**

- Are history states (shallow or deep) needed? v1 leaves them out; adding them changes only how a compound state is re-entered.
- How often should snapshots be written: every N records, or by elapsed time?
- What scale is expected, in live instances and events per second? It decides whether SQLite is enough for v1.

**Next steps**

- [x] Core: `MachineDefinition`, the statechart step function and effect types, with unit tests
- [x] Modules: spec models, loader, validation and the example `order` machine
- [x] Runtime: actors, router, timer service and outbox dispatcher on in-memory adapters
- [x] SQLite event store adapter: append-only log, snapshots, revision checks and the outbox table
- [x] HTTP and WebSocket API
- [x] Metrics, tracing and the property-test suite

All six steps are implemented. Decisions made along the way, and what is not
done, are in [docs/design-notes.md](docs/design-notes.md).
