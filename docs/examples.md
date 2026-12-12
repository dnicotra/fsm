# Examples walkthrough

Seven machines, six of them aimed at hardware. Each is a module in
[`examples/machines`](../examples/machines), runs against a simulated device in
[`examples/devices`](../examples/devices/__init__.py), and has a scripted story
in [`examples/scenarios.py`](../examples/scenarios.py) that runs on a fake
clock, so minutes and hours pass instantly:

```console
$ python -m examples.demo                    # every story
$ python -m examples.demo garage_door        # one
$ fsm-server --config examples/fsm.toml      # the server, with every simulator, in real time
```

The story output below is what `python -m examples.demo` prints (times are
seconds since the story began). The diagrams are what
`GET /machines/{machine}/{version}` returns. The tests in
[`tests/examples`](../tests/examples/test_examples.py) check the stories'
outcomes and run random events through every machine.

| Example | Hardware | Techniques |
| --- | --- | --- |
| [smart_lock](#smart-lock) | bolt motor, keypad, door contact, buzzer | guards tried in order, a fallback transition, auto-lock and lockout timers |
| [traffic_light](#traffic-light) | GPIO lamps, push button, lamp-current sensor | nested states, two timers in one state, a parent transition as fallback, fault mode |
| [thermostat](#thermostat) | temperature sensor, heater relay | hysteresis guards, a parallel watchdog, schema-checked settings, exit-action safety |
| [garage_door](#garage-door) | motor, limit switches, infrared beam, light | a top-level parallel state, travel timeouts, safety reversal, auto-close |
| [vending_machine](#vending-machine) | coin acceptor, keypad, dispenser and drop sensor, change hopper, display | money in the context, hardware acknowledgements, refunds on every failure path |
| [ota_device + ota_campaign](#ota-rollout) | a fleet of devices over the network | retries with backoff, rollback, instances messaging each other, fan-out and fan-in |
| [order](#order) | none | the design's business example: hierarchy, parallel completion, a 48-hour timer |

## Smart lock

[`smart_lock.yaml`](../examples/machines/smart_lock/smart_lock.yaml) ·
[`hooks.py`](../examples/machines/smart_lock/hooks.py) ·
[device](../examples/devices/lock.py)

The tutorial machine from [Getting started](getting-started.md). A keypad
unlocks a motorised bolt; the lock relocks itself 30 seconds after the door
closes, never while it is open; three wrong codes lock the keypad out for five
minutes.

| Hardware | To the machine | From the machine |
| --- | --- | --- |
| keypad | `code_entered {code}` | |
| door contact | `door_opened`, `door_closed` | |
| bolt motor | | `lock {"bolt": "in" \| "out"}` |
| buzzer | | `lock {"beep": "ok" \| "error" \| "alarm"}` |

<!-- diagram: smart_lock -->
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

- `code_entered` has three candidates on `locked`, tried in order: the right
  code unlocks; a wrong code that is the last allowed attempt locks out; any
  other wrong code only counts and beeps (a targetless fallback).
- Opening the door leaves `unlocked`, which cancels the auto-lock timer;
  closing it re-enters `unlocked`, which starts a fresh 30 seconds.
- In `lockout` nothing handles `code_entered`, so even the right code is
  refused (`no_transition`) until the five-minute timer ends it.

```text
$ python -m examples.demo smart_lock
[    0.0s] installed: ['locked'], bolt out
[    0.0s] code 1234: ['unlocked'], bolt in, beeps ['ok']
[   60.0s] door held open for a minute: ['open'] (no auto-lock while open)
[   90.0s] closed, 30 s later: ['locked'], bolt out
[   90.0s] notification smart_lock.lockout: {'failures': 3}
[   90.0s] three wrong codes: ['lockout'], beeps ['error', 'error', 'alarm']
[   90.0s] the right code during lockout is refused: no_transition
[  390.0s] 5 minutes later: ['locked']
```

## Traffic light

[`traffic_light.yaml`](../examples/machines/traffic_light/traffic_light.yaml) ·
[`hooks.py`](../examples/machines/traffic_light/hooks.py) ·
[device](../examples/devices/traffic.py) ·
[gpiozero version](../examples/devices/real_hardware.py)

A pedestrian crossing. The lamps cycle red (20 s), green (at least 7 s, at
most 30 s), yellow (4 s). A pedestrian's button press is remembered, lights
WAIT, cuts green short once its minimum is served, and turns WALK on during
the next red. A burnt-out lamp switches the crossing to flashing yellow until
a technician resets it.

| Hardware | To the machine | From the machine |
| --- | --- | --- |
| push button (GPIO input) | `button` | |
| lamp-current sensor | `fault {lamp}` | |
| red, yellow, green, WALK, WAIT lamps (GPIO outputs) | | `gpio {"set": {pin: bool, ...}}` |
| technician | `reset`, `maintenance`, `resume`, `power_off` | |

<!-- diagram: traffic_light -->
```mermaid
stateDiagram-v2
    [*] --> controller
    state controller {
        [*] --> operating
        state operating {
            [*] --> red
            red
            green
            yellow
        }
        state flashing {
            [*] --> flash_on
            flash_on
            flash_off
        }
        maintenance
    }
    powered_down --> [*]
    controller --> powered_down : power_off / all_off
    operating --> flashing : fault / record_fault
    operating --> maintenance : maintenance / all_off
    operating --> operating : button / remember_pedestrian (internal)
    red --> green : next (after 20s) / count_cycle
    green --> yellow : next (after 30s)
    green --> yellow : min_green (after 7s) [pedestrian_waiting]
    green --> yellow : button [min_green_served] / remember_pedestrian
    green --> green : button / remember_pedestrian (internal)
    yellow --> red : next (after 4s)
    flashing --> operating : reset
    flash_on --> flash_off : blink (after 1s)
    flash_off --> flash_on : blink (after 1s)
    maintenance --> operating : resume
```

- `green` has two timers: `min_green` after 7 s, which ends green only if
  someone is waiting (a guard), and `next` after 30 s, which always does.
- `button` is handled at two levels: `green` handles it itself (cut green
  short if 7 s have passed, otherwise remember), and `operating`, the parent,
  handles it in `red` and `yellow` by just remembering. The deeper transition
  wins.
- `fault` and `maintenance` on `operating` apply in every lamp phase;
  `power_off` on `controller` applies everywhere, including flashing mode.
- The GPIO adapter switches outputs off before switching any on (break before
  make): stores reorder payload keys, and two lamps must never light together.
  The test checks that red, yellow and green are never on at once.

```text
$ python -m examples.demo traffic_light
[    0.0s] powered on: ['red'], lamps ['red']
[   20.0s] after 20 s of red: ['green'], lamps ['green']
[   22.0s] pedestrian presses the button 2 s into green: lamps ['green', 'wait'] (WAIT lit, green holds)
[   27.0s] 7 s of green served, someone is waiting: ['yellow']
[   31.0s] red again, and WALK is on: lamps ['red', 'walk']
[   85.0s] a full cycle with nobody waiting: ['red'], lamps ['red']
[   90.0s] notification traffic_light.fault: {'lamp': 'red'}
[   90.0s] the red lamp burns out: ['flash_on']
[   92.0s] blinking yellow, one second on, one off: ['flash_on'], lamps ['yellow']
[   92.0s] technician resets: ['red'], lamps ['red']
[   92.0s] power off: ['powered_down'], lamps [], final=True
```

## Thermostat

[`thermostat.yaml`](../examples/machines/thermostat/thermostat.yaml) ·
[`hooks.py`](../examples/machines/thermostat/hooks.py) ·
[device](../examples/devices/thermostat.py) ·
[serial relay version](../examples/devices/real_hardware.py)

Heating control with hysteresis: heat below setpoint − 0.5 °C, stop at
setpoint + 0.5 °C, hold in between. A watchdog region notices a sensor that
stops reporting and fails safe.

| Hardware | To the machine | From the machine |
| --- | --- | --- |
| temperature sensor, every minute | `reading {celsius}` | |
| heater relay | | `relay {"channel": "heater", "on": bool}` |
| user | `turn_on`, `turn_off`, `set_setpoint {celsius}`, `reset` | |
| | | notifications `thermostat.setpoint`, `thermostat.alarm` |

<!-- diagram: thermostat -->
```mermaid
stateDiagram-v2
    [*] --> standby
    standby
    state running {
        state control {
            [*] --> idle
            idle
            heating
        }
        --
        state watchdog {
            [*] --> fresh
            fresh
        }
    }
    note right of running : parallel
    fault
    standby --> running : turn_on
    standby --> standby : set_setpoint / store_setpoint (internal)
    standby --> standby : reading / store_reading (internal)
    running --> standby : turn_off
    running --> running : set_setpoint / store_setpoint (internal)
    running --> fault : sensor_lost / alarm_sensor_lost
    idle --> heating : reading [too_cold] / store_reading
    idle --> idle : reading / store_reading (internal)
    heating --> idle : reading [warm_enough] / store_reading
    heating --> heating : reading / store_reading (internal)
    heating --> fault : heating_too_long (after 2h) / alarm_heater
    fresh --> fresh : reading
    fault --> standby : reset
```

- `running` is parallel: `control` decides heating, `watchdog` watches the
  sensor. Every `reading` moves both regions in one step.
- The watchdog's `fresh` state re-enters itself on every reading, which
  restarts its five-minute timer: the timer fires only if readings stop.
- `heating` turns the heater off in its `exit` action, so every way out
  (warm enough, `turn_off`, sensor lost, heating too long) switches it off.
- The context schema limits the setpoint to 5–30 °C, so `set_setpoint 45` is
  refused with `context_invalid` before anything changes.

```text
$ python -m examples.demo thermostat
[    0.0s] turned on at 17.0 °C, setpoint 20 °C: ['idle', 'fresh']
[   60.0s] first reading: ['heating', 'fresh'], heater on
[ 1860.0s] 30 minutes of hysteresis control (19.5 to 20.5 °C): heater on at 60 s, off at 1140 s, on at 1800 s; now 19.6 °C
[ 1860.0s] notification thermostat.setpoint: {'celsius': 22.0}
[ 2160.0s] setpoint 22 °C: ['heating', 'fresh'], heater on
[ 2160.0s] setpoint 45 °C is refused by the context schema: context_invalid
[ 2160.0s] the sensor cable comes loose
[ 2460.0s] notification thermostat.alarm: {'alarm': 'sensor_lost', 'last_reading_at': 1700002160.0}
[ 2520.0s] watchdog: ['fault'], heater off
[ 2520.0s] reset: ['standby']
```

## Garage door

[`garage_door.yaml`](../examples/machines/garage_door/garage_door.yaml) ·
[`hooks.py`](../examples/machines/garage_door/hooks.py) ·
[device](../examples/devices/garage.py)

A garage door opener with the safety behaviour such openers need: it reverses
when something crosses the beam while closing, it stops and alarms if the
door never reaches its end position, it closes itself after five minutes open,
and a courtesy light stays on for three minutes after any button press.

| Hardware | To the machine | From the machine |
| --- | --- | --- |
| wall button | `button` | |
| open and closed limit switches | `open_limit`, `closed_limit` | |
| infrared obstruction beam | `obstruction` | |
| motor | | `garage {"motor": "up" \| "down" \| "stop"}` |
| light, buzzer | | `garage {"light": bool}`, `garage {"beep": n}` |

<!-- diagram: garage_door -->
```mermaid
stateDiagram-v2
    [*] --> garage
    state garage {
        state door {
            [*] --> closed
            closed
            opening
            open
            closing
            stopped
            fault
        }
        --
        state light {
            [*] --> dark
            dark
            lit
        }
    }
    note right of garage : parallel
    closed --> opening : button
    opening --> open : open_limit
    opening --> stopped : button
    opening --> fault : travel_timeout (after 20s) / alarm_motor
    open --> closing : button
    open --> closing : auto_close (after 5m)
    closing --> closed : closed_limit / count_cycle
    closing --> opening : obstruction / count_reversal, beep
    closing --> opening : button
    closing --> fault : travel_timeout (after 20s) / alarm_motor
    stopped --> closing : button
    fault --> stopped : reset
    dark --> lit : button
    dark --> lit : obstruction
    lit --> lit : button
    lit --> dark : light_timeout (after 3m)
```

- The whole machine is one parallel state: the `door` region and the `light`
  region react to the same `button` independently.
- `opening` and `closing` start the motor on entry and stop it on exit, and
  each has a 20-second `travel_timeout`: if the limit switch never closes (a
  jammed door, a broken switch), the door goes to `fault`.
- The safety reversal is a single transition: `closing` on `obstruction` goes
  to `opening`.
- The simulator moves the door over 12 seconds and reports the limit switch
  when it gets there, unless the motor stops first; `jam()` freezes it.

```text
$ python -m examples.demo garage_door
[    0.0s] button: ['opening', 'lit'], motor up, light True
[   12.0s] open limit switch: ['open', 'lit'], motor stop
[  312.0s] auto-close after 5 minutes: ['closing', 'dark'], light False
[  318.0s] a cat crosses the beam halfway down: ['opening', 'lit'], motor up, door at 50%
[  324.0s] back up: ['open', 'lit']
[  336.0s] button, 12 s: ['closed', 'lit'], cycles 1
[  336.0s] the door jams while opening
[  356.0s] notification garage_door.fault: {'reason': 'travel_timeout'}
[  356.0s] travel timeout: ['fault', 'lit'], motor stop, beeps 13
[  536.0s] the light goes off by itself: light False
```

## Vending machine

[`vending_machine.yaml`](../examples/machines/vending_machine/vending_machine.yaml) ·
[`hooks.py`](../examples/machines/vending_machine/hooks.py) ·
[device](../examples/devices/vending.py)

Coins accumulate as credit; selecting a product checks price and stock; the
dispenser motor runs and a drop sensor confirms; change is paid out. Every
failure path gives the money back: walking away, cancelling, a jam, a missing
confirmation.

| Hardware | To the machine | From the machine |
| --- | --- | --- |
| coin acceptor | `coin {cents}` (refused coins are returned) | |
| keypad | `select {code}`, `cancel` | |
| dispenser drop sensor | `dispensed {code}`, `jammed {code}` | |
| dispenser motor | | `dispenser {"code"}` |
| change hopper | | `hopper {"cents"}` |
| display | | `display {"text"}` |
| service door | `service_open`, `service_close`, `restock {code, count}`, `set_price {code, cents}` | |

<!-- diagram: vending_machine -->
```mermaid
stateDiagram-v2
    [*] --> idle
    idle
    collecting
    dispensing
    out_of_order
    service
    idle --> collecting : coin / add_credit
    idle --> service : service_open
    collecting --> collecting : coin / add_credit
    collecting --> dispensing : select [can_buy] / charge
    collecting --> collecting : select / explain_refusal (internal)
    collecting --> idle : cancel / refund
    collecting --> idle : timeout (after 60s) / refund
    dispensing --> idle : dispensed / take_stock, return_change
    dispensing --> out_of_order : jammed / report_jam, refund_purchase
    dispensing --> out_of_order : dispense_timeout (after 10s) / report_jam, refund_purchase
    out_of_order --> service : service_open
    service --> service : restock / restock (internal)
    service --> service : set_price / set_price (internal)
    service --> idle : service_close
```

- Amounts are integer cents in the context; prices and stock are there too,
  and the schema keeps them non-negative integers.
- `select` has a guarded transition (`can_buy`) and a fallback that explains
  the refusal on the display: unknown product, sold out, or the price.
- `dispensing` is the command-acknowledge-timeout pattern: drop the product on
  entry, wait for the drop sensor, give up after 10 seconds.
- The coin acceptor sends `coin` with `wait=True` and returns the coin when the
  machine refuses it, as during `dispensing`.

```text
$ python -m examples.demo vending_machine
[    0.0s] inserted 1.50: display 'Credit 1.50'
[    0.0s] press A2: display 'A2 sold out'
[    2.0s] press A1: delivered ['A1'], ['idle']
[    4.0s] 2.00 for B1 at 1.25: change paid 0.75
[   64.0s] coin, then walk away for a minute: refunded, total paid out 1.75
[   66.0s] notification vending.jam: {'code': 'A1'}
[   66.0s] jam: ['out_of_order'], coins returned [50], paid out 3.75
[   66.0s] service: restocked A2, ['idle'], stock {'A1': 4, 'A2': 10, 'B1': 1}
```

## OTA rollout

[`ota_device.yaml`](../examples/machines/ota_device/ota_device.yaml) ·
[`ota_campaign.yaml`](../examples/machines/ota_campaign/ota_campaign.yaml) ·
[device fleet](../examples/devices/ota.py) ·
[MQTT version](../examples/devices/real_hardware.py)

Two machines that talk to each other. An `ota_campaign` instance rolls a
firmware version out to a list of `ota_device` instances, one per physical
device, and collects their reports. A device downloads (retrying with
backoff), verifies, installs and reboots; if the new image doesn't boot, it
rolls back.

| Hardware | To the machine | From the machine |
| --- | --- | --- |
| each device | `downloaded`, `download_failed`, `verified`, `corrupt`, `installed`, `booted {firmware}` | `device {"device", "cmd": "download" \| "verify" \| "install" \| "reboot" \| "rollback"}` |
| operator | `configure`, `add_devices`, `launch`, `abort`, `acknowledge` (campaign) | notification `ota.campaign_finished` |

The device:

<!-- diagram: ota_device -->
```mermaid
stateDiagram-v2
    [*] --> running
    running
    downloading
    backing_off
    verifying
    installing
    rebooting
    rolling_back
    failed
    running --> downloading : update [newer_firmware] / accept_update
    downloading --> verifying : downloaded
    downloading --> backing_off : download_failed / count_attempt
    downloading --> backing_off : download_timeout (after 10m) / count_attempt
    backing_off --> downloading : retry (after 1m) [attempts_left]
    backing_off --> failed : retry (after 1m) / report_failure
    verifying --> installing : verified
    verifying --> failed : corrupt / report_failure
    installing --> rebooting : installed
    rebooting --> running : booted [booted_target] / commit_firmware, report_success
    rebooting --> rolling_back : booted
    rebooting --> rolling_back : boot_timeout (after 5m)
    rolling_back --> failed : booted / report_failure
    rolling_back --> failed : boot_timeout (after 10m) / report_failure
    failed --> downloading : update [newer_firmware] / accept_update
    failed --> running : acknowledge
```

The campaign:

<!-- diagram: ota_campaign -->
```mermaid
stateDiagram-v2
    [*] --> draft
    draft
    rolling_out
    halted
    succeeded --> [*]
    finished_with_failures --> [*]
    timed_out --> [*]
    closed --> [*]
    draft --> draft : configure / configure (internal)
    draft --> draft : add_devices / add_devices (internal)
    draft --> rolling_out : launch [ready_to_launch] / send_updates
    rolling_out --> succeeded : device_updated [last_report_all_good] / record_success, summarise
    rolling_out --> finished_with_failures : device_updated [last_report] / record_success, summarise
    rolling_out --> rolling_out : device_updated / record_success (internal)
    rolling_out --> halted : device_failed [too_many_failures] / record_failure, summarise
    rolling_out --> finished_with_failures : device_failed [last_report] / record_failure, summarise
    rolling_out --> rolling_out : device_failed / record_failure (internal)
    rolling_out --> timed_out : deadline (after 2h) / summarise
    rolling_out --> halted : abort / summarise
    halted --> closed : acknowledge
```

- **Fan-out:** `send_updates` returns one `Effect.send(device, "update", …)` per
  device, with the campaign's own id. **Fan-in:** devices report
  `device_updated` or `device_failed` to that id; the campaign tracks
  `pending`, `updated` and `failed` in its context.
- Three candidates on each report decide the outcome: halt if too many failed,
  finish if it was the last pending device, otherwise just record.
- `backing_off` retries the download after a minute, up to `max_attempts`.
- `rebooting` checks that the device booted the *target* version; anything else,
  or no boot within five minutes, means `rolling_back`.
- Reports are idempotent: a report from a device no longer pending changes
  nothing, so redelivery is harmless.

The story runs four devices with scripted faults: `d2`'s first two downloads
fail, `d3`'s image is corrupt, and `d4`'s new image never boots.

```text
$ python -m examples.demo ota_rollout
[    0.0s] campaign launched to ['d1', 'd2', 'd3', 'd4']
[   60.0s] {'d1': 'rebooting', 'd2': 'backing_off', 'd3': 'failed', 'd4': 'rebooting'}
[  360.0s] {'d1': 'running', 'd2': 'running', 'd3': 'failed', 'd4': 'rolling_back'}
[  397.0s] notification ota.campaign_finished: {'failed': ['d3', 'd4'], 'firmware': '2.0.0', 'pending': [], 'updated': ['d1', 'd2']}
[  960.0s] {'d1': 'running', 'd2': 'running', 'd3': 'failed', 'd4': 'failed'}
[ 2160.0s] {'d1': 'running', 'd2': 'running', 'd3': 'failed', 'd4': 'failed'}
[ 2160.0s] campaign ['finished_with_failures']: updated ['d1', 'd2'], failed ['d3', 'd4']
[ 2160.0s] installed firmware: {'d1': '2.0.0', 'd2': '2.0.0', 'd3': '1.0.0', 'd4': '1.0.0'}
```

With `max_failure_ratio` 0.25 instead of 0.5, the second failure halts the
campaign (`tests/examples/test_examples.py` checks both).

## Order

[`order.yaml`](../machines/order/order.yaml) · [`hooks.py`](../machines/order/hooks.py)

The example from the [design](../DESIGN.md#what-changed-from-the-first-design): an order is drafted,
submitted, approved or rejected, and expires after 48 hours; fulfilment runs
payment and shipping in parallel and completes when both are done.

<!-- diagram: order -->
```mermaid
stateDiagram-v2
    [*] --> open
    state open {
        [*] --> draft
        draft
        submitted
    }
    state fulfilment {
        state payment {
            [*] --> pending
            pending
            settled --> [*]
        }
        --
        state shipping {
            [*] --> packing
            packing
            in_transit
            delivered --> [*]
        }
    }
    note right of fulfilment : parallel
    completed --> [*]
    rejected --> [*]
    cancelled --> [*]
    expired --> [*]
    open --> cancelled : cancel
    draft --> submitted : submit [has_items] / stamp_submitted
    submitted --> fulfilment : approve
    submitted --> rejected : reject
    submitted --> expired : expire (after 48h)
    fulfilment --> completed : done.state.fulfilment / notify_customer
    pending --> settled : paid
    packing --> in_transit : shipped
    in_transit --> delivered : delivered
```

- `cancel` on `open` applies to `draft` and `submitted`.
- `done.state.fulfilment` is raised when both regions reach their final states,
  in whichever order `paid` and `delivered` arrive.
- `tests/core/test_engine_order.py` walks it through the pure step function;
  `tests/runtime/test_runtime.py` runs it in the runtime with the 48-hour timer
  on a fake clock.
