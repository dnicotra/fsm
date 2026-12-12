"""Templates for the same adapters on real hardware. Not used by the tests.

Each class has the shape the runtime expects from an effect adapter: an async
``call(payload, *, instance_id, idempotency_key)``, and optionally ``start``
and ``stop``. Hardware libraries are imported in ``start``, so this module
imports anywhere.

Hardware calls usually block. Keep them out of the event loop with
``asyncio.to_thread``, and hand input from library threads to the loop with
``asyncio.run_coroutine_threadsafe``.
"""

from __future__ import annotations

import asyncio
from typing import Any


class GpioZeroTrafficLight:
    """Raspberry Pi lamps and button for the traffic_light example, with gpiozero.

    Config::

        [adapters.gpio]
        factory = "examples.devices.real_hardware:GpioZeroTrafficLight"
        instance_id = "crossing-1"
        pins = { red = 17, yellow = 27, green = 22, walk = 23, wait = 24 }
        button_pin = 25
    """

    def __init__(self, instance_id: str, pins: dict[str, int], button_pin: int) -> None:
        self.instance_id = instance_id
        self.pin_numbers = pins
        self.button_pin = button_pin
        self.leds: dict[str, Any] = {}

    async def start(self, runtime: Any) -> None:
        from gpiozero import LED, Button  # type: ignore[import-not-found]

        loop = asyncio.get_running_loop()
        self.leds = {name: LED(pin) for name, pin in self.pin_numbers.items()}
        self.button = Button(self.button_pin, bounce_time=0.05)
        # gpiozero calls this from its own thread.
        self.button.when_pressed = lambda: asyncio.run_coroutine_threadsafe(
            runtime.send(self.instance_id, "button"), loop
        )

    async def call(self, payload: dict, *, instance_id: str, idempotency_key: str) -> None:
        # Setting a pin to the value it has is harmless, so redelivery needs no bookkeeping.
        # Break before make: every "off" first, since payload key order is not preserved.
        for name, on in sorted(payload["set"].items(), key=lambda item: item[1]):
            await asyncio.to_thread(self.leds[name].on if on else self.leds[name].off)

    async def stop(self) -> None:
        for led in self.leds.values():
            led.close()


class SerialRelayBoard:
    """A relay board on a serial port speaking a line protocol (``RELAY 1 ON``), with pyserial.

    Used as the thermostat's ``relay`` adapter. Readings the board prints
    (``TEMP 21.5``) are sent to the thermostat as ``reading`` events.

    Config::

        [adapters.relay]
        factory = "examples.devices.real_hardware:SerialRelayBoard"
        port = "/dev/ttyUSB0"
        instance_id = "living-room"
        channels = { heater = 1 }
    """

    def __init__(self, port: str, instance_id: str, channels: dict[str, int], baudrate: int = 9600) -> None:
        self.port_name = port
        self.instance_id = instance_id
        self.channels = channels
        self.baudrate = baudrate
        self._reader: asyncio.Task[None] | None = None

    async def start(self, runtime: Any) -> None:
        import serial  # type: ignore[import-not-found]

        self.serial = serial.Serial(self.port_name, self.baudrate, timeout=1)
        self._reader = asyncio.get_running_loop().create_task(self._read_lines(runtime))

    async def _read_lines(self, runtime: Any) -> None:
        while True:
            line = (await asyncio.to_thread(self.serial.readline)).decode(errors="replace").strip()
            if line.startswith("TEMP "):
                await runtime.send(self.instance_id, "reading", {"celsius": float(line.split()[1])})

    async def call(self, payload: dict, *, instance_id: str, idempotency_key: str) -> None:
        channel = self.channels[payload["channel"]]
        command = f"RELAY {channel} {'ON' if payload['on'] else 'OFF'}\n".encode()
        await asyncio.to_thread(self.serial.write, command)

    async def stop(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
        self.serial.close()


class MqttFleetBridge:
    """Talks to real devices for the ota_device example over MQTT, with aiomqtt.

    Commands go to ``fleet/<device>/cmd``; devices publish events such as
    ``{"event": "downloaded"}`` on ``fleet/<device>/events``, which become
    events for the instance of the same id. The idempotency key travels with
    each command so devices can drop repeats.

    Config::

        [adapters.device]
        factory = "examples.devices.real_hardware:MqttFleetBridge"
        host = "mqtt.example.com"
    """

    def __init__(self, host: str, port: int = 1883) -> None:
        self.host = host
        self.port = port
        self._task: asyncio.Task[None] | None = None

    async def start(self, runtime: Any) -> None:
        import aiomqtt  # type: ignore[import-not-found]

        self.client = aiomqtt.Client(self.host, self.port)
        await self.client.__aenter__()
        await self.client.subscribe("fleet/+/events")
        self._task = asyncio.get_running_loop().create_task(self._listen(runtime))

    async def _listen(self, runtime: Any) -> None:
        import json

        async for message in self.client.messages:
            device = str(message.topic).split("/")[1]
            data = json.loads(message.payload)
            await runtime.send(device, data.pop("event"), data, idempotency_key=data.pop("id", None))

    async def call(self, payload: dict, *, instance_id: str, idempotency_key: str) -> None:
        import json

        message = {k: v for k, v in payload.items() if k != "device"} | {"id": idempotency_key}
        await self.client.publish(f"fleet/{payload['device']}/cmd", json.dumps(message), qos=1)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        await self.client.__aexit__(None, None, None)
