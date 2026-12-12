"""Simulated GPIO for the pedestrian crossing: lamp outputs, a button input, a lamp-current sensor."""

from __future__ import annotations

from .base import Device

PINS = ("red", "yellow", "green", "walk", "wait")


class TrafficLightHardware(Device):
    """Effect adapter ``gpio``. Outputs are booleans; ``history`` records every change."""

    def __init__(self, instance_id: str = "crossing-1") -> None:
        super().__init__()
        self.instance_id = instance_id
        self.pins = dict.fromkeys(PINS, False)
        self.history: list[tuple[float, str, bool]] = []

    async def call(self, payload, *, instance_id, idempotency_key):
        if self.seen(idempotency_key):
            return
        # Break before make: switch outputs off before switching any on. Payload
        # key order is not preserved (stores encode JSON with sorted keys), so
        # applying pins in the order given could light red and green together.
        for pin, value in sorted(payload["set"].items(), key=lambda item: item[1]):
            if pin not in self.pins:
                raise ValueError(f"no output pin {pin!r}")
            if self.pins[pin] != value:
                self.pins[pin] = value
                self.history.append((self.runtime.clock.now(), pin, value))

    def lit(self) -> list[str]:
        return [pin for pin, on in self.pins.items() if on]

    # Inputs --------------------------------------------------------------------------------------

    async def press_button(self) -> None:
        await self.emit(self.instance_id, "button")

    async def lamp_burnt_out(self, lamp: str) -> None:
        """The current sensor saw no current through ``lamp``."""
        await self.emit(self.instance_id, "fault", {"lamp": lamp})
