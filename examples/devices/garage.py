"""A simulated garage door: a motor that moves the door, two limit switches,
an infrared obstruction beam, a wall button, a light and a buzzer."""

from __future__ import annotations

from .base import Device


class GarageDoorHardware(Device):
    """Effect adapter ``garage``: ``{"motor": "up" | "down" | "stop"}``, ``{"light": bool}``, ``{"beep": n}``.

    The door takes ``travel_seconds`` to move fully. When it reaches an end the
    matching limit switch reports ``open_limit`` or ``closed_limit``.
    """

    def __init__(self, instance_id: str = "garage-1", *, travel_seconds: float = 12.0) -> None:
        super().__init__()
        self.instance_id = instance_id
        self.travel_seconds = travel_seconds
        self.position = 0.0  # 0 closed, 1 open
        self.motor = "stop"
        self.light = False
        self.beeps = 0
        self.jammed = False
        self._since = 0.0
        self._limit = None
        self.motor_log: list[tuple[float, str]] = []

    async def call(self, payload, *, instance_id, idempotency_key):
        if self.seen(idempotency_key):
            return
        if "motor" in payload:
            self._run_motor(payload["motor"])
        if "light" in payload:
            self.light = bool(payload["light"])
        if "beep" in payload:
            self.beeps += int(payload["beep"])

    def _run_motor(self, command: str) -> None:
        if command not in ("up", "down", "stop"):
            raise ValueError(f"unknown motor command {command!r}")
        self._update_position()
        if self._limit is not None:
            self._limit.cancel()
            self._limit = None
        self.motor = command
        self.motor_log.append((self.runtime.clock.now(), command))
        if self.jammed or command == "stop":
            return
        if command == "up":
            self._limit = self.later((1.0 - self.position) * self.travel_seconds, self.instance_id, "open_limit")
        else:
            self._limit = self.later(self.position * self.travel_seconds, self.instance_id, "closed_limit")

    def _update_position(self) -> None:
        now = self.runtime.clock.now()
        moved = 0.0 if self.jammed else (now - self._since) / self.travel_seconds
        if self.motor == "up":
            self.position = min(1.0, self.position + moved)
        elif self.motor == "down":
            self.position = max(0.0, self.position - moved)
        self._since = now

    # Inputs and faults -----------------------------------------------------------------------------

    async def press_button(self) -> None:
        await self.emit(self.instance_id, "button")

    async def break_beam(self) -> None:
        """Something crossed the infrared beam under the door."""
        await self.emit(self.instance_id, "obstruction")

    def jam(self) -> None:
        """The door stops moving although the motor runs: no limit switch will ever close."""
        self._update_position()
        self.jammed = True
        if self._limit is not None:
            self._limit.cancel()
            self._limit = None

    def door_position(self) -> float:
        self._update_position()
        return round(self.position, 3)
