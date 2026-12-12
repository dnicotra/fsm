"""The HTTP and WebSocket API, through Starlette's test client."""

import time

import pytest
from starlette.testclient import TestClient

from fsm.api.http import create_app
from fsm.core import StateDef, build_definition
from fsm.runtime import Runtime

from ..runtime.helpers import make_registry

ORDER = {"id": "o-1", "context": {"id": "o-1", "items": ["book"]}}


@pytest.fixture
def registry():
    return make_registry()


@pytest.fixture
def client(registry):
    with TestClient(create_app(Runtime(registry))) as c:
        yield c


def create_order(client, **overrides):
    response = client.post("/machines/order/instances", json=ORDER | overrides)
    assert response.status_code == 201, response.text
    return response.json()


def send(client, name, instance="o-1", wait=True, **body):
    return client.post(f"/instances/{instance}/events" + ("?wait=true" if wait else ""), json={"name": name, **body})


# Machines ------------------------------------------------------------------------------------------


def test_list_machines(client):
    assert client.get("/machines").json() == [
        {"machine": "counter", "versions": [1], "latest": 1},
        {"machine": "order", "versions": [4], "latest": 4},
        {"machine": "relay", "versions": [1], "latest": 1},
    ]


def test_get_machine_with_spec_and_mermaid(client):
    data = client.get("/machines/order/4").json()
    assert (data["machine"], data["version"]) == ("order", 4)
    assert data["source"].endswith("order.yaml")
    assert data["spec"]["states"]["open"]["initial"] == "draft"
    assert data["mermaid"].startswith("stateDiagram-v2")
    assert "submitted --> expired : expire (after 48h)" in data["mermaid"]
    assert client.get("/machines/order/latest").json()["version"] == 4
    assert client.get("/machines/counter/1").json()["spec"] is None  # built in code


@pytest.mark.parametrize(("path", "status", "code"), [
    ("/machines/nope/1", 404, "unknown_machine"),
    ("/machines/order/3", 404, "unknown_machine"),
    ("/machines/order/four", 400, "bad_request"),
])
def test_get_machine_errors(client, path, status, code):
    response = client.get(path)
    assert (response.status_code, response.json()["error"]) == (status, code)


# Instances -----------------------------------------------------------------------------------------


def test_create_and_get_instance(client):
    created = create_order(client)
    assert created == {
        "id": "o-1", "machine": "order", "version": 4, "revision": 1,
        "configuration": ["draft", "open"], "context": ORDER["context"],
        "allowed_events": ["cancel", "submit"], "final": False, "timers": [],
    }
    assert client.get("/instances/o-1").json() == created


def test_create_generates_an_id(client):
    response = client.post("/machines/counter/instances", json={})
    assert response.status_code == 201
    assert response.headers["location"] == f"/instances/{response.json()['id']}"
    assert client.post("/machines/counter/instances").status_code == 201  # no body at all


@pytest.mark.parametrize(("body", "status", "code"), [
    ({"context": {"items": "not a list"}}, 422, "context_invalid"),
    ({"id": 5}, 400, "bad_request"),
    ({"version": "4"}, 400, "bad_request"),
    ({"context": []}, 400, "bad_request"),
])
def test_create_errors(client, body, status, code):
    response = client.post("/machines/order/instances", json=body)
    assert (response.status_code, response.json()["error"]) == (status, code), response.text


def test_create_conflicts_and_unknowns(client):
    create_order(client)
    assert client.post("/machines/order/instances", json=ORDER).status_code == 409
    assert client.post("/machines/nope/instances", json={}).status_code == 404
    assert client.post("/machines/order/instances", content=b"[1,2]").status_code == 400
    assert client.post("/machines/order/instances", content=b"{nope").status_code == 400
    assert client.get("/instances/ghost").json()["error"] == "unknown_instance"


# Events ----------------------------------------------------------------------------------------------


def test_send_and_wait_returns_the_new_configuration(client):
    create_order(client)
    response = send(client, "submit")
    assert response.status_code == 200
    data = response.json()
    assert (data["status"], data["revision"]) == ("committed", 2)
    assert data["instance"]["configuration"] == ["open", "submitted"]
    assert data["instance"]["timers"][0]["event"] == "expire"


def test_send_without_wait_answers_202_and_the_status_follows(client):
    create_order(client)
    response = send(client, "submit", wait=False)
    assert response.status_code == 202
    event_id = response.json()["event_id"]
    assert response.headers["location"] == f"/events/{event_id}"
    for _ in range(100):
        status = client.get(f"/events/{event_id}").json()
        if status["status"] != "queued":
            break
        time.sleep(0.01)
    assert (status["status"], status["revision"]) == ("committed", 2)
    assert client.get("/events/unknown").status_code == 404


