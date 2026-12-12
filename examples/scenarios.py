"""One scripted story per example, run on a fake clock with simulated hardware.

    python -m examples.demo traffic_light

Each function returns what happened, so the tests can check it.
"""

from __future__ import annotations

from collections.abc import Callable

from .devices import (
    FirmwareFleet,
    GarageDoorHardware,
    RoomSimulator,
    SmartLockHardware,
    TrafficLightHardware,
    VendingHardware,
)
from .story import Story


async def smart_lock(say: Callable[[str], None] = print) -> dict:
    hw = SmartLockHardware("front-door")
    async with Story({"lock": hw}, say) as s:
        await s.runtime.create("smart_lock", instance_id="front-door")
        await s.settle()
        s.tell(f"installed: {await s.states('front-door')}, bolt {hw.bolt}")
        await hw.type_code("1234")
        await s.settle()
        s.tell(f"code 1234: {await s.states('front-door')}, bolt {hw.bolt}, beeps {hw.beeps}")
        await hw.open_door()
        await s.wait(60)
        s.tell(f"door held open for a minute: {await s.states('front-door')} (no auto-lock while open)")
        await hw.close_door()
        await s.wait(30)
        s.tell(f"closed, 30 s later: {await s.states('front-door')}, bolt {hw.bolt}")
        for code in ("0000", "1111", "2222"):
            await hw.type_code(code)
        await s.settle()
        s.tell(f"three wrong codes: {await s.states('front-door')}, beeps {hw.beeps[-3:]}")
        late = await hw.type_code("1234")
        s.tell(f"the right code during lockout is refused: {late.reason}")
        await s.wait(5 * 60)
        s.tell(f"5 minutes later: {await s.states('front-door')}")
        view = await s.runtime.get("front-door")
        return {"states": await s.states("front-door"), "bolt": hw.bolt, "beeps": hw.beeps,
                "failures": view.context["failures"], "late": late.reason, "notifications": s.notifications}


async def traffic_light(say: Callable[[str], None] = print) -> dict:
    hw = TrafficLightHardware("crossing-1")
    async with Story({"gpio": hw}, say) as s:
        await s.runtime.create("traffic_light", instance_id="crossing-1")
        await s.settle()
        s.tell(f"powered on: {await s.states('crossing-1')}, lamps {hw.lit()}")

        await s.wait(20)
        s.tell(f"after 20 s of red: {await s.states('crossing-1')}, lamps {hw.lit()}")
        await s.wait(2)
        await hw.press_button()
        await s.settle()
        s.tell(f"pedestrian presses the button 2 s into green: lamps {hw.lit()} (WAIT lit, green holds)")
        await s.wait(5)
        s.tell(f"7 s of green served, someone is waiting: {await s.states('crossing-1')}")
        await s.wait(4)
        s.tell(f"red again, and WALK is on: lamps {hw.lit()}")
        walk_seen = hw.pins["walk"]

        await s.wait(20 + 30 + 4)
        s.tell(f"a full cycle with nobody waiting: {await s.states('crossing-1')}, lamps {hw.lit()}")

        await s.wait(5)
        await hw.lamp_burnt_out("red")
        await s.settle()
        s.tell(f"the red lamp burns out: {await s.states('crossing-1')}")
        await s.wait(2)
        s.tell(f"blinking yellow, one second on, one off: {await s.states('crossing-1')}, lamps {hw.lit()}")
        await s.send("crossing-1", "reset")
        s.tell(f"technician resets: {await s.states('crossing-1')}, lamps {hw.lit()}")
        await s.send("crossing-1", "power_off")
        view = await s.runtime.get("crossing-1")
        s.tell(f"power off: {sorted(view.configuration)}, lamps {hw.lit()}, final={view.final}")
        return {"walk_seen": walk_seen, "cycles": view.context["cycles"], "final": view.final,
                "history": hw.history, "notifications": s.notifications}


async def thermostat(say: Callable[[str], None] = print) -> dict:
    room = RoomSimulator("living-room", start_celsius=17.0)
    async with Story({"relay": room}, say) as s:
        await s.runtime.create("thermostat", instance_id="living-room")
        await s.send("living-room", "turn_on")
        s.tell(f"turned on at {room.celsius:.1f} °C, setpoint 20 °C: {await s.states('living-room')}")
        await s.wait(60)
        s.tell(f"first reading: {await s.states('living-room')}, heater {'on' if room.heater else 'off'}")
        await s.wait(30 * 60)
        view = await s.runtime.get("living-room")
        cycle = ", ".join(f"{'on' if on else 'off'} at {t - s.start:.0f} s" for t, on in room.switches)
        s.tell(f"30 minutes of hysteresis control (19.5 to 20.5 °C): heater {cycle}; now {view.context['temperature']} °C")
        reached_idle = any(not on for _, on in room.switches)

        await s.send("living-room", "set_setpoint", {"celsius": 22.0})
        await s.wait(5 * 60)
        s.tell(f"setpoint 22 °C: {await s.states('living-room')}, heater {'on' if room.heater else 'off'}")

        refused = await s.runtime.send("living-room", "set_setpoint", {"celsius": 45}, wait=True)
        s.tell(f"setpoint 45 °C is refused by the context schema: {refused.reason}")

        room.unplug_sensor()
        s.tell("the sensor cable comes loose")
        await s.wait(6 * 60)
        s.tell(f"watchdog: {await s.states('living-room')}, heater {'on' if room.heater else 'off'}")
        await s.send("living-room", "reset")
        room.plug_sensor()
        s.tell(f"reset: {await s.states('living-room')}")
        return {"reached_idle": reached_idle, "final_states": await s.states("living-room"),
                "heater": room.heater, "switches": room.switches, "refused": refused.reason,
                "notifications": s.notifications}


