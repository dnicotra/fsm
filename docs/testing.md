# Testing

Machines are easy to test because their logic is a pure function. This page
covers four levels, from fastest to most complete, and the tools that check
machines and data outside tests.

- [Unit tests on the step function](#unit-tests-on-the-step-function)
- [Integration tests on a fake clock](#integration-tests-on-a-fake-clock)
- [Stories with simulated hardware](#stories-with-simulated-hardware)
- [Property tests](#property-tests)
- [The linter](#the-linter)
- [The replay check](#replay-check)
- [The repository's own tests](#the-repositorys-own-tests)

## Unit tests on the step function

No server, no event loop, no database: load the definition and call `start`
and `step`.

```python
from fsm.core import Event, start, step
from fsm.modules import load_machine

thermostat = load_machine("examples/machines/thermostat/thermostat.yaml").definition


def running(context=None):
    state = start(thermostat, Event("fsm.start", instance_id="t"), context).state
    return step(thermostat, state, Event("turn_on", instance_id="t")).state


def test_heats_below_the_band():
    result = step(thermostat, running(), Event("reading", {"celsius": 19.4}, "t"))
    assert "heating" in result.state.configuration
    assert {"channel": "heater", "on": True} in [e.payload for e in result.effects if e.kind == "call_adapter"]


def test_holds_inside_the_band():
    result = step(thermostat, running(), Event("reading", {"celsius": 19.6}, "t"))
    assert "idle" in result.state.configuration


def test_missing_reading_is_refused():
    result = step(thermostat, running(), Event("reading", {}, "t"))
    assert (result.status, result.reason) == ("rejected", "hook_error")
```

What to assert on:

| | |
| --- | --- |
| `result.status`, `result.reason` | committed, or why not |
| `result.state.configuration` | the active states (leaves and ancestors) |
| `result.state.context` | the data |
| `result.effects` | what the server will do: `kind`, `payload`, `topic`, `event`… |
| `result.state.timers` | running timers, with `due_at` |
| `result.microsteps` | every transition taken, and the states exited and entered |

**Timers in unit tests.** Fire a timer by sending its event with its
`timer_id`, at its `due_at`:

```python
(timer,) = state.timers
fired = step(lock, state, Event(timer.event, instance_id="door", ts=timer.due_at, timer_id=timer.timer_id))
```

Sending it after the state was left gives `ignored` with `stale_timer`, which
is worth a test of its own when a timer guards something important.

**Machines built in Python** work the same way (`build_definition`, see the
[Python API](python-api.md#building-a-definition-in-python)), which is handy
for testing a hook in isolation.

## Integration tests on a fake clock

To test timers firing, effects being delivered, and instances talking to each
other, run a real `Runtime` with in-memory adapters and a `FakeClock`. Time
only moves when you move it, so 48 hours pass instantly:

```python
import asyncio
from fsm.adapters import FakeClock
from fsm.modules import Registry
from fsm.runtime import Runtime


class RecordingAdapter:
    def __init__(self):
        self.calls = []

    async def call(self, payload, *, instance_id, idempotency_key):
        self.calls.append(payload)


async def scenario():
    registry = Registry(["machines"])
    registry.reload()
    clock = FakeClock()
    email = RecordingAdapter()
    async with Runtime(registry, clock=clock, adapters={"email": email}) as runtime:
        await runtime.create("order", instance_id="o-1", context={"id": "o-1", "items": ["book"]})
        await runtime.send("o-1", "submit", wait=True)

        await clock.advance(47 * 3600)
        await runtime.settle()
        assert "submitted" in (await runtime.get("o-1")).configuration

        await clock.advance(2 * 3600)
        await runtime.settle()
        assert (await runtime.get("o-1")).configuration == {"expired"}


asyncio.run(scenario())
```

- `await runtime.send(..., wait=True)` returns once the event is committed or
  refused.
- `await runtime.settle()` waits until nothing is queued, no outbox item is
  due, no timer is due, and every adapter that defines `idle()` reports idle.
- Advance the clock in steps no longer than the gaps you care about: a timer
  fires at the moment the clock passes its due time, and timers it starts run
  from then.
- `runtime.subscribe()` collects notifications to assert on.
- Swap in `SqliteEventStore(tmp_path / "fsm.db")` to run the same test against
  SQLite; restart by opening a second `Runtime` on the same stores.

## Stories with simulated hardware

The examples go one step further: simulated devices ([`examples/devices`](../examples/devices/__init__.py))
act like the hardware, turning commands into delayed events (a motor reaches
its limit switch 12 seconds later), and a small harness,
[`examples/story.py`](../examples/story.py), moves the fake clock from one
deadline to the next:

```python
from examples.devices import GarageDoorHardware
from examples.story import Story


async def test_obstruction_reverses_the_door():
    hw = GarageDoorHardware("garage-1", travel_seconds=12)
    async with Story({"garage": hw}, say=print) as s:
        await s.runtime.create("garage_door", instance_id="garage-1")
        await hw.press_button()
        await s.wait(12)                       # fully open
        await hw.press_button()
        await s.wait(6)                        # half way down
        await hw.break_beam()
        await s.settle()
        assert await s.states("garage-1") == ["opening", "lit"]
        assert hw.motor == "up"
```

A device is an effect adapter with `start(runtime)` (to send events back) and
`idle()` (so `settle` waits for its pending work). Subclass
[`Device`](../examples/devices/base.py) to get `emit`, `later`, `every` and
idempotency-key deduplication for free.

## Property tests

[Hypothesis](https://hypothesis.readthedocs.io) generates random event
sequences and checks invariants after every step. The repository's suite
([`tests/property/test_properties.py`](../tests/property/test_properties.py))
does this for the order machine, for randomly generated statecharts, and for
every example machine, checking that:

- the configuration stays valid (parents active, one child per compound state,
  every region of a parallel state);
- the context matches its schema;
- no non-final configuration is stuck without any event to handle;
- every running timer belongs to an active state;
- a refused event changes nothing, and a committed one adds one revision;
- the step is deterministic and never mutates its input;
- replaying the committed events from the start gives the same state.

Point it at your own machine:

```python
from hypothesis import given, settings, strategies as st
from fsm.modules import load_machine
from tests.property.test_properties import run_sequence, replay

lock = load_machine("examples/machines/smart_lock/smart_lock.yaml").definition
events = st.sampled_from(["code_entered", "lock", "door_opened", "door_closed"])
payloads = st.fixed_dictionaries({}, optional={"code": st.sampled_from(["1234", "0000"])})
actions = st.lists(st.one_of(st.tuples(st.just("event"), events, payloads),
                             st.tuples(st.just("timer"), st.integers(0, 3))), max_size=40)


@settings(max_examples=300, deadline=None)
@given(actions)
def test_smart_lock_invariants(sequence):
    state, committed = run_sequence(lock, None, sequence)
    assert replay(lock, committed) == state
```

The random-statechart test is what found that a non-final state with no way
out passed validation; such dead ends are now refused at load time.

## The linter

```console
$ fsm-lint machines examples/machines
ok    order v4  machines/order/order.yaml
ok    smart_lock v1  examples/machines/smart_lock/smart_lock.yaml
...
```

`fsm-lint` (or `python -m fsm.modules`) runs every load-time check on spec
files, module folders or machines directories, and also reports the same
version defined twice. It exits 1 on any problem: run it in CI. The checks are
listed in the [spec reference](spec-reference.md#validation).

## Replay check

```console
$ fsm-check --config fsm.toml
checked 1342 instances, 0 problems
```

`fsm-check` opens a SQLite database (from `--database` or the config file),
replays every instance's log with the loaded machines, and compares the
result with the stored snapshot. A problem means a hook is not deterministic,
a hooks file changed without a version bump, or a version the log needs is not
loaded. Run it against a copy of production data before deploying new hooks.
Pass instance ids to check only those.

## The repository's own tests

```console
$ pytest                       # everything, about 10 seconds
$ pytest tests/core            # the engine alone
$ pytest -k thermostat
```

| Folder | Covers |
| --- | --- |
| `tests/core` | definitions, the step engine, effects, migrations of state |
| `tests/modules` | spec models, loader, validation, registry, fsm-lint |
| `tests/adapters` | the store contract (memory and SQLite), bus, clocks |
| `tests/runtime` | the runtime end to end, every test on both stores; migrations; observability; replay check |
| `tests/api` | every HTTP endpoint and the WebSocket |
| `tests/property` | Hypothesis invariants |
| `tests/examples` | the hardware examples' stories and invariants |
| `tests/test_docs.py` | the documentation's code and links |

`async def` tests run without a plugin (see `tests/conftest.py`).
