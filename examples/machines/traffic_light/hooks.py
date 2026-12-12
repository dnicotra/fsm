"""Hooks for the pedestrian crossing. Lamps are driven through the `gpio` effect adapter."""

from fsm import Effect, action, guard

MIN_GREEN_SECONDS = 7.0


def gpio(**pins):
    return Effect.call("gpio", {"set": pins})


@action
def lamps_red(ctx, event):
    effects = [gpio(red=True, yellow=False, green=False)]
    if ctx["pedestrian_waiting"]:
        effects.append(gpio(walk=True, wait=False))
        return ctx | {"pedestrian_waiting": False}, effects
    return ctx, effects


@action
def walk_off(ctx, event):
    return ctx, [gpio(walk=False)]


@action
def lamps_green(ctx, event):
    return ctx | {"green_since": event.ts}, [gpio(red=False, yellow=False, green=True)]


@action
def lamps_yellow(ctx, event):
    return ctx, [gpio(red=False, yellow=True, green=False)]


@action
def count_cycle(ctx, event):
    return ctx | {"cycles": ctx["cycles"] + 1}, []


@guard
def pedestrian_waiting(ctx, event):
    return ctx["pedestrian_waiting"]


@guard
def min_green_served(ctx, event):
    return event.ts - ctx.get("green_since", event.ts) >= MIN_GREEN_SECONDS


@action
def remember_pedestrian(ctx, event):
    if ctx["pedestrian_waiting"]:
        return ctx, []
    return ctx | {"pedestrian_waiting": True}, [gpio(wait=True)]


@action
def flash_lamp_on(ctx, event):
    return ctx, [gpio(red=False, yellow=True, green=False, walk=False)]


@action
def flash_lamp_off(ctx, event):
    return ctx, [gpio(yellow=False)]


@action
def record_fault(ctx, event):
    lamp = event.payload.get("lamp", "unknown")
    return ctx | {"last_fault": lamp}, [Effect.notify("traffic_light.fault", {"lamp": lamp})]


@action
def all_off(ctx, event):
    return ctx | {"pedestrian_waiting": False}, [gpio(red=False, yellow=False, green=False, walk=False, wait=False)]
