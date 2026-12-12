# Effects and adapters

Machines never touch the outside world themselves. Their actions return
**effects**, and the server carries them out after the change is stored.
**Effect adapters** are the code that does the actual work: switching a relay,
moving a motor, sending an email. They also carry input from hardware back
into the machines as events.

- [The five effects](#the-five-effects)
- [Delivery: the outbox](#delivery-the-outbox)
- [Idempotency keys](#idempotency-keys)
- [Writing an effect adapter](#writing-an-effect-adapter)
- [Hardware input as events](#hardware-input-as-events)
- [Registering adapters](#registering-adapters)
- [Designing for hardware](#designing-for-hardware)
- [Real hardware templates](#real-hardware-templates)
- [Notifications and subscribers](#notifications-and-subscribers)
- [Events between instances](#events-between-instances)

## The five effects

| Effect | Created by | Carried out by |
| --- | --- | --- |
| `SendEvent(instance_id, event, payload)` | `Effect.send(...)` in an action | the router: queues the event for that instance |
| `Notify(topic, payload)` | `Effect.notify(...)` | the event bus: every matching subscriber gets it |
| `CallAdapter(adapter, payload)` | `Effect.call(...)` | the effect adapter registered as `adapter` |
| `StartTimer(timer_id, ..., due_at)` | the engine, entering a state with `after` | the timer service: stores the timer |
| `CancelTimer(timer_id, ...)` | the engine, exiting that state | the timer service: deletes the timer |

After every commit the runtime also publishes a **transition notice** on the
topic `fsm.transition` (see [below](#notifications-and-subscribers)).

## Delivery: the outbox

```mermaid
sequenceDiagram
  participant A as Actor
  participant S as Store
  participant D as Dispatcher
  participant X as Adapter
  A->>S: one transaction: log record, outbox rows, idempotency key
  A->>D: wake
  loop each pending outbox item, oldest first
    D->>X: call(payload, idempotency_key)
    alt success
      D->>S: acknowledge (delete the row)
    else exception
      D->>S: attempts += 1, retry after backoff
    end
  end
```

- Effects are written to the **outbox** in the same transaction as the log
  record. If the commit fails, no effect exists; if it succeeds, every effect
  exists, even if the server crashes a moment later.
- The **dispatcher** carries them out after the commit, oldest first, one at
  a time. An effect is acknowledged only after it succeeded.
- A failure (the adapter raised) is **retried** with exponential backoff:
  `retry_initial × 2^attempts` seconds, capped at `retry_max` (1 s and 5
  minutes by default; see [configuration](configuration.md#runtime)). Retries
  go on until they succeed.
- A `CallAdapter` for an adapter that isn't registered is retried too, so its
  effects are delivered once you register the adapter and restart.
- A `SendEvent` to an instance that does not exist can never succeed; it is
  dropped and logged at error level.

So delivery is **at least once**. A crash between "the adapter did it" and
"the outbox row was deleted" means the adapter is called again after restart.
Adapters must tolerate that, and the idempotency key is how they tell.

Because the dispatcher works one effect at a time, a slow adapter delays the
effects queued behind it. The `fsm_outbox_lag_seconds` metric shows this
before it becomes a problem ([operations](operations.md#metrics)).

## Idempotency keys

Every outbox item has a key, `<instance>@<revision>#<index>`: the instance,
the revision whose commit produced it, and its position among that commit's
effects. For example, `front-door@3#0` is the first effect of revision 3 of
`front-door`. The key is the same on every retry and after restarts.

- `CallAdapter`: passed to the adapter as `idempotency_key`.
- `SendEvent`: used as the event's idempotency key, so the receiving instance
  drops a redelivered event automatically.

## Writing an effect adapter

An effect adapter is any object with this method:

```python
async def call(self, payload: dict, *, instance_id: str, idempotency_key: str) -> None
```

Return normally when the work is done. Raise to have it retried later.

```python
import asyncio


class EmailAdapter:
    def __init__(self, smtp):
        self.smtp = smtp

    async def call(self, payload, *, instance_id, idempotency_key):
        # A blocking library: keep it off the event loop.
        await asyncio.to_thread(
            self.smtp.send,
            to=payload["to"],
            template=payload["template"],
            message_id=idempotency_key,     # lets the mail system drop repeats
        )
```

Guidelines:

- **Never block the event loop.** Use async libraries, or `asyncio.to_thread`
  for blocking ones. Every instance shares the loop.
- **Bound the time.** Wrap slow calls in `asyncio.wait_for(..., timeout)`. A
  timeout raises, and the effect is retried.
- **Be idempotent.** Prefer commands that set a state ("bolt out", "relay 1
  on"), which are harmless to repeat. For commands that are not ("dispense one
  can", "charge the card"), remember the keys you have handled, durably if
  repeats are costly, or pass the key to a system that deduplicates.
- **Raise only for transient failures.** A payload that can never work
  (unknown pin, malformed command) will be retried forever. Log it and
  return, or report it back as an event so the machine can react.

Optional methods, called if present:

| Method | Called |
| --- | --- |
| `async start(runtime)` | once the runtime accepts events; keep `runtime` to send events back |
| `async stop()` | first thing on shutdown; close ports, cancel tasks |
| `idle() -> bool` | by `runtime.settle()` in tests: return False while you still have work in flight |

## Hardware input as events

Buttons, sensors, limit switches and radios produce events. An adapter that
listens to hardware sends them with `runtime.send`:

```python
await runtime.send(instance_id, "reading", {"celsius": 21.5})
await runtime.send("garage-1", "closed_limit")
```

`send` returns as soon as the event is queued. With `wait=True` it returns
once the event is committed or refused, which lets hardware react to the
answer. The vending machine's coin acceptor gives the coin back if the machine
refused it:

```python
status = await runtime.send("vm-1", "coin", {"cents": 50}, wait=True)
if status.state.value != "committed":
    return_coin()
```

Hardware libraries often call you from their own thread. Hand the event to
the event loop from there:

```python
loop = asyncio.get_running_loop()                       # in start()
button.when_pressed = lambda: asyncio.run_coroutine_threadsafe(
    runtime.send("crossing-1", "button"), loop
)
```

If the device numbers its messages, pass the number as the idempotency key,
and a message the device resends is dropped:

```python
await runtime.send(device_id, data["event"], data, idempotency_key=f"{device_id}:{data['seq']}")
```

`send` raises `UnknownInstance` if the instance doesn't exist and
`MailboxFull` if it has too many queued events. Decide what the hardware
should do in each case: retry, drop, or alarm.

## Registering adapters

In the config file, each `[adapters.<name>]` section builds one adapter:
`factory` is a `module:callable`, and the other keys are passed to it as
keyword arguments.

```toml
[adapters.relay]
factory = "examples.devices.real_hardware:SerialRelayBoard"
port = "/dev/ttyUSB0"
instance_id = "living-room"
channels = { heater = 1 }
```

In Python, pass them to the runtime:

```python
runtime = Runtime(registry, adapters={"relay": SerialRelayBoard("/dev/ttyUSB0", "living-room", {"heater": 1})})
```

One object can serve several names. The vending machine's simulator is
registered as `display`, `dispenser` and `hopper`, and tells the commands
apart by their payload. Its `start` and `stop` are called once, not once per
name.

## Designing for hardware

The examples follow a few rules that make physical systems behave:

- **Put the machine in charge of time.** Timeouts belong in the spec (`after:
  { 20s: travel_timeout }`), not in adapter code, so they are durable,
  visible in the diagram and testable on a fake clock.
- **Always expect the acknowledgement to be missing.** After commanding
  hardware, wait for its confirmation as an event, with a timer for the case
  where it never comes. Examples: `dispensing` waits for `dispensed`, `opening`
  waits for `open_limit`.
- **Clean up in `exit` actions.** `exit: [motor_stop]` runs however the state
  is left: limit switch, button, timeout or fault.
- **Restart watchdogs by re-entering.** A self-transition (`reading: fresh`)
  restarts a state's timers, so the timer fires only when input stops.
- **Break before make.** Payload key order is not preserved (stores encode JSON
  with sorted keys). An adapter that sets several outputs should switch
  everything off before switching anything on, so two lamps never light
  together even briefly:

  ```python
  for pin, on in sorted(payload["set"].items(), key=lambda item: item[1]):  # False first
      set_pin(pin, on)
  ```

- **Start safe.** An adapter's `start` should put hardware into a safe state
  (motor stopped, heater off). A machine's initial states usually do the same
  with entry actions (`entry: [heater_off]`).
- **Report faults as events.** A burnt-out lamp, a jammed door or an
  overcurrent is an event (`fault`), so the machine decides what happens next.

## Real hardware templates

[`examples/devices/real_hardware.py`](../examples/devices/real_hardware.py)
has the example adapters written against real libraries. They import the
library in `start`, so the module loads anywhere; they are not exercised by
the tests.

**GPIO on a Raspberry Pi** (gpiozero), for the traffic light:

```python
class GpioZeroTrafficLight:
    async def start(self, runtime):
        from gpiozero import LED, Button
        loop = asyncio.get_running_loop()
        self.leds = {name: LED(pin) for name, pin in self.pin_numbers.items()}
        self.button = Button(self.button_pin, bounce_time=0.05)
        self.button.when_pressed = lambda: asyncio.run_coroutine_threadsafe(
            runtime.send(self.instance_id, "button"), loop)

    async def call(self, payload, *, instance_id, idempotency_key):
        for name, on in sorted(payload["set"].items(), key=lambda item: item[1]):
            await asyncio.to_thread(self.leds[name].on if on else self.leds[name].off)
```

**A serial relay board** (pyserial) with a line protocol, for the thermostat:
commands such as `RELAY 1 ON` go out, and lines such as `TEMP 21.5` come back
as `reading` events.

**A device fleet over MQTT** (aiomqtt), for the OTA example: commands are
published to `fleet/<device>/cmd` with the idempotency key in the message, and
messages on `fleet/<device>/events` become events for the instance with that
device's id.

## Notifications and subscribers

`Effect.notify(topic, payload)` publishes to the event bus. Subscribers
receive a message with the topic, the payload and where it came from:

```json
{"topic": "order.completed", "payload": {"id": "o-1"},
 "instance_id": "o-1", "machine_type": "order", "revision": 6, "ts": 1700000100.0}
```

The runtime adds a `fsm.transition` notice after every commit:

```json
{"topic": "fsm.transition", "instance_id": "o-1", "machine_type": "order", "revision": 6,
 "payload": {"instance_id": "o-1", "machine_type": "order", "machine_version": 4,
             "revision": 6, "event_id": "…", "event": "delivered",
             "configuration": ["completed"], "final": true,
             "microsteps": [{"event": "delivered", "transitions": [["in_transit", "delivered"]],
                             "exited": ["in_transit"], "entered": ["delivered"]},
                            {"event": "done.state.fulfilment", ...}]}}
```

Subscribe over WebSocket with filters (`/subscribe?topic=order.completed`, see
[the API](api.md#websocket-subscribe)) or in Python with `runtime.subscribe(...)`.
A subscriber that reads too slowly loses its oldest messages rather than
slowing the server down, so treat notifications as a live feed; the log is
the record.

## Events between instances

`Effect.send(instance_id, event, payload)` queues an event for another
instance, by id, after the sender's commit. The receiving instance processes
it like any other event, with the outbox item's key as its idempotency key, so
a redelivery is dropped. If the target does not exist, the effect is dropped
and logged.

The [OTA example](examples.md#ota-rollout) uses this in both directions: the
campaign sends `update` to each device, and each device reports
`device_updated` or `device_failed` back to the campaign.
