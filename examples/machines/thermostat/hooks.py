"""Hooks for the thermostat. The heater relay is the `relay` effect adapter."""

from fsm import Effect, action, guard


@action
def heater_on(ctx, event):
    return ctx | {"heater": True}, [Effect.call("relay", {"channel": "heater", "on": True})]


@action
def heater_off(ctx, event):
    return ctx | {"heater": False}, [Effect.call("relay", {"channel": "heater", "on": False})]


@action
def store_reading(ctx, event):
    return ctx | {"temperature": float(event.payload["celsius"]), "last_reading_at": event.ts}, []


@guard
def too_cold(ctx, event):
    return float(event.payload["celsius"]) < ctx["setpoint"] - ctx["hysteresis"]


@guard
def warm_enough(ctx, event):
    return float(event.payload["celsius"]) >= ctx["setpoint"] + ctx["hysteresis"]


@action
def store_setpoint(ctx, event):
    celsius = float(event.payload["celsius"])
    return ctx | {"setpoint": celsius}, [Effect.notify("thermostat.setpoint", {"celsius": celsius})]


@action
def alarm_sensor_lost(ctx, event):
    return ctx, [Effect.notify("thermostat.alarm", {"alarm": "sensor_lost", "last_reading_at": ctx.get("last_reading_at")})]


@action
def alarm_heater(ctx, event):
    return ctx, [Effect.notify("thermostat.alarm", {"alarm": "heating_too_long", "temperature": ctx["temperature"]})]
