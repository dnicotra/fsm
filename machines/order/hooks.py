from fsm import guard, action, Effect

@guard
def has_items(ctx, event) -> bool:
    return len(ctx.get("items", [])) > 0

@action
def stamp_submitted(ctx, event):
    return ctx | {"submitted_at": event.ts}, []

@action
def notify_customer(ctx, event):
    return ctx, [Effect.notify("order.completed", {"id": ctx["id"]})]
