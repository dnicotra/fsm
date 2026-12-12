"""A simulated vending machine: coin acceptor, keypad, dispenser motor with drop sensor,
change hopper, display and service door."""

from __future__ import annotations

from .base import Device


class VendingHardware(Device):
    """One object for three effect adapters, told apart by their payload:

    - ``display``: ``{"text": str}``
    - ``dispenser``: ``{"code": str}``; the drop sensor reports ``dispensed`` or ``jammed``
    - ``hopper``: ``{"cents": int}`` pays out change
    """

    def __init__(self, instance_id: str = "vm-1", *, dispense_seconds: float = 2.0) -> None:
        super().__init__()
        self.instance_id = instance_id
        self.dispense_seconds = dispense_seconds
        self.screen: list[str] = []
        self.paid_out = 0
        self.returned_coins: list[int] = []
        self.delivered: list[str] = []
        self.jam_next = False

    async def call(self, payload, *, instance_id, idempotency_key):
        if self.seen(idempotency_key):
            return
        if "text" in payload:
            self.screen.append(payload["text"])
        elif "cents" in payload:
            self.paid_out += int(payload["cents"])
        elif "code" in payload:
            self._dispense(payload["code"])
        else:
            raise ValueError(f"unknown vending command {payload!r}")

    def _dispense(self, code: str) -> None:
        if self.jam_next:
            self.jam_next = False
            self.later(self.dispense_seconds, self.instance_id, "jammed", {"code": code})
        else:
            self.delivered.append(code)
            self.later(self.dispense_seconds, self.instance_id, "dispensed", {"code": code})

    # Customer and service actions ------------------------------------------------------------------

    async def insert_coin(self, cents: int) -> None:
        """The acceptor waits for the machine's answer and returns the coin if it was refused."""
        status = await self.emit(self.instance_id, "coin", {"cents": cents}, wait=True)
        if status.state.value != "committed":
            self.returned_coins.append(cents)

    async def press(self, code: str) -> None:
        await self.emit(self.instance_id, "select", {"code": code}, wait=True)

    async def press_cancel(self) -> None:
        await self.emit(self.instance_id, "cancel", wait=True)

    async def open_service_door(self) -> None:
        await self.emit(self.instance_id, "service_open", wait=True)

    async def close_service_door(self) -> None:
        await self.emit(self.instance_id, "service_close", wait=True)

    async def restock(self, code: str, count: int) -> None:
        await self.emit(self.instance_id, "restock", {"code": code, "count": count}, wait=True)
