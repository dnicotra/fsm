"""A simulated fleet of devices that download, verify, install and boot firmware images."""

from __future__ import annotations

from .base import Device


class FirmwareFleet(Device):
    """Effect adapter ``device``: ``{"device": id, "cmd": "download" | "verify" | "install" | "reboot" | "rollback"}``.

    ``faults`` scripts what goes wrong per device:

    - ``{"download_failures": 2}``: the first two downloads fail
    - ``{"download_hangs": True}``: downloads never finish
    - ``{"corrupt": True}``: the image fails verification
    - ``{"bad_boot": True}``: the new image never boots, so the device must roll back
    """

    def __init__(self, faults: dict[str, dict] | None = None, *, download_seconds: float = 30.0,
                 boot_seconds: float = 45.0) -> None:
        super().__init__()
        self.faults = {k: dict(v) for k, v in (faults or {}).items()}
        self.download_seconds = download_seconds
        self.boot_seconds = boot_seconds
        self.installed: dict[str, str] = {}
        self.staged: dict[str, str] = {}
        self.commands: list[tuple[str, str]] = []

    def add(self, device_id: str, firmware: str = "1.0.0") -> None:
        self.installed[device_id] = firmware

    async def call(self, payload, *, instance_id, idempotency_key):
        if self.seen(idempotency_key):
            return
        device, cmd = payload["device"], payload["cmd"]
        faults = self.faults.setdefault(device, {})
        self.commands.append((device, cmd))
        if cmd == "download":
            if faults.get("download_failures", 0) > 0:
                faults["download_failures"] -= 1
                self.later(self.download_seconds, device, "download_failed", {"reason": "connection reset"})
            elif not faults.get("download_hangs"):
                self.staged[device] = payload["url"].rsplit("/", 1)[-1].removesuffix(".bin")
                self.later(self.download_seconds, device, "downloaded")
        elif cmd == "verify":
            self.later(2.0, device, "corrupt" if faults.get("corrupt") else "verified")
        elif cmd == "install":
            self.later(20.0, device, "installed")
        elif cmd == "reboot":
            if not faults.get("bad_boot"):  # a bad image hangs at boot and reports nothing
                self.installed[device] = self.staged[device]
                self.later(self.boot_seconds, device, "booted", {"firmware": self.installed[device]})
        elif cmd == "rollback":
            self.later(self.boot_seconds, device, "booted", {"firmware": self.installed.get(device, "1.0.0")})
        else:
            raise ValueError(f"unknown device command {cmd!r}")
