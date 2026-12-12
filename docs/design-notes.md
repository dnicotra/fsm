# Design notes

Decisions made while implementing [DESIGN.md](../DESIGN.md), where the design
left a choice open or where implementing it showed a gap. Each says what was
chosen and why, so it can be revisited.

- [Engine](#engine)
- [Modules](#modules)
- [Runtime](#runtime)
- [Stores](#stores)
- [API](#api)
- [Observability](#observability)
- [The design's open questions](#the-designs-open-questions)
- [Not done](#not-done)
- [Problems found along the way](#problems-found-along-the-way)

## Engine

| Decision | Why |
| --- | --- |
| An instance's state includes its **running timers**; a timer event whose timer is no longer running is `ignored` (`stale_timer`) | without it, a timer that fired while the instance left and re-entered a state would end the new visit early |
| Timer ids are deterministic: `<instance>:<state>:<delay>:<revision>.<n>` | replay must produce the same ids; the revision makes each entry's timer distinct |
| A timer started and cancelled within one event produces no effects | nothing outside needs to know |
| Only the engine creates `StartTimer` and `CancelTimer`; an action returning one is a `hook_error` | timers belong to states (`after`); ad-hoc timers would escape cancellation on exit |
| `Event.ts` is a float of seconds since the epoch | the design's own hook stores `event.ts` in the context, which must be JSON |
| **Targetless transitions** (no `to`) run actions without exiting or entering | common need: count, store a reading, update a setting in place |
| `on_unhandled: ignore` covers `guards_failed` as well as `no_transition` | both mean "no transition taken"; the reason is still reported |
| At most 100 microsteps per event (`too_many_microsteps`) | done events can form a loop; a step must terminate |
| Creating an instance is its own step and log record (`fsm.start`), revision 1 | initial entry actions run and produce effects; replay starts from it |
| All transitions with a target are external (exit and re-enter the source) | as the design describes ("least common compound ancestor"); targetless transitions cover the internal case |

## Modules

| Decision | Why |
| --- | --- |
| Every YAML file in a module folder is one version (`order.yaml`, `order.v3.yaml`) | instances on an old version must replay after a restart, so old versions have to stay on disk |
| A loaded version is never replaced; changed content under the same version is refused | its instances replay with it; changing it would change history |
| A version is fingerprinted by its normalised spec (without file names) and the contents of its hooks and schema | renaming files to keep an old version next to a new one must not count as a change (found while writing the upgrade steps) |
| YAML 1.2 booleans; duplicate keys are errors | PyYAML's YAML 1.1 reads every `on:` key as `True` |
| Guards and actions must carry their decorator | a helper in `hooks.py` can't be named in the spec by mistake |
| `initial_context` is a spec key | the design asks that schema and initial context agree, but its example has nowhere to put one |
| `done.state.<name>` must name a compound or parallel state | a typo would otherwise never fire, silently |
| **Dead ends are refused**: a non-final leaf with no way out on itself or an ancestor | found by the random-statechart property test; it breaks the design's "no stuck non-final states" invariant |
| JSON Schema validation uses `jsonschema` | the design names a schema but no library for it |

## Runtime

| Decision | Why |
| --- | --- |
| A context given at creation is merged over `initial_context` | replacing it lost the defaults, so a partial context failed the schema |
| Effect adapters may have `start(runtime)`, `stop()` and `idle()`, called once per adapter object | hardware input must become events; `idle()` lets `settle()` wait for simulated hardware |
| The dispatcher delivers effects one at a time, in commit order, and retries forever with capped exponential backoff | simple and ordered; a slow adapter shows up as outbox lag. No dead-letter queue yet |
| A `CallAdapter` for an unregistered adapter is retried; a `SendEvent` to a missing instance is dropped | configuring the adapter later delivers the effects; a missing instance never appears by itself |
| A transition notice (`fsm.transition`) goes through the outbox after every commit, without the context | invariant 3: every side effect through the outbox; contexts may be large or sensitive |
| Event statuses are kept in memory, bounded (`tracked_events`) | committed events are in the log; the design stores refused events nowhere else |
| `202 Accepted` means queued in memory, not stored | durable queuing would need a second write per event; clients that must not lose an event use `?wait=true` plus an idempotency key |
| Idle eviction uses real time, not the clock port | it is operational, not part of any machine's behaviour |
| **Migrations**: `Runtime.migrate` and `POST /instances/{id}/migrate` follow the shortest chain of `migrate_from_<n>` hooks; the result is stored in a migration record; timers are reconciled; a snapshot is written | the design names the hooks but no operation; storing the result means replay never re-runs a hook |
| A migration hook may return only leaf states; the configuration is completed | simpler hooks, and the result is validated anyway |
| `Runtime.settle()` waits until nothing is queued, due or in flight | tests and tools need a deterministic "done" on a fake clock |

## Stores

| Decision | Why |
| --- | --- |
| The `EventStore` port gained `find_dedup`, a `now` argument to `pending_outbox`, `retry_outbox` and `instance_ids`; outbox items carry `created_at` | idempotency lookups, retry scheduling, the replay check and the outbox-lag metric need them |
| Both stores encode everything through one JSON codec; the in-memory store round-trips values through it | a context that isn't JSON fails in tests exactly as it would in production |
| SQLite: one connection, every statement under one asyncio lock, appends in `BEGIN IMMEDIATE` | a coroutine must never read another's uncommitted outbox rows |
| The SQLite file records a schema version | a server refuses a database it doesn't understand |

## API

| Decision | Why |
| --- | --- |
| Refusal reasons map to statuses: `no_transition` and `conflict` 409; `guards_failed`, `context_invalid`, `hook_error`, `too_many_microsteps` 422; `failed` 500; `ignored` 200 | follows the design's error list, extended to every reason |
| The idempotency key can come in the body or an `Idempotency-Key` header | the header is the common HTTP convention |
| `?timeout=` bounds `?wait=true`; on timeout the answer is 202 | a waiting client must not hang forever |
| Added `POST /instances/{id}/migrate` and `?limit=` on history | see migrations; histories grow |
| No authentication | out of scope for v1; documented in [operations](operations.md#security) |

## Observability

| Decision | Why |
| --- | --- |
| The runtime reports to a small `Observer` interface; Prometheus metrics implement it | the runtime doesn't depend on a metrics library |
| Spans use the OpenTelemetry API only; `configure_tracing` installs an SDK | no cost when tracing is off |
| One span per event from queued to final, with `fsm.step` and `fsm.commit` children; effect spans link to it | the design's "one span per event, from API receipt through commit to effect dispatch"; effects run later in another task, so they link rather than nest |

## The design's open questions

- **History states**: not implemented; nothing in the examples needed them.
- **Snapshot frequency**: every N records (`snapshot_every`), plus on eviction,
  shutdown and migration. Time-based snapshots were not needed.
- **Scale**: a small machine sustained about 1 700 committed events per second
  on SQLite and 4 000–8 000 in memory, end to end, on one core of a cloud
  container. SQLite is enough for one node at that rate.

## Not done

- Several nodes: forwarding, leases, partitioned timers and outbox (the
  design's path to distribution). The ports are in place.
- Authentication and authorisation.
- A dead-letter queue for effects that keep failing; parallel effect delivery.
- Retention: the log, idempotency keys and event statuses grow without bound.
- Per-event payload schemas; eventless transitions; history states.
- Propagating a client's trace context from HTTP headers into event spans.

## Problems found along the way

Found by tests, benchmarks or writing these documents, and fixed:

| Problem | Found by |
| --- | --- |
| a duplicate event queued behind its original was rejected instead of reported as a duplicate, once the state had moved on | deliberately breaking the code to check the tests (mutation checks) |
| a non-final state with no way out passed validation | the random-statechart property test |
| payload key order is not preserved through the store, so a GPIO adapter could light two lamps at once | the traffic-light example's test |
| a context given at creation replaced `initial_context` | recording the API session for the docs |
| keeping an old version under a new file name was refused as a change | writing the upgrade procedure |
| `settle()` spun so hard that SQLite's worker thread starved and an outbox backlog never drained | the benchmark for the capacity numbers |
| reachability ignored the initial child of a state first reached as an ancestor | reading the validator while writing its tests |
| the stores checked a malformed append in a different order | the shared store contract tests |
