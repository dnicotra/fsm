"""Simulated hardware for the example machines.

Each simulator is an effect adapter: it receives the machine's commands as
``Effect.call`` effects (switch a relay, run a motor, start a download) and
reports what the hardware does back as events (a limit switch closed, a
reading arrived, the device booted). ``real_hardware.py`` shows the same
adapters written against real libraries.
"""

from .base import Device
from .garage import GarageDoorHardware
from .lock import SmartLockHardware
from .ota import FirmwareFleet
from .thermostat import RoomSimulator
from .traffic import TrafficLightHardware
from .vending import VendingHardware

__all__ = ["Device", "FirmwareFleet", "GarageDoorHardware", "RoomSimulator", "SmartLockHardware", "TrafficLightHardware", "VendingHardware"]
