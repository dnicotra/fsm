# Examples

Machines aimed at hardware interaction, each with a simulated device, a
scripted story and tests. The [examples walkthrough](../docs/examples.md)
explains each one, with its diagram and the story's output.

```console
$ python -m examples.demo                 # run every story on a fake clock
$ python -m examples.demo thermostat      # one story
$ fsm-server --config examples/fsm.toml   # the server with every simulator, in real time
```

| Folder | Holds |
| --- | --- |
| [`machines/`](machines) | the machine modules: spec, hooks and context schema each |
| [`devices/`](devices/__init__.py) | simulated hardware, as effect adapters ([`base.py`](devices/base.py) is the shared `Device` class) |
| [`devices/real_hardware.py`](devices/real_hardware.py) | the same adapters for real hardware: gpiozero, a serial relay board, MQTT |
| [`scenarios.py`](scenarios.py) | one scripted story per example |
| [`story.py`](story.py) | the harness that runs a story on a fake clock |
| [`fsm.toml`](fsm.toml) | a server config wiring every machine to its simulator |

| Machine | Hardware | Story |
| --- | --- | --- |
| [smart_lock](machines/smart_lock/smart_lock.yaml) | bolt motor, keypad, door contact | unlock, hold the door, auto-lock, three wrong codes, lockout |
| [traffic_light](machines/traffic_light/traffic_light.yaml) | GPIO lamps, push button, lamp-current sensor | a pedestrian cuts green short, WALK, a lamp burns out, flashing mode |
| [thermostat](machines/thermostat/thermostat.yaml) | temperature sensor, heater relay | heat up, hysteresis, new setpoint, sensor unplugged, watchdog |
| [garage_door](machines/garage_door/garage_door.yaml) | motor, limit switches, infrared beam, light | open, auto-close, a cat breaks the beam, a jam, travel timeout |
| [vending_machine](machines/vending_machine/vending_machine.yaml) | coin acceptor, keypad, dispenser, hopper, display | buy, sold out, change, walk away, a jam, service and restock |
| [ota_device](machines/ota_device/ota_device.yaml), [ota_campaign](machines/ota_campaign/ota_campaign.yaml) | a fleet of devices | roll out 2.0.0 to four devices: retries, a corrupt image, a failed boot and rollback |

To try one against your own hardware, write an effect adapter with the same
commands (see [effects and adapters](../docs/effects-and-adapters.md)) and
point the config's `[adapters.<name>]` at it.
