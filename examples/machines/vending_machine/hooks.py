"""Hooks for the vending machine. Amounts are integer cents.

Effect adapters: `display` shows text, `dispenser` drops a product, `hopper` pays out coins.
"""

from fsm import Effect, action, guard


def show(text):
    return Effect.call("display", {"text": text})


def money(cents):
    return f"{cents // 100}.{cents % 100:02d}"


@action
def show_welcome(ctx, event):
    return ctx, [show("Insert coins")]


@action
def show_credit(ctx, event):
    return ctx, [show(f"Credit {money(ctx['credit'])}")]


@action
def show_out_of_order(ctx, event):
    return ctx, [show("Out of order")]


@action
def show_service(ctx, event):
    return ctx, [show("Service mode")]


@action
def add_credit(ctx, event):
    return ctx | {"credit": ctx["credit"] + int(event.payload["cents"])}, []


@guard
def can_buy(ctx, event):
    code = event.payload.get("code")
    return (
        code in ctx["prices"]
        and ctx["stock"].get(code, 0) > 0
        and ctx["credit"] >= ctx["prices"][code]
    )


@action
def explain_refusal(ctx, event):
    code = event.payload.get("code")
    if code not in ctx["prices"]:
        text = f"No product {code}"
    elif ctx["stock"].get(code, 0) == 0:
        text = f"{code} sold out"
    else:
        text = f"{code} costs {money(ctx['prices'][code])}"
    return ctx, [show(text)]


@action
def charge(ctx, event):
    code = event.payload["code"]
    return ctx | {"credit": ctx["credit"] - ctx["prices"][code], "selected": code}, []


@action
def drop_product(ctx, event):
    return ctx, [Effect.call("dispenser", {"code": ctx["selected"]}), show(f"Dispensing {ctx['selected']}")]


@action
def take_stock(ctx, event):
    code = ctx["selected"]
    return ctx | {"stock": ctx["stock"] | {code: ctx["stock"][code] - 1}}, []


@action
def return_change(ctx, event):
    effects = [Effect.call("hopper", {"cents": ctx["credit"]})] if ctx["credit"] else []
    return ctx | {"credit": 0, "selected": None}, effects


@action
def refund(ctx, event):
    return ctx | {"credit": 0}, [Effect.call("hopper", {"cents": ctx["credit"]})] if ctx["credit"] else []


@action
def refund_purchase(ctx, event):
    total = ctx["credit"] + ctx["prices"][ctx["selected"]]
    return ctx | {"credit": 0, "selected": None}, [Effect.call("hopper", {"cents": total})]


@action
def report_jam(ctx, event):
    return ctx, [Effect.notify("vending.jam", {"code": ctx["selected"]})]


@action
def restock(ctx, event):
    code, count = event.payload["code"], int(event.payload["count"])
    return ctx | {"stock": ctx["stock"] | {code: ctx["stock"].get(code, 0) + count}}, []


@action
def set_price(ctx, event):
    return ctx | {"prices": ctx["prices"] | {event.payload["code"]: int(event.payload["cents"])}}, []