async def garage_door(say: Callable[[str], None] = print) -> dict:
    hw = GarageDoorHardware("garage-1", travel_seconds=12)
    async with Story({"garage": hw}, say) as s:
        await s.runtime.create("garage_door", instance_id="garage-1")
        await hw.press_button()
        await s.settle()
        s.tell(f"button: {await s.states('garage-1')}, motor {hw.motor}, light {hw.light}")
        await s.wait(12)
        s.tell(f"open limit switch: {await s.states('garage-1')}, motor {hw.motor}")

        await s.wait(5 * 60)
        s.tell(f"auto-close after 5 minutes: {await s.states('garage-1')}, light {hw.light}")
        await s.wait(6)
        await hw.break_beam()
        await s.settle()
        s.tell(f"a cat crosses the beam halfway down: {await s.states('garage-1')}, motor {hw.motor}, "
               f"door at {hw.door_position():.0%}")
        await s.wait(6)
        s.tell(f"back up: {await s.states('garage-1')}")

        await hw.press_button()
        await s.wait(12)
        view = await s.runtime.get("garage-1")
        s.tell(f"button, 12 s: {await s.states('garage-1')}, cycles {view.context['cycles']}")

        hw.jam()
        await hw.press_button()
        s.tell("the door jams while opening")
        await s.wait(20)
        s.tell(f"travel timeout: {await s.states('garage-1')}, motor {hw.motor}, beeps {hw.beeps}")
        await s.wait(3 * 60)
        s.tell(f"the light goes off by itself: light {hw.light}")
        view = await s.runtime.get("garage-1")
        return {"reversals": view.context["reversals"], "cycles": view.context["cycles"],
                "states": await s.states("garage-1"), "motor_log": hw.motor_log, "light": hw.light,
                "beeps": hw.beeps, "notifications": s.notifications}


async def vending_machine(say: Callable[[str], None] = print) -> dict:
    hw = VendingHardware("vm-1")
    async with Story({"display": hw, "dispenser": hw, "hopper": hw}, say) as s:
        await s.runtime.create("vending_machine", instance_id="vm-1")
        await s.settle()
        for cents in (100, 50):
            await hw.insert_coin(cents)
        await s.settle()
        s.tell(f"inserted 1.50: display '{hw.screen[-1]}'")
        await hw.press("A2")
        await s.settle()
        s.tell(f"press A2: display '{hw.screen[-1]}'")
        await hw.press("A1")
        await s.wait(2)
        s.tell(f"press A1: delivered {hw.delivered}, {await s.states('vm-1')}")

        await hw.insert_coin(200)
        await hw.press("B1")
        await s.wait(2)
        s.tell(f"2.00 for B1 at 1.25: change paid {hw.paid_out / 100:.2f}")

        await hw.insert_coin(100)
        await s.wait(60)
        s.tell(f"coin, then walk away for a minute: refunded, total paid out {hw.paid_out / 100:.2f}")

        await hw.insert_coin(200)
        hw.jam_next = True
        await hw.press("A1")
        await hw.insert_coin(50)  # while dispensing: the acceptor gives it back
        await s.wait(2)
        s.tell(f"jam: {await s.states('vm-1')}, coins returned {hw.returned_coins}, "
               f"paid out {hw.paid_out / 100:.2f}")
        await hw.open_service_door()
        await hw.restock("A2", 10)
        await hw.close_service_door()
        view = await s.runtime.get("vm-1")
        s.tell(f"service: restocked A2, {await s.states('vm-1')}, stock {view.context['stock']}")
        return {"delivered": hw.delivered, "paid_out": hw.paid_out, "returned": hw.returned_coins,
                "stock": view.context["stock"], "states": await s.states("vm-1"), "screen": hw.screen,
                "notifications": s.notifications}


async def ota_rollout(say: Callable[[str], None] = print, *, max_failure_ratio: float = 0.5) -> dict:
    faults = {"d2": {"download_failures": 2}, "d3": {"corrupt": True}, "d4": {"bad_boot": True}}
    fleet = FirmwareFleet(faults)
    devices = ["d1", "d2", "d3", "d4"]
    async with Story({"device": fleet}, say) as s:
        for device in devices:
            fleet.add(device)
            await s.runtime.create("ota_device", instance_id=device)
        await s.runtime.create("ota_campaign", instance_id="rollout-2.0",
                               context={"devices": [], "pending": [], "updated": [], "failed": [],
                                        "firmware": None, "url": None, "max_failure_ratio": max_failure_ratio})
        await s.send("rollout-2.0", "configure", {"firmware": "2.0.0", "url": "https://updates.example/fw/2.0.0.bin"})
        await s.send("rollout-2.0", "add_devices", {"devices": devices})
        await s.send("rollout-2.0", "launch")
        s.tell(f"campaign launched to {devices}")
        for minutes in (1, 5, 10, 20):
            await s.wait(minutes * 60)
            states = {d: (await s.states(d))[0] for d in devices}
            s.tell(f"{states}")
        campaign = await s.runtime.get("rollout-2.0")
        firmware = {d: (await s.runtime.get(d)).context["firmware"] for d in devices}
        s.tell(f"campaign {sorted(campaign.configuration)}: updated {campaign.context['updated']}, "
               f"failed {campaign.context['failed']}")
        s.tell(f"installed firmware: {firmware}")
        return {"campaign": sorted(campaign.configuration), "updated": campaign.context["updated"],
                "failed": campaign.context["failed"], "firmware": firmware, "commands": fleet.commands,
                "notifications": s.notifications}


ALL = {
    "smart_lock": smart_lock,
    "traffic_light": traffic_light,
    "thermostat": thermostat,
    "garage_door": garage_door,
    "vending_machine": vending_machine,
    "ota_rollout": ota_rollout,
}
