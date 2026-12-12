import pytest

from fsm import Effect as PublicEffect
from fsm.core import CallAdapter, CancelTimer, Effect, Notify, SendEvent, StartTimer


def test_hook_constructors_build_the_right_effects():
    assert Effect.send("order-2", "paid", {"amount": 3}) == SendEvent("order-2", "paid", {"amount": 3})
    assert Effect.notify("order.completed", {"id": "o"}) == Notify("order.completed", {"id": "o"})
    assert Effect.call("email", {"to": "x"}) == CallAdapter("email", {"to": "x"})
    assert Effect.notify("t").payload == {}


def test_constructors_copy_the_payload():
    payload = {"a": 1}
    effect = Effect.notify("t", payload)
    payload["a"] = 2
    assert effect.payload == {"a": 1}


def test_fsm_package_exports_the_same_effect_class():
    assert PublicEffect is Effect


@pytest.mark.parametrize(
    "effect",
    [
        SendEvent("i", "e", {"x": [1, 2]}),
        StartTimer("t1", "i", "expire", 123.5, "submitted"),
        CancelTimer("t1", "i"),
        Notify("topic", {"k": "v"}),
        CallAdapter("http", {"url": "u"}),
    ],
)
def test_effects_round_trip_through_dicts(effect):
    data = effect.to_dict()
    assert data["kind"] == effect.kind
    assert Effect.from_dict(data) == effect


def test_effect_kinds_are_distinct():
    kinds = [SendEvent.kind, StartTimer.kind, CancelTimer.kind, Notify.kind, CallAdapter.kind]
    assert len(set(kinds)) == len(kinds)


def test_from_dict_rejects_unknown_kind():
    with pytest.raises(ValueError, match="unknown effect kind"):
        Effect.from_dict({"kind": "launch_rocket"})


def test_effects_are_immutable():
    effect = Notify("t", {})
    with pytest.raises(AttributeError):
        effect.topic = "other"  # type: ignore[misc]
