"""A simulated keypad lock: bolt motor, buzzer, keypad and door contact sensor."""

from __future__ import annotations

from .base import Device


class SmartLockHardware(Device):
    """Effect adapter ``lock``: ``{"bolt": "out" | "in"}`` and ``{"beep": "ok" | "error" | "alarm"}``."""

    def __init__(self, instance_id: str = "front-door") -> None:
        super().__init__()
        self.instance_id = instance_id
        self.bolt = "unknown"
        self.beeps: list[str] = []

    async def call(self, payload, *, instance_id, idempotency_key):
        if self.seen(idempotency_key):
            return
        if "bolt" in payload:
            self.bolt = payload["bolt"]
        if "beep" in payload:
            self.beeps.append(payload["beep"])

    async def type_code(self, code: str):
        return await self.emit(self.instance_id, "code_entered", {"code": code}, wait=True)

    async def open_door(self):
        return await self.emit(self.instance_id, "door_opened", wait=True)

    async def close_door(self):
        return await self.emit(self.instance_id, "door_closed", wait=True)
