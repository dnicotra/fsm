"""Hooks for an over-the-air updating device. The device itself is the `device` effect adapter."""

from fsm import Effect, action, guard


def version(text):
    return tuple(int(part) for part in text.split("."))


def command(ctx, event, cmd, **args):
    return Effect.call("device", {"device": event.instance_id, "cmd": cmd, **args})


@guard
def newer_firmware(ctx, event):
    return version(event.payload["firmware"]) > version(ctx["firmware"])


@action
def accept_update(ctx, event):
    p = event.payload
    return ctx | {"target": p["firmware"], "url": p["url"], "campaign": p.get("campaign"), "attempts": 0}, []


@action
def start_download(ctx, event):
    return ctx, [command(ctx, event, "download", url=ctx["url"])]


@action
def count_attempt(ctx, event):
    return ctx | {"attempts": ctx["attempts"] + 1}, []


@guard
def attempts_left(ctx, event):
    return ctx["attempts"] < ctx["max_attempts"]


@action
def verify_image(ctx, event):
    return ctx, [command(ctx, event, "verify")]


@action
def install_image(ctx, event):
    return ctx, [command(ctx, event, "install")]


@action
def reboot(ctx, event):
    return ctx, [command(ctx, event, "reboot")]


@guard
def booted_target(ctx, event):
    return event.payload.get("firmware") == ctx["target"]


@action
def roll_back(ctx, event):
    return ctx, [command(ctx, event, "rollback")]


@action
def commit_firmware(ctx, event):
    return ctx | {"firmware": ctx["target"]}, []


def report(ctx, event, outcome):
    if not ctx.get("campaign"):
        return []
    return [Effect.send(ctx["campaign"], outcome, {"device": event.instance_id, "firmware": ctx["firmware"]})]


@action
def report_success(ctx, event):
    ctx = ctx | {"firmware": ctx["target"]}
    return ctx, report(ctx, event, "device_updated")


@action
def report_failure(ctx, event):
    return ctx, report(ctx, event, "device_failed")
