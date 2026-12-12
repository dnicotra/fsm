"""Hooks for the garage door opener. All hardware is behind the `garage` effect adapter."""

from fsm import Effect, action


def garage(**command):
    return Effect.call("garage", command)


@action
def motor_up(ctx, event):
    return ctx, [garage(motor="up")]


@action
def motor_down(ctx, event):
    return ctx, [garage(motor="down")]


@action
def motor_stop(ctx, event):
    return ctx, [garage(motor="stop")]


@action
def light_on(ctx, event):
    return ctx, [garage(light=True)]


@action
def light_off(ctx, event):
    return ctx, [garage(light=False)]


@action
def beep(ctx, event):
    return ctx, [garage(beep=3)]


@action
def count_cycle(ctx, event):
    return ctx | {"cycles": ctx["cycles"] + 1}, []


@action
def count_reversal(ctx, event):
    return ctx | {"reversals": ctx["reversals"] + 1}, []


@action
def alarm_motor(ctx, event):
    return ctx, [Effect.notify("garage_door.fault", {"reason": "travel_timeout"}), garage(beep=10)]
