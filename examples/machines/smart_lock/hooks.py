"""Hooks for the smart lock. The bolt motor and buzzer are the `lock` effect adapter."""

from fsm import Effect, action, guard


@guard
def code_matches(ctx, event):
    return event.payload.get("code") == ctx["code"]


@guard
def last_attempt(ctx, event):
    return ctx["failures"] + 1 >= ctx["max_failures"]


@action
def count_failure(ctx, event):
    return ctx | {"failures": ctx["failures"] + 1}, []


@action
def reset_failures(ctx, event):
    return ctx | {"failures": 0}, []


@action
def bolt_out(ctx, event):
    return ctx, [Effect.call("lock", {"bolt": "out"})]


@action
def bolt_in(ctx, event):
    return ctx, [Effect.call("lock", {"bolt": "in"})]


@action
def beep_ok(ctx, event):
    return ctx, [Effect.call("lock", {"beep": "ok"})]


@action
def beep_error(ctx, event):
    return ctx, [Effect.call("lock", {"beep": "error"})]


@action
def alert_lockout(ctx, event):
    return ctx, [Effect.call("lock", {"beep": "alarm"}), Effect.notify("smart_lock.lockout", {"failures": ctx["failures"]})]
