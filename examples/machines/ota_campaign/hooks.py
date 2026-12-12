"""Hooks for a firmware rollout campaign. Devices are other instances, reached with Effect.send."""

from fsm import Effect, action, guard


@action
def configure(ctx, event):
    return ctx | {"firmware": event.payload["firmware"], "url": event.payload["url"]}, []


@action
def add_devices(ctx, event):
    devices = list(dict.fromkeys([*ctx["devices"], *event.payload["devices"]]))
    return ctx | {"devices": devices}, []


@guard
def ready_to_launch(ctx, event):
    return bool(ctx["devices"] and ctx["firmware"] and ctx["url"])


@action
def send_updates(ctx, event):
    update = {"firmware": ctx["firmware"], "url": ctx["url"], "campaign": event.instance_id}
    return ctx | {"pending": list(ctx["devices"])}, [Effect.send(d, "update", update) for d in ctx["devices"]]


def reporter(event):
    return event.payload["device"]


@guard
def last_report(ctx, event):
    return ctx["pending"] == [reporter(event)]


@guard
def last_report_all_good(ctx, event):
    return ctx["pending"] == [reporter(event)] and not ctx["failed"]


@guard
def too_many_failures(ctx, event):
    if reporter(event) not in ctx["pending"]:
        return False
    return (len(ctx["failed"]) + 1) / len(ctx["devices"]) > ctx["max_failure_ratio"]


def settle(ctx, event, outcome):
    device = reporter(event)
    if device not in ctx["pending"]:
        return ctx  # a late or repeated report changes nothing
    return ctx | {"pending": [d for d in ctx["pending"] if d != device], outcome: [*ctx[outcome], device]}


@action
def record_success(ctx, event):
    return settle(ctx, event, "updated"), []


@action
def record_failure(ctx, event):
    return settle(ctx, event, "failed"), []


@action
def summarise(ctx, event):
    summary = {"firmware": ctx["firmware"], "updated": ctx["updated"], "failed": ctx["failed"],
               "pending": ctx["pending"]}
    return ctx, [Effect.notify("ota.campaign_finished", summary)]
