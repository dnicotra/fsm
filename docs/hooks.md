# Hooks

Hooks are the Python half of a machine: guards that decide whether a
transition may be taken, actions that compute the new context and the effects
to carry out, and migrations that move live instances to a new version.

- [The hooks module](#the-hooks-module)
- [Guards](#guards)
- [Actions](#actions)
- [The event](#the-event)
- [The context](#the-context)
- [Effects](#effects)
- [The purity rules](#the-purity-rules)
- [Errors](#errors)
- [Patterns](#patterns)
- [Migrations](#migrations)
- [Testing hooks](#testing-hooks)

## The hooks module

The spec names a module next to it, `hooks: hooks` for `hooks.py`. Each guard
and action named in the spec must be defined there with its decorator:

```python
from fsm import Effect, action, guard


@guard
def has_items(ctx, event) -> bool:
    return len(ctx.get("items", [])) > 0


@action
def stamp_submitted(ctx, event):
    return ctx | {"submitted_at": event.ts}, []
```

The decorators only mark the functions; the loader checks that each name used
as a guard is decorated with `@guard`, each action with `@action`, and that
both accept `(ctx, event)`. Undecorated functions are helpers and can't be
named in the spec by mistake.

The module is imported once per machine version, as its own module object, so
two versions of a machine never share hook functions. It may import installed
libraries, but not other files in the module folder: keep a machine's hooks in
its one hooks file, or put shared code in an installed package.

## Guards

```python
@guard
def name(ctx, event) -> bool: ...
```

A guard reads the context and the event and returns whether the transition may
be taken. It must not change anything. Truthy values count as true.

```python
@guard
def too_cold(ctx, event):
    return float(event.payload["celsius"]) < ctx["setpoint"] - ctx["hysteresis"]
```

## Actions

```python
@action
def name(ctx, event) -> tuple[dict, list[Effect]]: ...
```

An action returns a pair: the new context and a list (possibly empty) of
effects. The same function can be used as a transition action, an `entry`
action or an `exit` action.

```python
@action
def heater_on(ctx, event):
    return ctx | {"heater": True}, [Effect.call("relay", {"channel": "heater", "on": True})]
```

When several actions run for one event, each receives the context the previous
one returned; see [the order of actions](statecharts.md#the-order-of-actions).

## The event

| Attribute | Type | Meaning |
| --- | --- | --- |
| `event.name` | `str` | the event name, such as `"submit"` or `"done.state.fulfilment"` |
| `event.payload` | `dict` | the JSON payload; `{}` if none was sent |
| `event.instance_id` | `str` | the instance processing it |
| `event.ts` | `float` | when it was received, in seconds since the epoch: the only clock a hook may use |
| `event.idempotency_key` | `str` or `None` | the sender's idempotency key |
| `event.timer_id` | `str` or `None` | set when a timer fired this event |

Entry actions of the initial states see the event `fsm.start`. Actions on
`done.state.*` transitions see the internal done event, whose timestamp is the
external event's.

## The context

The context is a JSON object. Treat it as immutable and return a new one; the
`|` operator makes this short:

```python
return ctx | {"count": ctx["count"] + 1}, []
```

Nested values too:

```python
return ctx | {"stock": ctx["stock"] | {code: ctx["stock"][code] - 1}}, []
```

Changing `ctx` in place and returning it also works (the engine gives each
event its own deep copy, so a refused event leaves the stored context
untouched), but returning new values makes hooks easier to read and test.

The context must stay JSON: strings, numbers, booleans, `None`, lists and
dicts with string keys. Tuples come back as lists. A `datetime`, a `set` or an
object makes the commit fail, so store timestamps as numbers (`event.ts`).
With a `context_schema`, the context is validated after every event, and an
event that would make it invalid is refused with `context_invalid`.

## Effects

Actions request I/O by returning effects. They are carried out after the
step is committed, at least once ([details](effects-and-adapters.md)).

| Constructor | Does |
| --- | --- |
| `Effect.send(instance_id, event, payload=None)` | sends an event to an instance, possibly this one |
| `Effect.notify(topic, payload=None)` | publishes a notification to subscribers (WebSocket `/subscribe`, the bus) |
| `Effect.call(adapter, payload=None)` | asks the effect adapter named `adapter` to do something |

```python
@action
def notify_customer(ctx, event):
    return ctx, [
        Effect.notify("order.completed", {"id": ctx["id"]}),
        Effect.call("email", {"to": ctx["email"], "template": "order_completed"}),
    ]
```

Payloads must be JSON, like the context. **Do not rely on the order of keys in
a payload**: stores encode JSON with sorted keys, so `{"red": False, "green":
True}` reaches the adapter as `{"green": True, "red": False}`. If order matters
(turn one output off before another on), say so explicitly, for example with
a list of steps, or make the adapter apply a safe order.

Timer effects come from `after:` clauses only; an action returning
`StartTimer` or `CancelTimer` is a hook error.

## The purity rules

Hooks must be **deterministic**: the same context and event must always give
the same result. The log is replayed with the same hooks to rebuild instances,
so anything else would rebuild a different history.

| Don't | Do |
| --- | --- |
| `time.time()`, `datetime.now()` | `event.ts` |
| `random.random()`, `uuid.uuid4()` | send the random value in the event payload, or derive it: `f"{event.instance_id}-{ctx['count']}"` |
| read files, call HTTP, query a database | return an effect, or put the data in the event payload |
| write to globals, module-level caches | keep state in the context |
| sleep, block, compute for long | keep hooks fast; slow work belongs in an effect adapter |

Hooks run on the server's event loop, so a slow hook delays every instance.

Changing what a hook does is changing the machine: bump the version. Old
instances keep replaying with the old version's hooks. `fsm-check` replays
stored instances and compares them with their snapshots, which catches a hook
that is not deterministic or was changed in place.

## Errors

An exception in a guard or action refuses the event with reason `hook_error`
and leaves the instance unchanged. The message names the hook:

```text
guard 'too_cold' (transition 'idle' --reading-->) raised KeyError: 'celsius'
```

That makes a guard or action a reasonable place to check a payload:

```python
@guard
def valid_reading(ctx, event):
    celsius = event.payload.get("celsius")
    if not isinstance(celsius, (int, float)):
        raise ValueError("a reading needs a numeric 'celsius'")
    return True
```

An action must return exactly `(context, effects)`, with a mapping as the
context and `Effect` objects as effects; anything else is also a `hook_error`.

## Patterns

### Count, and give up after N tries

```yaml
backing_off:
  after: { 1m: retry }
  on:
    retry:
      - { to: downloading, guard: attempts_left }
      - { to: failed, actions: [report_failure] }
```

```python
@action
def count_attempt(ctx, event):
    return ctx | {"attempts": ctx["attempts"] + 1}, []


@guard
def attempts_left(ctx, event):
    return ctx["attempts"] < ctx["max_attempts"]
```

### Command, acknowledgement, timeout

Ask hardware to do something on entry, wait for its answer as an event, and
give up after a timeout. From the vending machine:

```yaml
dispensing:
  entry: [drop_product]                 # Effect.call("dispenser", ...)
  after: { 10s: dispense_timeout }
  on:
    dispensed: { to: idle, actions: [take_stock, return_change] }
    jammed: { to: out_of_order, actions: [report_jam, refund_purchase] }
    dispense_timeout: { to: out_of_order, actions: [report_jam, refund_purchase] }
```

### A watchdog

A self-transition restarts the timer, so the timer fires only if the events
stop coming. From the thermostat:

```yaml
watchdog:
  initial: fresh
  states:
    fresh:
      after: { 5m: sensor_lost }
      on:
        reading: fresh          # each reading restarts the five minutes
```

### Clean up on every way out

```yaml
heating:
  entry: [heater_on]
  exit: [heater_off]            # by reading, by timeout, by turn_off, by fault
```

### Ask another instance, and hear back

The OTA campaign tells each device to update, passing its own id; each device
reports back to that id:

```python
@action
def send_updates(ctx, event):
    update = {"firmware": ctx["firmware"], "url": ctx["url"], "campaign": event.instance_id}
    return ctx, [Effect.send(device, "update", update) for device in ctx["devices"]]


@action
def report_success(ctx, event):
    return ctx, [Effect.send(ctx["campaign"], "device_updated", {"device": event.instance_id})]
```

Delivery is at least once, so make the receiving side tolerate repeats: here
the campaign ignores a report from a device that is no longer pending. (The
runtime also drops repeats by idempotency key, but tolerating them makes the
machine robust whatever the sender.)

### Talk to yourself

`Effect.send(event.instance_id, ...)` queues a new external event for the same
instance. It is processed after the current event commits, as a separate
revision. Prefer a transition or a `done.state` event when the work belongs
to the same step.

## Migrations

When a new version changes states in a way old instances can't follow, define
`migrate_from_<n>` in the **new** version's hooks module, for each older
version `n` it can move instances from:

```python
def migrate_from_3(configuration, ctx):
    """v3 had 'waiting'; v4 splits it into 'waiting_payment' and 'waiting_stock'."""
    states = {"waiting_payment" if s == "waiting" else s for s in configuration}
    return states, ctx | {"migrated_from": 3}
```

- It receives the instance's configuration (a frozenset of state names) and
  context, and returns the new ones. It may return just the leaves: ancestors,
  initial children and parallel regions are filled in. Naming two children of
  one compound state, or an unknown state, refuses the migration.
- It is not decorated, and it must be deterministic like any hook. Its result
  is stored in the log, so replay never runs it again.
- Timers of states that are still active and still declare the same event keep
  running; others are cancelled; timed states that became active start fresh
  timers.

`POST /instances/{id}/migrate` (or `Runtime.migrate`) moves one instance,
following the shortest chain of hooks: from v3 to v5 it uses v5's
`migrate_from_3` if there is one, otherwise v4's `migrate_from_3` then v5's
`migrate_from_4`. See [versions and migrations](runtime.md#versions-and-migrations).

## Testing hooks

Hooks are plain functions; call them directly:

```python
from fsm.core import Event
from hooks import too_cold

def test_too_cold_uses_the_hysteresis():
    ctx = {"setpoint": 20.0, "hysteresis": 0.5}
    assert too_cold(ctx, Event("reading", {"celsius": 19.4}))
    assert not too_cold(ctx, Event("reading", {"celsius": 19.6}))
```

Or test them through the machine with the pure step function; see
[Testing](testing.md).
