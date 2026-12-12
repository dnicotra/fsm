"""A simulated room: a temperature sensor that reports every minute, warmed by a heater relay."""

from __future__ import annotations

from .base import Device


class RoomSimulator(Device):
    """Effect adapter ``relay``. Starts reporting ``reading`` events once the runtime is up.

    The room loses ``loss_per_minute`` degrees a minute and the heater adds
    ``heat_per_minute`` while it is on.
    """

    def __init__(self, instance_id: str = "living-room", *, start_celsius: float = 17.0,
                 heat_per_minute: float = 0.3, loss_per_minute: float = 0.1, interval: float = 60.0) -> None:
        super().__init__()
        self.instance_id = instance_id
        self.celsius = start_celsius
        self.heat_per_minute = heat_per_minute
        self.loss_per_minute = loss_per_minute
        self.interval = interval
        self.heater = False
        self.sensor_connected = True
        self.switches: list[tuple[float, bool]] = []
        self._sensor = None

    async def start(self, runtime) -> None:
        await super().start(runtime)
        self._sensor = self.every(self.interval, self._tick)

    async def call(self, payload, *, instance_id, idempotency_key):
        if self.seen(idempotency_key):
            return
        if payload.get("channel") != "heater":
            raise ValueError(f"no relay channel {payload.get('channel')!r}")
        if self.heater != payload["on"]:
            self.heater = payload["on"]
            self.switches.append((self.runtime.clock.now(), self.heater))

    async def _tick(self) -> None:
        minutes = self.interval / 60
        self.celsius += (self.heat_per_minute if self.heater else 0.0) * minutes - self.loss_per_minute * minutes
        if self.sensor_connected:
            await self.emit(self.instance_id, "reading", {"celsius": round(self.celsius, 2)})

    def unplug_sensor(self) -> None:
        self.sensor_connected = False

    def plug_sensor(self) -> None:
        self.sensor_connected = True
