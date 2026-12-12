"""The hardware examples: their stories end as expected, and their machines hold the invariants."""

from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from examples import scenarios
from fsm.core import Event, start, step
from fsm.modules import find_spec_files, load_machine, validate_definition

from ..property.test_properties import replay, run_sequence

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "machines"


async def test_smart_lock_unlocks_auto_locks_and_locks_out():
    result = await scenarios.smart_lock(lambda line: None)
    assert result["states"] == ["locked"] and result["bolt"] == "out"
    assert result["beeps"] == ["ok", "error", "error", "alarm"]
    assert result["late"] == "no_transition" and result["failures"] == 0
    assert [n[1] for n in result["notifications"]] == ["smart_lock.lockout"]


async def test_traffic_light_serves_the_pedestrian_and_fails_safe():
    lines = []
    result = await scenarios.traffic_light(lines.append)
    assert result["walk_seen"]
    assert result["cycles"] == 2 and result["final"]
    assert [n[1] for n in result["notifications"]] == ["traffic_light.fault"]
    # Never two of red, yellow and green at once.
    lit = {"red": False, "yellow": False, "green": False}
    for _, pin, value in result["history"]:
        if pin in lit:
            lit[pin] = value
            assert sum(lit.values()) <= 1, result["history"]
    assert any("WALK is on" in line for line in lines)


async def test_thermostat_controls_heater_and_watchdog_trips():
    result = await scenarios.thermostat(lambda line: None)
    assert result["reached_idle"]
    assert result["final_states"] == ["standby"] and result["heater"] is False
    assert result["refused"] == "context_invalid"
    alarms = [n[2]["alarm"] for n in result["notifications"] if n[1] == "thermostat.alarm"]
    assert alarms == ["sensor_lost"]


async def test_garage_door_reverses_on_obstruction_and_detects_a_jam():
    result = await scenarios.garage_door(lambda line: None)
    assert result["reversals"] == 1 and result["cycles"] == 1
    assert result["states"] == ["fault", "dark"]
    assert result["motor_log"][-1][1] == "stop" and result["light"] is False
    assert [n[1] for n in result["notifications"]] == ["garage_door.fault"]


async def test_vending_machine_sells_gives_change_refunds_and_survives_a_jam():
    result = await scenarios.vending_machine(lambda line: None)
    assert result["delivered"] == ["A1", "B1"]  # the jammed A1 never dropped
    assert result["paid_out"] == 75 + 100 + 200  # change, walk-away refund, jam refund
    assert result["returned"] == [50]
    assert result["stock"] == {"A1": 4, "A2": 10, "B1": 1}
    assert result["states"] == ["idle"]
    assert "A2 sold out" in result["screen"]
    assert [n[2] for n in result["notifications"]] == [{"code": "A1"}]


async def test_ota_rollout_retries_rejects_and_rolls_back():
    result = await scenarios.ota_rollout(lambda line: None)
    assert result["campaign"] == ["finished_with_failures"]
    assert result["updated"] == ["d1", "d2"] and sorted(result["failed"]) == ["d3", "d4"]
    assert result["firmware"] == {"d1": "2.0.0", "d2": "2.0.0", "d3": "1.0.0", "d4": "1.0.0"}
    assert [c for d, c in result["commands"] if d == "d2"].count("download") == 3  # two failures, then success
    assert ("d4", "rollback") in result["commands"]


async def test_ota_rollout_halts_when_too_many_devices_fail():
    result = await scenarios.ota_rollout(lambda line: None, max_failure_ratio=0.25)
    assert result["campaign"] == ["halted"]
    assert len(result["failed"]) == 2


# Unit tests on the pure step function, as a machine author would write them --------------------------------


def test_thermostat_hysteresis_without_a_server():
    d = load_machine(EXAMPLES / "thermostat" / "thermostat.yaml").definition
    state = start(d, Event("fsm.start", instance_id="t"), None).state
    state = step(d, state, Event("turn_on", instance_id="t")).state

    def reading(celsius):
        return step(d, state, Event("reading", {"celsius": celsius}, "t"))

    assert "heating" in reading(19.4).state.configuration  # below 20 - 0.5
    assert "idle" in reading(19.6).state.configuration  # inside the band: stay put
    heating = reading(19.0).state
    result = step(d, heating, Event("reading", {"celsius": 20.5}, "t"))
    assert "idle" in result.state.configuration
    relay = [e.payload for e in result.effects if e.kind == "call_adapter"]
    assert relay == [{"channel": "heater", "on": False}] * 2  # exit of heating, entry of idle


def test_traffic_light_pedestrian_button_respects_minimum_green():
    d = load_machine(EXAMPLES / "traffic_light" / "traffic_light.yaml").definition
    state = start(d, Event("fsm.start", instance_id="x", ts=0.0), None).state
    timer = state.timers[0]
    state = step(d, state, Event("next", instance_id="x", ts=20.0, timer_id=timer.timer_id)).state
    early = step(d, state, Event("button", instance_id="x", ts=23.0))
    assert "green" in early.state.configuration and early.state.context["pedestrian_waiting"]
    late = step(d, state, Event("button", instance_id="x", ts=28.0))
    assert "yellow" in late.state.configuration


# Every example machine is valid and holds the invariants under random input -----------------------------------

EXAMPLE_DEFINITIONS = [load_machine(p).definition for p in find_spec_files(EXAMPLES)]


@pytest.mark.parametrize("definition", EXAMPLE_DEFINITIONS, ids=lambda d: d.type)
def test_example_machines_pass_validation(definition):
    assert validate_definition(definition) == []


payloads = st.fixed_dictionaries({}, optional={
    "celsius": st.floats(5, 30, allow_nan=False),
    "cents": st.sampled_from([5, 10, 50, 100, 200]),
    "code": st.sampled_from(["A1", "A2", "B1", "Z9"]),
    "count": st.integers(1, 5),
    "firmware": st.sampled_from(["0.9.0", "1.0.0", "2.0.0"]),
    "url": st.just("https://updates.example/fw/2.0.0.bin"),
    "device": st.sampled_from(["d1", "d2"]),
    "devices": st.just(["d1", "d2"]),
    "lamp": st.just("red"),
})


@pytest.mark.parametrize("definition", EXAMPLE_DEFINITIONS, ids=lambda d: d.type)
def test_example_machines_hold_invariants_under_random_events(definition):
    events = sorted({t.event for node in definition.states.values() for t in node.transitions
                     if not t.event.startswith("done.state.")})
    actions = st.lists(st.one_of(
        st.tuples(st.just("event"), st.sampled_from(events), payloads),
        st.tuples(st.just("timer"), st.integers(0, 3)),
    ), max_size=30)

    @settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    @given(actions)
    def check(sequence):
        state, committed = run_sequence(definition, None, sequence)
        assert state is not None
        assert replay_from_initial(definition, committed) == state

    check()


def replay_from_initial(definition, committed):
    return replay(definition, committed)
