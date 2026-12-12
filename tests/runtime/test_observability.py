"""Metrics, tracing, structured logs and the replay check."""

import json
import logging

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client.parser import text_string_to_metric_families

from fsm.observability import JsonFormatter, enable_observability
from fsm.ports import Snapshot
from fsm.runtime.check import check_replay

from .helpers import HOUR, Harness, RecordingAdapter, make_registry

_EXPORTER = InMemorySpanExporter()


@pytest.fixture(scope="module", autouse=True)
def tracing():
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(_EXPORTER))
    trace.set_tracer_provider(provider)  # once per process; the runtime's tracer follows it
    yield


@pytest.fixture
def spans():
    _EXPORTER.clear()
    return _EXPORTER


def samples(text: bytes) -> dict[tuple[str, tuple], float]:
    out = {}
    for family in text_string_to_metric_families(text.decode()):
        for s in family.samples:
            out[(s.name, tuple(sorted(s.labels.items())))] = s.value
    return out


async def test_metrics_count_events_effects_and_lag():
    h = Harness(retry_initial=60.0)
    h.adapters["audit"] = RecordingAdapter(failures=1)
    async with h.runtime() as rt:
        metrics = enable_observability(rt)
        await rt.create("order", instance_id="o", context={"id": "o", "items": ["x"]})
        await rt.send("o", "submit", wait=True)
        await rt.send("o", "paid", wait=True)  # no transition here
        await rt.create("relay", instance_id="r")
        await rt.send("r", "audit", wait=True)
        await rt.settle()
        await h.clock.advance(HOUR + 48 * HOUR)  # the order's timer is overdue only until it fires
        await rt.settle()

        text, content_type = await metrics.render(rt)
        assert content_type.startswith("text/plain")
        m = samples(text)
        assert m[("fsm_events_total", (("machine", "order"), ("status", "committed")))] == 3  # create, submit, expire
        assert m[("fsm_events_total", (("machine", "order"), ("status", "rejected")))] == 1
        assert m[("fsm_events_rejected_total", (("machine", "order"), ("reason", "no_transition")))] == 1
        assert m[("fsm_effects_total", (("kind", "call_adapter"), ("result", "retry")))] == 1
        assert m[("fsm_effects_total", (("kind", "call_adapter"), ("result", "ok")))] == 1
        assert m[("fsm_effects_total", (("kind", "start_timer"), ("result", "ok")))] == 1
        assert m[("fsm_step_seconds_count", (("machine", "order"),))] == 4
        assert m[("fsm_active_actors", ())] == 2
        assert m[("fsm_timers_pending", ())] == 0
        assert m[("fsm_outbox_pending", ())] == 0
        assert m[("fsm_outbox_lag_seconds", ())] == 0
        assert m[("fsm_machines_loaded", ())] == 3


async def test_outbox_lag_grows_while_an_effect_keeps_failing():
    h = Harness(retry_initial=1000.0)
    h.adapters["audit"] = RecordingAdapter(failures=5)
    async with h.runtime() as rt:
        metrics = enable_observability(rt)
        await rt.create("relay", instance_id="r")
        await rt.send("r", "audit", wait=True)
        await rt.settle()
        await h.clock.advance(30)
        m = samples((await metrics.render(rt))[0])
        assert m[("fsm_outbox_lag_seconds", ())] == pytest.approx(30)
        assert m[("fsm_outbox_pending", ())] == 1


async def test_one_span_per_event_with_step_commit_and_linked_effects(spans):
    async with Harness().runtime() as rt:
        await rt.create("order", instance_id="o", context={"id": "o", "items": ["x"]})
        await rt.send("o", "submit", wait=True)
        await rt.send("o", "paid", wait=True)
        await rt.settle()
    finished = spans.get_finished_spans()
    by_name = {}
    for span in finished:
        by_name.setdefault(span.name, []).append(span)
    submit = by_name["fsm.event submit"][0]
    assert submit.attributes["fsm.status"] == "committed" and submit.attributes["fsm.revision"] == 2
    assert submit.attributes["fsm.machine"] == "order"
    children = [s for s in finished if s.parent is not None and s.parent.span_id == submit.context.span_id]
    assert sorted(s.name for s in children) == ["fsm.commit", "fsm.step"]
    paid = by_name["fsm.event paid"][0]
    assert (paid.attributes["fsm.status"], paid.attributes["fsm.reason"]) == ("rejected", "no_transition")
    timer_effect = next(s for s in by_name["fsm.effect start_timer"])
    assert timer_effect.links[0].context.span_id == submit.context.span_id


def test_json_log_lines_carry_the_instance_tags():
    record = logging.LogRecord("fsm.runtime.actor", logging.INFO, __file__, 1, "event %s %s", ("paid", "rejected"),
                               None)
    record.instance_id, record.machine_type, record.event, record.revision = "o", "order", "paid", 3
    line = json.loads(JsonFormatter().format(record))
    assert line["message"] == "event paid rejected"
    assert (line["instance_id"], line["machine_type"], line["event"], line["revision"]) == ("o", "order", "paid", 3)
    assert line["level"] == "info" and line["ts"].endswith("Z")


async def test_runtime_logs_refused_events_with_tags(caplog):
    caplog.set_level(logging.INFO, logger="fsm")
    async with Harness().runtime() as rt:
        await rt.create("counter", instance_id="c")
        await rt.send("c", "nope", wait=True)
    (refused,) = [r for r in caplog.records if getattr(r, "status", None) == "rejected"]
    assert (refused.instance_id, refused.machine_type, refused.event, refused.reason) == (
        "c", "counter", "nope", "no_transition")


# Replay check -------------------------------------------------------------------------------------------


async def test_replay_check_passes_on_healthy_data():
    h = Harness(snapshot_every=2)
    async with h.runtime() as rt:
        await rt.create("order", instance_id="o", context={"id": "o", "items": ["x"]})
        for name in ["submit", "approve", "paid"]:
            await rt.send("o", name, wait=True)
        await rt.create("counter", instance_id="c")
    report = await check_replay(h.store, make_registry())
    assert (report.checked, report.problems) == (2, [])


async def test_replay_check_finds_a_snapshot_that_disagrees():
    h = Harness()
    async with h.runtime() as rt:
        await rt.create("counter", instance_id="c")
        await rt.send("c", "inc", wait=True)
    await h.store.drop_snapshots()
    await h.store.save_snapshot(Snapshot("c", "counter", 1, 2, frozenset({"on"}), {"n": 99}))
    report = await check_replay(h.store, make_registry())
    assert report.problems == [("c", "snapshot at revision 2 differs from replay in: context")]


async def test_replay_check_finds_a_log_whose_machine_is_gone():
    h = Harness()
    async with h.runtime() as rt:
        await rt.create("counter", instance_id="c")
    from fsm.modules import Registry

    report = await check_replay(h.store, Registry(entry_point_group=None))
    assert len(report.problems) == 1 and "does not replay" in report.problems[0][1]
