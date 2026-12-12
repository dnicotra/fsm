from dataclasses import replace

import pytest

from fsm.adapters import FakeClock
from fsm.config import Config, RuntimeConfig, build_runtime
from fsm.core import Microstep
from fsm.runtime import ReplayError, rebuild

from .helpers import MACHINES, Harness, make_registry


async def test_rebuild_replays_the_log_to_the_committed_state():
    h = Harness()
    async with h.runtime() as rt:
        await rt.create("order", instance_id="o", context={"id": "o", "items": ["x"]})
        for name in ["submit", "approve", "shipped"]:
            await rt.send("o", name, wait=True)
        live = await rt.get("o")
    records = [r async for r in h.store.read_log("o")]  # the whole log, not just after the snapshot
    definition, state = rebuild(make_registry(), None, records)
    assert (definition.type, definition.version) == ("order", 4)
    assert (state.configuration, state.context, state.revision) == (live.configuration, live.context, live.revision)


async def test_rebuild_detects_a_log_that_does_not_replay():
    h = Harness()
    async with h.runtime() as rt:
        await rt.create("counter", instance_id="c")
        await rt.send("c", "inc", wait=True)
    records = [r async for r in h.store.read_log("c")]  # the whole log, not just after the snapshot
    tampered = replace(records[1], microsteps=(Microstep("inc", (("on", "elsewhere"),), (), ()),))
    with pytest.raises(ReplayError, match="revision 2"):
        rebuild(make_registry(), None, [records[0], tampered])
    with pytest.raises(ReplayError, match="without a snapshot"):
        rebuild(make_registry(), None, records[1:])


def test_rebuild_of_nothing_is_none():
    assert rebuild(make_registry(), None, []) is None


# Config -------------------------------------------------------------------------------------------


def test_config_from_toml(tmp_path):
    path = tmp_path / "fsm.toml"
    path.write_text('machines = ["m1", "m2"]\nstore = "memory"\n\n[runtime]\nmailbox_size = 5\nsnapshot_every = 7\n')
    config = Config.from_toml(path)
    assert config.machines == ("m1", "m2")
    assert config.runtime == replace(RuntimeConfig(), mailbox_size=5, snapshot_every=7)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"stroe": "memory"}, "unknown settings: stroe"),
        ({"store": "oracle"}, "unknown store 'oracle'"),
        ({"runtime": {"mailbox": 3}}, "unknown runtime settings: mailbox"),
    ],
)
def test_config_rejects_unknown_settings(data, message):
    with pytest.raises(ValueError, match=message):
        Config.from_mapping(data)


async def test_build_runtime_loads_modules_on_start():
    clock = FakeClock()
    runtime = build_runtime(Config(machines=(str(MACHINES),)), clock=clock)
    async with runtime as rt:
        assert rt.reload_report.loaded == [("order", 4)]
        view = await rt.create("order", context={"id": "x"})
        assert view.configuration == {"open", "draft"}