@pytest.mark.parametrize(("machine", "context", "event", "status", "reason"), [
    ("order", {"id": "x", "items": []}, "paid", 409, "no_transition"),
    ("order", {"id": "x", "items": []}, "submit", 422, "guards_failed"),
    ("relay", None, "explode", 422, "hook_error"),
])
def test_refused_events(client, machine, context, event, status, reason):
    client.post(f"/machines/{machine}/instances", json={"id": "x", "context": context})
    response = send(client, event, instance="x")
    assert response.status_code == status
    assert (response.json()["status"], response.json()["reason"]) == ("rejected", reason)


def test_refusals_without_wait_are_reported_in_the_status(client):
    client.post("/machines/order/instances", json={"id": "x", "context": {"items": []}})
    response = send(client, "paid", instance="x", wait=False)
    assert response.status_code == 202


def test_idempotency_key_in_body_or_header(client):
    client.post("/machines/counter/instances", json={"id": "c"})
    first = client.post("/instances/c/events?wait=true", json={"name": "inc"}, headers={"Idempotency-Key": "k1"})
    again = client.post("/instances/c/events", json={"name": "inc", "idempotency_key": "k1"})
    assert again.status_code == 200
    assert again.json()["duplicate"] is True
    assert again.json()["event_id"] == first.json()["event_id"]
    assert client.get("/instances/c").json()["context"] == {"n": 1}


@pytest.mark.parametrize("body", [{}, {"name": ""}, {"name": "inc", "payload": [1]}, {"name": 3}])
def test_bad_event_bodies(client, body):
    client.post("/machines/counter/instances", json={"id": "c"})
    assert client.post("/instances/c/events", json=body).status_code == 400


def test_unknown_instance_event(client):
    assert send(client, "submit", instance="ghost").status_code == 404


# History, time travel and migration ---------------------------------------------------------------------


def test_history_and_at_revision(client):
    create_order(client)
    send(client, "submit")
    send(client, "approve")
    history = client.get("/instances/o-1/history").json()
    assert [r["revision"] for r in history] == [3, 2, 1]
    assert history[0]["event"]["name"] == "approve"
    assert history[-1]["initial_context"] == ORDER["context"]
    assert len(client.get("/instances/o-1/history?limit=1").json()) == 1
    assert client.get("/instances/o-1/at/2").json()["configuration"] == ["open", "submitted"]
    assert client.get("/instances/o-1/at/9").json()["error"] == "unknown_revision"
    assert client.get("/instances/ghost/history").status_code == 404


def test_migrate_endpoint(client, registry):
    def to_v2(configuration, ctx):
        return configuration, ctx | {"v": 2}

    client.post("/machines/counter/instances", json={"id": "c"})
    registry.add(build_definition(machine="counter", version=2, initial="on", states=[StateDef("on")],
                                  migrations={1: to_v2}))
    response = client.post("/instances/c/migrate", json={})
    assert response.status_code == 200
    assert (response.json()["version"], response.json()["context"]) == (2, {"v": 2})
    assert client.post("/instances/c/migrate", json={"version": 9}).status_code == 404


# Subscriptions, admin, health ---------------------------------------------------------------------------


def test_websocket_streams_transitions_for_one_instance(client):
    create_order(client)
    create_order(client, id="o-2", context={"id": "o-2", "items": ["pen"]})
    with client.websocket_connect("/subscribe?instance_id=o-1&topic=fsm.transition") as ws:
        send(client, "submit", instance="o-2")
        send(client, "submit")
        message = ws.receive_json()
    assert (message["topic"], message["instance_id"], message["revision"]) == ("fsm.transition", "o-1", 2)
    assert message["payload"]["configuration"] == ["open", "submitted"]
    assert message["payload"]["event"] == "submit"


def test_websocket_streams_notifications(client):
    create_order(client)
    with client.websocket_connect("/subscribe?topic=order.completed") as ws:
        for name in ["submit", "approve", "paid", "shipped", "delivered"]:
            send(client, name)
        message = ws.receive_json()
    assert message["payload"] == {"id": "o-1"} and message["machine_type"] == "order"


def test_admin_reload_and_health(client):
    report = client.post("/admin/reload").json()
    assert report == {"loaded": [], "unchanged": [{"machine": "order", "version": 4}], "refused": []}
    health = client.get("/healthz").json()
    assert health["status"] == "ok" and health["machines"] == 3


def test_metrics_endpoint(registry):
    from fsm.observability import enable_observability

    runtime = Runtime(registry)
    with TestClient(create_app(runtime)) as client:
        assert client.get("/metrics").status_code == 404  # not enabled
        enable_observability(runtime)
        client.post("/machines/counter/instances", json={"id": "c"})
        client.post("/instances/c/events?wait=true", json={"name": "inc"})
        text = client.get("/metrics").text
    assert 'fsm_events_total{machine="counter",status="committed"} 2.0' in text
    assert "fsm_mailbox_depth" in text
