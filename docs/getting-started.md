# Getting started

This guide builds a small machine from nothing: a keypad door lock with a
motorised bolt. You will write its spec and hooks, check it with the linter,
unit-test it without a server, run it in the server, drive it over HTTP, and
connect it to (simulated) hardware. The finished machine is
[`examples/machines/smart_lock`](../examples/machines/smart_lock/smart_lock.yaml).

- [1. Install](#1-install)
- [2. A first machine](#2-a-first-machine)
- [3. Check it](#3-check-it)
- [4. Unit-test it](#4-unit-test-it)
- [5. Grow it: timers, a door sensor, a lockout](#5-grow-it-timers-a-door-sensor-a-lockout)
- [6. Run it in the server](#6-run-it-in-the-server)
- [7. Connect the hardware](#7-connect-the-hardware)
- [8. Where next](#8-where-next)

## 1. Install

You need Python 3.12 or later.

```console
$ git clone <this repository> fsm-server && cd fsm-server
$ python -m venv .venv && . .venv/bin/activate
$ pip install -e ".[test]"
$ fsm-server --help
```

The install gives you three commands:

| Command | Does |
| --- | --- |
| `fsm-server` | runs the HTTP and WebSocket server (`python -m fsm` is the same) |
| `fsm-lint` | validates machine modules exactly as the server does at load time |
| `fsm-check` | replays a database's instances from their logs and compares them with their snapshots |

## 2. A first machine

A machine is a **module**: a folder with a YAML spec and, if the machine needs
logic, a Python hooks file next to it.

```text
my_machines/
  smart_lock/
    smart_lock.yaml
    hooks.py
```

Start with two states. While `locked`, typing the right code moves the lock to
`unlocked`; `lock` moves it back.

```yaml
# my_machines/smart_lock/smart_lock.yaml
machine: smart_lock
version: 1
initial: locked
hooks: hooks                      # the Python module next to this file
initial_context: { code: "1234" }

states:
  locked:
    entry: [bolt_out]
    on:
      code_entered: { to: unlocked, guard: code_matches }
  unlocked:
    entry: [bolt_in]
    on:
      lock: locked
```

Read it as: *in `locked`, on the event `code_entered`, if the guard
`code_matches` passes, go to `unlocked`*. Entering a state runs its `entry`
actions.

The hooks hold the logic YAML cannot express:

```python
# my_machines/smart_lock/hooks.py
from fsm import Effect, action, guard


@guard
def code_matches(ctx, event):
    return event.payload.get("code") == ctx["code"]


@action
def bolt_out(ctx, event):
    return ctx, [Effect.call("lock", {"bolt": "out"})]


@action
def bolt_in(ctx, event):
    return ctx, [Effect.call("lock", {"bolt": "in"})]
```

Three rules make hooks work:

- A **guard** returns `True` or `False` from the instance's context `ctx` and
  the `event`.
- An **action** returns the new context and a list of **effects**. It never
  moves the bolt itself: `Effect.call("lock", …)` asks the server to do it,
  after the new state has been stored.
- Both are **pure**: no I/O, no clock, no randomness. The time of the event is
  `event.ts`. This is what makes machines testable and replayable. See
  [Hooks](hooks.md).

## 3. Check it

```console
$ fsm-lint my_machines
ok    smart_lock v1  my_machines/smart_lock/smart_lock.yaml
```

The linter runs every load-time check: the YAML shape, that targets exist, that
every state is reachable and none is a dead end, that each hook named in YAML
exists with the right decorator and signature, and more (the full list is in
the [spec reference](spec-reference.md#validation)). Introduce a typo to see
what an error looks like:

```console
$ fsm-lint my_machines
error my_machines/smart_lock/smart_lock.yaml:
  - state 'locked', event 'code_entered': guard 'code_maches' is not defined in the hooks module
```

## 4. Unit-test it

The engine is a pure function, `step(definition, state, event)`, so a machine
can be tested without starting anything:

```python
# test_smart_lock.py
from fsm.core import Event, start, step
from fsm.modules import load_machine

lock = load_machine("my_machines/smart_lock/smart_lock.yaml").definition


def test_right_code_unlocks():
    state = start(lock, Event("fsm.start", instance_id="door"), None).state
    assert state.configuration == {"locked"}

    result = step(lock, state, Event("code_entered", {"code": "1234"}, "door"))
    assert result.committed
    assert result.state.configuration == {"unlocked"}
    assert [e.payload for e in result.effects] == [{"bolt": "in"}]


def test_wrong_code_is_refused():
    state = start(lock, Event("fsm.start", instance_id="door"), None).state
    result = step(lock, state, Event("code_entered", {"code": "0000"}, "door"))
    assert result.status == "rejected" and result.reason == "guards_failed"
    assert result.state is state          # nothing changed
```

`start` enters the initial states; `step` processes one event and returns a
`StepResult` with the new state, the effects to carry out, and the transitions
taken. [Testing](testing.md) covers integration and property tests too.

## 5. Grow it: timers, a door sensor, a lockout

A real lock should lock itself again, should not do so while the door is
open, and should resist guessing. Here is the finished spec:

```yaml
machine: smart_lock
version: 1
initial: locked
hooks: hooks
context_schema: smart_lock.schema.json
initial_context: { code: "1234", failures: 0, max_failures: 3 }

states:
  locked:
    entry: [bolt_out]
    on:
      code_entered:
        - { to: unlocked, guard: code_matches, actions: [reset_failures, beep_ok] }
        - { to: lockout, guard: last_attempt, actions: [count_failure, alert_lockout] }
        - { actions: [count_failure, beep_error] }

  unlocked:
    entry: [bolt_in]
    after: { 30s: auto_lock }
    on:
      auto_lock: locked
      lock: locked
      door_opened: open

  open:
    on:
      door_closed: unlocked    # re-entering unlocked restarts the 30 seconds

  lockout:
    after: { 5m: lockout_over }
    on:
      lockout_over: { to: locked, actions: [reset_failures] }
```

What is new:

- **A list of transitions for one event.** They are tried in order and the
  first whose guard passes is taken. The last one has no `to`: it is a
  *targetless* transition that only runs its actions, so a wrong code counts a
  failure and beeps without leaving `locked`.
- **Timers.** `after: { 30s: auto_lock }` starts a durable timer whenever
  `unlocked` is entered; leaving `unlocked` cancels it. When it fires, the
  instance receives the event `auto_lock`. Timers survive restarts.
- **Restarting a timer by re-entering.** Opening the door leaves `unlocked`
  (cancelling the timer); closing it enters `unlocked` again, which starts a
  fresh 30 seconds.
- **A context schema.** `smart_lock.schema.json` is a JSON Schema the context
  must match after every step; an event that would break it is refused.

```json
{
  "type": "object",
  "properties": {
    "code": { "type": "string", "pattern": "^[0-9]{4,8}$" },
    "failures": { "type": "integer", "minimum": 0 },
    "max_failures": { "type": "integer", "minimum": 1 }
  },
  "required": ["code", "failures", "max_failures"]
}
```

The new hooks are in [`hooks.py`](../examples/machines/smart_lock/hooks.py).
As a diagram (the server draws this for you, see `GET /machines/{type}/{version}`):

```mermaid
stateDiagram-v2
    [*] --> locked
    locked
    unlocked
    open
    lockout
    locked --> unlocked : code_entered [code_matches] / reset_failures, beep_ok
    locked --> lockout : code_entered [last_attempt] / count_failure, alert_lockout
    locked --> locked : code_entered / count_failure, beep_error (internal)
    unlocked --> locked : auto_lock (after 30s)
    unlocked --> locked : lock
    unlocked --> open : door_opened
    open --> unlocked : door_closed
    lockout --> locked : lockout_over (after 5m) / reset_failures
```

Timers are ordinary events in unit tests: fire one by sending its event with
its `timer_id`, at its due time.

```python
def test_auto_lock_after_30_seconds():
    state = start(lock, Event("fsm.start", instance_id="door", ts=0.0), None).state
    state = step(lock, state, Event("code_entered", {"code": "1234"}, "door", ts=10.0)).state
    (timer,) = state.timers
    assert (timer.event, timer.due_at) == ("auto_lock", 40.0)

    fired = step(lock, state, Event("auto_lock", instance_id="door", ts=40.0, timer_id=timer.timer_id))
    assert fired.state.configuration == {"locked"}
```

## 6. Run it in the server

```console
$ fsm-server --machines examples/machines
INFO fsm: starting on http://127.0.0.1:8000
```

Without `--store sqlite` the server keeps everything in memory, which is
handy while developing; see [Configuration](configuration.md) for durable
storage. In another terminal, create an instance. Your `context` keys are
merged over the spec's `initial_context`:

```console
$ curl -X POST localhost:8000/machines/smart_lock/instances -d '{"id": "front-door"}'
{
  "id": "front-door", "machine": "smart_lock", "version": 1, "revision": 1,
  "configuration": ["locked"],
  "context": {"code": "1234", "failures": 0, "max_failures": 3},
  "allowed_events": ["code_entered"], "final": false, "timers": []
}
```

Send an event and wait for the result with `?wait=true`:

```console
$ curl -X POST 'localhost:8000/instances/front-door/events?wait=true' \
       -d '{"name": "code_entered", "payload": {"code": "1234"}}'
{
  "event_id": "e8d9963f706642668960160b87b0510d", "instance_id": "front-door",
  "event": "code_entered", "status": "committed", "revision": 3,
  "instance": {
    "configuration": ["unlocked"],
    "allowed_events": ["auto_lock", "door_opened", "lock"],
    "timers": [{"timer_id": "front-door:unlocked:30s:3.1", "state": "unlocked",
                "event": "auto_lock", "due_at": 1797039541.59}],
    ...
  }
}
```

Without `?wait=true` the server answers `202 Accepted` as soon as the event is
queued, and you follow it at `/events/{event_id}`. An event the lock cannot
take is refused with a reason:

```console
$ curl -X POST 'localhost:8000/instances/front-door/events?wait=true' -d '{"name": "lock"}'
{"event_id": "…", "status": "rejected", "reason": "no_transition",
 "detail": "no active state handles 'lock'", ...}            # HTTP 409
```

Every accepted event is in the instance's log, newest first, and any past
revision can be rebuilt:

```console
$ curl 'localhost:8000/instances/front-door/history?limit=2'
$ curl localhost:8000/instances/front-door/at/2
```

Watch transitions live over WebSocket (here with
[websocat](https://github.com/vi/websocat)):

```console
$ websocat 'ws://localhost:8000/subscribe?instance_id=front-door'
{"topic": "fsm.transition", "instance_id": "front-door", "revision": 4,
 "payload": {"event": "auto_lock", "configuration": ["locked"], ...}, ...}
```

Thirty seconds after unlocking, that message arrives: the `auto_lock` timer
fired. Every endpoint is in the [API reference](api.md).

## 7. Connect the hardware

So far `Effect.call("lock", …)` effects go nowhere; the server keeps them in
its outbox and retries, because no adapter named `lock` exists. An **effect
adapter** is a Python object with an async `call` method:

```python
class BoltMotor:
    async def call(self, payload, *, instance_id, idempotency_key):
        if "bolt" in payload:
            await drive_motor(payload["bolt"])      # your hardware library here
```

Hardware also talks back: the keypad, the door contact. An adapter with a
`start(runtime)` method receives the runtime and can send events:

```python
class Keypad:
    async def start(self, runtime):
        self.runtime = runtime            # e.g. listen to a serial port in a task

    async def on_code(self, code):
        await self.runtime.send("front-door", "code_entered", {"code": code})
```

The repository has a simulated lock,
[`SmartLockHardware`](../examples/devices/lock.py). Wire it in with a config
file:

```toml
# lock.toml
machines = ["examples/machines"]

[adapters.lock]
factory = "examples.devices:SmartLockHardware"
instance_id = "front-door"
```

```console
$ fsm-server --config lock.toml
```

Now the bolt commands reach the (simulated) motor. The same story, scripted on
a fake clock so that minutes pass instantly:

```console
$ python -m examples.demo smart_lock
=== smart_lock ===
[    0.0s] installed: ['locked'], bolt out
[    0.0s] code 1234: ['unlocked'], bolt in, beeps ['ok']
[   60.0s] door held open for a minute: ['open'] (no auto-lock while open)
[   90.0s] closed, 30 s later: ['locked'], bolt out
[   90.0s] notification smart_lock.lockout: {'failures': 3}
[   90.0s] three wrong codes: ['lockout'], beeps ['error', 'error', 'alarm']
[   90.0s] the right code during lockout is refused: no_transition
[  390.0s] 5 minutes later: ['locked']
```

[Effects and adapters](effects-and-adapters.md) explains delivery guarantees
and shows adapters for GPIO, serial ports and MQTT.

## 8. Where next

- [Concepts](concepts.md), for the vocabulary used everywhere else.
- [Statechart semantics](statecharts.md), for nested and parallel states.
- [Examples walkthrough](examples.md), six more hardware machines.
- [Operations](operations.md), before you run it for real.
