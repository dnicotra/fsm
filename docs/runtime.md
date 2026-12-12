# Runtime

How the server runs machines: the parts, the life of an event, and what
happens when things fail.

- [The parts](#the-parts)
- [The life of an event](#the-life-of-an-event)
- [Idempotency](#idempotency)
- [Mailboxes and backpressure](#mailboxes-and-backpressure)
- [Actors: loading, eviction, shutdown](#actors-loading-eviction-shutdown)
- [Timers](#timers)
- [Snapshots and replay](#snapshots-and-replay)
- [One writer per instance](#one-writer-per-instance)
- [Failures and recovery](#failures-and-recovery)
- [Versions and migrations](#versions-and-migrations)
- [Event statuses](#event-statuses)
- [Towards several nodes](#towards-several-nodes)

## The parts

```mermaid
flowchart TD
  API["HTTP / WS API"] -->|events| Router
  HW["Hardware adapters<br/>runtime.send"] -->|events| Router
  Timers["Timer service<br/>heap of due timers"] -->|timer events| Router
  Router["Router<br/>finds or starts the actor"] --> Actor
  Actor["Instance actor<br/>mailbox, one event at a time"] -->|step| Engine["Engine<br/>pure step"]
  Registry["Registry<br/>machine definitions by version"] --> Engine
  Actor -->|"append: log + outbox + key"| Store[("Event store<br/>SQLite or memory")]
  Store --> Dispatcher["Dispatcher<br/>outbox → effects"]
  Dispatcher -->|notify| Bus["Event bus"]
  Dispatcher -->|call| Adapters["Effect adapters"]
  Dispatcher -->|send| Router
  Dispatcher -->|start / cancel| Timers
  Bus --> API
```

| Part | Module | Job |
| --- | --- | --- |
| router | `fsm/runtime/router.py` | finds the live actor for an instance id or starts one; queues messages; LRU eviction |
| actor | `fsm/runtime/actor.py` | owns one instance: loads it, processes its mailbox one message at a time, commits |
| engine | `fsm/core/engine.py` | the pure step function |
| dispatcher | `fsm/runtime/dispatcher.py` | carries out outbox effects after commit, with retries |
| timer service | `fsm/runtime/timers.py` | keeps timers in due order, fires them as events |
| store | `fsm/adapters/*_store.py` | the log, snapshots, idempotency keys, outbox, timers |
| bus | `fsm/adapters/memory_bus.py` | delivers notifications to subscribers |
| registry | `fsm/modules/registry.py` | loaded machine definitions, by type and version |

The engine and runtime depend only on interfaces (`fsm/ports/`), so each part
can be swapped: SQLite for PostgreSQL, the in-process bus for NATS, and so on.

## The life of an event

1. **Arrive.** A client posts it, a timer fires it, an adapter sends it, or
   another instance's `Effect.send` delivers it. It gets a timestamp from the
   runtime's clock.
2. **Duplicate check.** If it has an idempotency key that this instance already
   committed, the original result is returned at once (HTTP 200, `"duplicate": true`).
3. **Route.** The router finds the instance's actor, starting it and loading the
   instance if needed. An unknown instance is `404`.
4. **Queue.** The event goes into the actor's mailbox with an event id and
   status `queued`. A full mailbox is `429`. Without `wait`, the client gets
   `202 Accepted` now.
5. **Process.** The actor takes it, checks the key again (a duplicate may have
   been queued at the same time), and runs the engine step.
6. **Refused?** If the step refused it (no transition, guards, hook error,
   invalid context), the status becomes `rejected` (or `ignored`) with the
   reason. Nothing is stored.
7. **Commit.** Otherwise the actor appends, in one transaction, the log record,
   the effects as outbox rows, and the idempotency key, expecting the current
   revision. The status becomes `committed` with the new revision; a waiting
   client gets its answer.
8. **Effects.** The dispatcher wakes and carries out the outbox, in order.

A message takes the same path when it creates an instance (`fsm.start`) or
migrates one (`fsm.migrate`).

## Idempotency

- Keys are scoped to one instance: the same key on two instances is two
  different events.
- A repeated key returns the **original** result, even if the instance has
  moved on and the event would now be refused.
- Only committed events record their key. A refused event can be sent again
  with the same key, and may succeed then.
- Keys are kept as long as the log. Generate them from something that
  identifies the request: a client request id, a device sequence number.
- Timer events use the timer id as their key; events from `Effect.send` use the
  outbox item's key, `<sender>@<revision>#<index>`.

## Mailboxes and backpressure

Each live instance has a mailbox of at most `mailbox_size` events (1000 by
default). When it is full, `send` raises `MailboxFull`, and the API answers
`429 Too Many Requests` with `Retry-After: 1`. Nothing waits without limit,
so one flooded instance can't exhaust memory or slow the others.

## Actors: loading, eviction, shutdown

**Loading.** The first message for an instance starts its actor, which reads
the latest snapshot and the log records after it, and replays them with each
record's pinned machine version. Messages wait until loading finishes.

**Idle eviction.** An actor with nothing to do for `idle_timeout` seconds (300
by default) writes a snapshot if it is behind and exits. The next message
starts a fresh one. Beyond `max_actors` live actors (10 000), the least
recently used idle one is asked to stop.

An id that is not an instance still starts a short-lived actor (to find out
that it doesn't exist); it exits after the idle timeout or when evicted.

**Shutdown.** On exit the runtime stops, in order: adapters (`stop`), the timer
service, the dispatcher, and then every actor, which first drains its mailbox
and writes a snapshot. Outbox items not yet delivered stay in the store and are
delivered after the next start.

## Timers

- Entering a timed state commits a `StartTimer` effect; the dispatcher writes
  the timer row to the store and the timer service adds it to an in-memory heap.
- The timer service sleeps until the earliest due time (on the runtime's
  clock, which is a fake clock in tests), then sends the timer's event with
  the timer id as both `timer_id` and idempotency key.
- The row is deleted once the instance has processed the event, whatever the
  outcome. If the event could not be queued (mailbox full, shutting down) it is
  tried again after `timer_retry` seconds.
- Exiting the state commits `CancelTimer`, which deletes the row.
- At startup the heap is rebuilt from the stored rows, so timers survive
  restarts; overdue ones fire at once.
- A timer that fires after its state was left is `ignored` (`stale_timer`); a
  timer that fires again after a crash is a duplicate. Neither changes
  anything.

## Snapshots and replay

A snapshot holds an instance's configuration, context and timers at a revision.
It is written every `snapshot_every` records (100 by default), when an actor is
evicted or stopped, and after a migration. Loading uses the latest snapshot and
replays the records after it.

Snapshots are only a cache: deleting them all is safe. Replay runs the same
pure step with the same events, so it rebuilds the same state, provided the
hooks are deterministic. Replay also checks that each record produces exactly
the transitions recorded in the log; a difference raises `ReplayError` instead
of loading a wrong state. `fsm-check` runs this check over a whole database
([operations](operations.md#replay-check)).

`GET /instances/{id}/at/{revision}` and `Runtime.at_revision` rebuild an
instance as it was at any revision, from its log alone.

## One writer per instance

An instance never runs two steps at once: its actor takes one message at a
time. Every append also states the revision it expects; if the store holds a
different one (a second writer, such as a stale actor or another process on the
same database), the append fails with a conflict. The actor then reloads the
instance and runs the step again, once. A second conflict refuses the event
with reason `conflict` (HTTP 409).

## Failures and recovery

| What fails | What happens |
| --- | --- |
| a guard or action raises | the event is `rejected` (`hook_error`); the instance is unchanged |
| the context would break its schema | the event is `rejected` (`context_invalid`) |
| the store fails during commit | the event is `failed`; nothing was written; the actor reloads from the store; send it again |
| the process dies before the commit | the event was never stored; a client with `?wait=true` sees the connection drop and can retry with the same idempotency key |
| the process dies after the commit, before the effects ran | the outbox is in the store; effects run after restart |
| an adapter fails | the effect is retried with backoff until it succeeds |
| the process dies after an effect ran, before it was acknowledged | the effect runs again after restart, with the same idempotency key |
| a timer fires and the process dies before its row is deleted | it fires again after restart; the duplicate is dropped |
| a timer's state was left while its event waited | the event is `ignored` (`stale_timer`) |
| a hook is not deterministic | replay detects it (`ReplayError` when loading, a problem in `fsm-check`) |

**`202 Accepted` means queued in memory, not stored.** Events waiting in a
mailbox are lost if the process dies. A client that must not lose an event
should send it with an idempotency key and `?wait=true`, and resend with the
same key if it gets no answer: the key makes the resend harmless.

## Versions and migrations

- An instance stays on the machine version it was created with, even after a
  newer version is loaded. New instances use the latest version (or the one
  given at creation).
- `POST /admin/reload` loads new spec files. It only adds versions: a spec
  whose version is already loaded is skipped if unchanged and refused if
  changed. A broken spec is refused and the rest keep serving.
- To move a live instance to a newer version, define `migrate_from_<n>` in the
  newer version's hooks ([hooks](hooks.md#migrations)) and call
  `POST /instances/{id}/migrate` with `{"version": 5}` (or `{}` for the
  latest). The runtime takes the shortest chain of migration hooks, appends a
  migration record holding the result, reconciles timers and writes a snapshot.

A typical upgrade:

1. Keep version 4 under new names: copy `order.yaml` to `order.v4.yaml` and
   `hooks.py` to `hooks_v4.py`, and set `hooks: hooks_v4` in `order.v4.yaml`.
   This is still the same v4 to the server, which fingerprints a machine by its
   content, not its file names. Then edit `order.yaml` into version 5, with
   `migrate_from_4` in `hooks.py`.
2. `fsm-lint machines`, then `POST /admin/reload`. New orders start on v5.
3. Migrate the v4 orders that should move, or let them finish on v4.

Keep old versions loadable while any instance still uses them: replaying an
instance needs every version its log mentions.

## Event statuses

The status of each event (`GET /events/{id}`) is kept in memory, for the last
`tracked_events` events (100 000 by default). Committed events are also in
the instance's history for good; the status of a rejected or ignored event is
gone after a restart.

## Towards several nodes

This version runs on one node. The [design](../DESIGN.md#what-changed-from-the-first-design)
keeps the invariants that make distribution a matter of swapping adapters: one
writer per instance enforced by revision checks, a pure step, every side
effect through the outbox, instances reached only by id, and idempotency keys
on every event. The `Placement` port exists for that step; in v1 it says this
node owns everything.
