# HTTP and WebSocket API

The server speaks JSON over HTTP, plus one WebSocket endpoint. The examples
use the smart lock from [Getting started](getting-started.md), and every
response shown was recorded from a running server (ids and timestamps
shortened).

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | [`/machines`](#get-machines) | loaded machine types and versions |
| `GET` | [`/machines/{machine}/{version}`](#get-machinesmachineversion) | a version's spec and its diagram |
| `POST` | [`/machines/{machine}/instances`](#post-machinesmachineinstances) | create an instance |
| `GET` | [`/instances/{id}`](#get-instancesid) | an instance's state |
| `POST` | [`/instances/{id}/events`](#post-instancesidevents) | send an event |
| `GET` | [`/events/{event_id}`](#get-eventsevent_id) | the status of a sent event |
| `GET` | [`/instances/{id}/history`](#get-instancesidhistory) | the instance's log, newest first |
| `GET` | [`/instances/{id}/at/{revision}`](#get-instancesidatrevision) | the instance as it was at a revision |
| `POST` | [`/instances/{id}/migrate`](#post-instancesidmigrate) | move the instance to a newer machine version |
| `WS` | [`/subscribe`](#websocket-subscribe) | stream transitions and notifications |
| `POST` | [`/admin/reload`](#post-adminreload) | load new module versions |
| `GET` | [`/healthz`](#get-healthz), [`/metrics`](#get-metrics) | liveness, Prometheus metrics |

Request bodies are JSON objects; the `Content-Type` header is not required.
Errors have the shape `{"error": "<code>", "detail": "<text>"}` (see
[errors](#errors)).

## Instances

An instance is returned as:

```json
{
  "id": "front-door",
  "machine": "smart_lock",
  "version": 1,
  "revision": 3,
  "configuration": ["unlocked"],
  "context": {"code": "1234", "failures": 0, "max_failures": 3},
  "allowed_events": ["auto_lock", "door_opened", "lock"],
  "final": false,
  "timers": [
    {"timer_id": "front-door:unlocked:30s:3.1", "state": "unlocked",
     "event": "auto_lock", "due_at": 1797039541.59}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `configuration` | every active state, leaves and their ancestors, sorted by name |
| `context` | the instance's data |
| `allowed_events` | events some active state has a transition for (guards not evaluated; internal `done.state.*` left out) |
| `final` | a top-level final state is active: the instance is finished |
| `timers` | running timers; `due_at` is in seconds since the epoch |

### `POST /machines/{machine}/instances`

Creates an instance. All fields are optional.

| Field | Type | Meaning |
| --- | --- | --- |
| `id` | string | the instance id; a random one is generated if omitted |
| `context` | object | merged over the spec's `initial_context` |
| `version` | integer | the machine version; the latest if omitted |

```console
$ curl -X POST localhost:8000/machines/smart_lock/instances -d '{"id": "front-door"}'
```

`201 Created`, with `Location: /instances/front-door` and the instance:

```json
{"id": "front-door", "machine": "smart_lock", "version": 1, "revision": 1,
 "configuration": ["locked"], "context": {"code": "1234", "failures": 0, "max_failures": 3},
 "allowed_events": ["code_entered"], "final": false, "timers": []}
```

The call returns after the instance's initial states were entered (and their
entry actions ran) and the first revision was stored.

| Status | When |
| --- | --- |
| `404 unknown_machine` | no such machine or version |
| `409 instance_exists` | the id is taken |
| `422 context_invalid` | the context fails the machine's schema |
| `422 hook_error` | an entry action of the initial states raised |
| `400 bad_request` | the body is not a JSON object, or a field has the wrong type |

### `GET /instances/{id}`

```console
$ curl localhost:8000/instances/front-door
```

`200` with the instance, or `404 unknown_instance`.

## Events

### `POST /instances/{id}/events`

| Field | Type | Meaning |
| --- | --- | --- |
| `name` | string, required | the event name |
| `payload` | object | the event's data, `{}` if omitted |
| `idempotency_key` | string | makes resending harmless; also accepted as an `Idempotency-Key` header |

| Query | Meaning |
| --- | --- |
| `wait=true` | answer after the event is committed or refused, instead of once it is queued |
| `timeout=30` | how long `wait` waits, in seconds; after that the answer is `202` |

**Without `wait`**: `202 Accepted` as soon as the event is queued, with
`Location: /events/{event_id}`:

```console
$ curl -i -X POST localhost:8000/instances/front-door/events -d '{"name": "door_opened"}'
HTTP/1.1 202 Accepted
location: /events/6585e040bfe54d0699dc7848ad7d501a

{"event_id": "6585e040bfe54d0699dc7848ad7d501a", "instance_id": "front-door",
 "event": "door_opened", "status": "queued", "revision": null}
```

**With `wait=true`**: the outcome. A committed event includes the instance
after it:

```console
$ curl -X POST 'localhost:8000/instances/front-door/events?wait=true' \
       -d '{"name": "code_entered", "payload": {"code": "0000"}}'
```

```json
{"event_id": "4ac00bcc…", "instance_id": "front-door", "event": "code_entered",
 "status": "committed", "revision": 2,
 "instance": {"configuration": ["locked"], "context": {"code": "1234", "failures": 1, "max_failures": 3}, …}}
```

(The wrong code was *committed*: the lock's third, targetless transition
counted the failure.) The `instance` is read just after the commit; if other
events were processed in the meantime its `revision` is higher than the
event's.

A refused event:

```console
$ curl -X POST 'localhost:8000/instances/front-door/events?wait=true' -d '{"name": "lock"}'
```

```json
{"event_id": "8aef4c74…", "instance_id": "front-door", "event": "lock",
 "status": "rejected", "revision": null,
 "reason": "no_transition", "detail": "no active state handles 'lock'"}
```

| Status | When |
| --- | --- |
| `200` | committed, or `ignored`; or a repeated idempotency key (`"duplicate": true`, the original result) |
| `202` | queued (no `wait`, or the wait timed out) |
| `400 bad_request` | no `name`, or `payload` is not an object |
| `404 unknown_instance` | no such instance |
| `409` | refused: `no_transition`, or `conflict` |
| `422` | refused: `guards_failed`, `context_invalid`, `hook_error`, `too_many_microsteps` |
| `429 mailbox_full` | too many queued events for this instance; `Retry-After: 1` |
| `500` | `failed`: the server could not store the event; resend it |
| `503 shutting_down` | the server is stopping |

Without `wait`, a refusal is reported in the event status and on `/subscribe`,
not in the `202` response.

**Idempotency.** Send the same key again and get the original result, with
nothing changed:

```console
$ curl -X POST 'localhost:8000/instances/front-door/events?wait=true' \
       -H 'Idempotency-Key: sensor-42' -d '{"name": "door_closed"}'
{"event_id": "7d4cc180…", "status": "committed", "revision": 5, …}

$ curl -X POST localhost:8000/instances/front-door/events \
       -H 'Idempotency-Key: sensor-42' -d '{"name": "door_closed"}'
{"event_id": "7d4cc180…", "instance_id": "front-door", "event": "door_closed",
 "status": "committed", "revision": 5, "duplicate": true}          # HTTP 200
```

### `GET /events/{event_id}`

The status of an event: `queued`, `committed`, `ignored`, `rejected` or
`failed`, with `revision`, and `reason` and `detail` when refused.

```json
{"event_id": "6585e040…", "instance_id": "front-door", "event": "door_opened",
 "status": "committed", "revision": 4}
```

`404 unknown_event` if the id is unknown or its status is no longer kept
(statuses are kept in memory for the last 100 000 events; see
[runtime](runtime.md#event-statuses)).

## History and time travel

### `GET /instances/{id}/history`

The instance's log records, newest first. `?limit=N` returns at most N (100 by
default).

```console
$ curl 'localhost:8000/instances/front-door/history?limit=1'
```

```json
[
  {
    "revision": 5,
    "event_id": "7d4cc180…",
    "event": {"name": "door_closed", "payload": {}, "instance_id": "front-door",
              "idempotency_key": "sensor-42", "ts": 1797039511.93, "timer_id": null},
    "machine": "smart_lock",
    "version": 1,
    "microsteps": [
      {"event": "door_closed", "transitions": [["open", "unlocked"]],
       "exited": ["open"], "entered": ["unlocked"]}
    ]
  }
]
```

The record at revision 1 has `"initial_context"`; a migration record has
`"migration": {"from_version", "configuration", "context"}`.

### `GET /instances/{id}/at/{revision}`

The instance rebuilt from its log as it was at that revision:

```console
$ curl localhost:8000/instances/front-door/at/2
{"id": "front-door", "revision": 2, "configuration": ["locked"],
 "context": {"code": "1234", "failures": 1, "max_failures": 3}, …}
```

`404 unknown_revision` if the instance never had that revision.

### `POST /instances/{id}/migrate`

Moves the instance to a newer version of its machine with the version's
migration hooks ([details](runtime.md#versions-and-migrations)).

```console
$ curl -X POST localhost:8000/instances/o-17/migrate -d '{"version": 5}'
```

`{}` migrates to the latest version. `200` with the instance; `404
unknown_machine` if the version is not loaded; `422` with `no_migration_path`,
`hook_error`, `invalid_configuration` or `context_invalid` if it cannot be
migrated. Asking for the instance's current version changes nothing.

## Machines

### `GET /machines`

```json
[
  {"machine": "garage_door", "versions": [1], "latest": 1},
  {"machine": "order", "versions": [4], "latest": 4},
  {"machine": "smart_lock", "versions": [1], "latest": 1}
]
```

### `GET /machines/{machine}/{version}`

`version` is a number or `latest`. Returns the spec as loaded, with shorthands
expanded, and a Mermaid diagram:

```json
{
  "machine": "smart_lock",
  "version": 1,
  "source": "/srv/machines/smart_lock/smart_lock.yaml",
  "spec": {
    "machine": "smart_lock", "version": 1, "initial": "locked",
    "states": {
      "unlocked": {
        "entry": ["bolt_in"],
        "after": {"30s": "auto_lock"},
        "on": {"auto_lock": [{"to": "locked"}], "lock": [{"to": "locked"}], "door_opened": [{"to": "open"}]}
      },
      …
    }
  },
  "mermaid": "stateDiagram-v2\n    [*] --> locked\n    …"
}
```

`spec` is `null` for machines defined in Python rather than YAML.

### `POST /admin/reload`

Loads spec files added or changed since startup. Only adds versions; see
[versions](runtime.md#versions-and-migrations).

```json
{"loaded": [{"machine": "smart_lock", "version": 2}],
 "unchanged": [{"machine": "smart_lock", "version": 1}],
 "refused": [{"source": "machines/broken/broken.yaml", "problems": ["state 'x' is unreachable from the initial state"]}]}
```

## WebSocket `/subscribe`

Streams notifications as JSON text messages. Query parameters filter them; a
message must match every filter given:

| Query | Matches |
| --- | --- |
| `instance_id=front-door` | one instance |
| `machine_type=smart_lock` | every instance of a machine |
| `topic=fsm.transition` | a topic; repeat for several (`topic=a&topic=b`) |

```console
$ websocat 'ws://localhost:8000/subscribe?machine_type=smart_lock&topic=fsm.transition'
```

Each message:

```json
{"topic": "fsm.transition", "instance_id": "front-door", "machine_type": "smart_lock",
 "revision": 3, "ts": 1797039511.6,
 "payload": {"instance_id": "front-door", "machine_type": "smart_lock", "machine_version": 1,
             "revision": 3, "event_id": "e8d9963f…", "event": "code_entered",
             "configuration": ["unlocked"], "final": false,
             "microsteps": [{"event": "code_entered", "transitions": [["locked", "unlocked"]],
                             "exited": ["locked"], "entered": ["unlocked"]}]}}
```

Topics are `fsm.transition` (after every commit) and whatever topics machines
use in `Effect.notify` (`smart_lock.lockout`, `order.completed`, …). The client
sends nothing. A client that reads too slowly loses its oldest messages.

In Python, with the `websockets` package:

```python
import asyncio, json, websockets

async def watch():
    async with websockets.connect("ws://localhost:8000/subscribe?instance_id=front-door") as ws:
        async for text in ws:
            message = json.loads(text)
            print(message["topic"], message["payload"].get("configuration"))

asyncio.run(watch())
```

## Health and metrics

### `GET /healthz`

```json
{"status": "ok", "machines": 8, "live_instances": 3}
```

`live_instances` counts instances loaded in memory now (it can include ids
that turned out not to exist, until they are evicted).

### `GET /metrics`

Prometheus text format; `404` when metrics are disabled. The metrics are listed
in [operations](operations.md#metrics).

```text
fsm_events_total{machine="smart_lock",status="committed"} 5.0
fsm_events_total{machine="smart_lock",status="rejected"} 2.0
fsm_active_actors 3.0
fsm_outbox_lag_seconds 0.0
```

## Errors

| Code | HTTP | Meaning |
| --- | --- | --- |
| `bad_request` | 400 | malformed body, missing or mistyped field |
| `unknown_machine` | 404 | no such machine or version |
| `unknown_instance` | 404 | no such instance |
| `unknown_revision` | 404 | the instance never had that revision |
| `unknown_event` | 404 | no status kept for that event id |
| `instance_exists` | 409 | creating an instance whose id is taken |
| `module_error` | 409 | a module operation was refused (with `problems`) |
| `context_invalid`, `hook_error`, `no_migration_path`, `invalid_configuration` | 422 | creation or migration refused |
| `mailbox_full` | 429 | backpressure; retry after `Retry-After` seconds |
| `shutting_down` | 503 | the server is stopping |

Refused events are not errors of this shape: they answer with the event status
(`"status": "rejected"`, `"reason"`), using 409 or 422 as listed under
[events](#post-instancesidevents).
