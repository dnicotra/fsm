"""Moving live instances to newer machine versions."""

import pytest

from fsm.core import StateDef, TransitionDef, build_definition
from fsm.modules import Registry, UnknownMachine
from fsm.runtime import MigrationError

from .helpers import HOUR, Harness

S = StateDef
T = TransitionDef


def lamp(version, states, migrations=None):
    return build_definition(machine="lamp", version=version, initial=states[0].name, states=states,
                            migrations=migrations)


def rename(mapping):
    def migrate(configuration, ctx):
        return {mapping.get(s, s) for s in configuration}, ctx | {"migrated": True}

    return migrate


V1 = lamp(1, [S("off", on={"flip": "on"}), S("on", on={"flip": "off"})])
# v2 renames the states and adds a timer to 'lit'.
V2 = lamp(2, [S("dark", on={"flip": "lit"}), S("lit", after={"1h": "flip"}, on={"flip": "dark"})],
          migrations={1: rename({"off": "dark", "on": "lit"})})
# v3 nests the states under 'powered'; it only knows how to come from v2.
V3 = lamp(3, [S("powered", initial="dark", states=[
    S("dark", on={"flip": "lit"}), S("lit", after={"1h": "flip"}, on={"flip": "dark"})])],
    migrations={2: lambda configuration, ctx: (configuration, ctx | {"v3": True})})


def registry(*definitions) -> Registry:
    reg = Registry(entry_point_group=None)
    for d in definitions:
        reg.add(d)
    return reg


async def test_migrate_to_the_next_version():
    h = Harness()
    reg = registry(V1)
    async with h.runtime(registry=reg) as rt:
        await rt.create("lamp", instance_id="l")
        await rt.send("l", "flip", wait=True)
        reg.add(V2)
        view = await rt.migrate("l")
        assert (view.machine_version, view.configuration, view.revision) == (2, {"lit"}, 3)
        assert view.context == {"migrated": True}
        await rt.settle()
        (timer,) = await h.timer_store.all()  # entering 'lit' by migration starts its timer
        assert timer.state == "lit"
        await h.clock.advance(HOUR)
        await rt.settle()
        assert (await rt.get("l")).configuration == {"dark"}
        record = (await rt.history("l"))[1]
        assert record.event.name == "fsm.migrate" and record.migration.from_version == 1


async def test_migration_chains_through_versions():
    reg = registry(V1, V2, V3)
    async with Harness().runtime(registry=reg) as rt:
        await rt.create("lamp", instance_id="l", version=1)
        view = await rt.migrate("l", 3)
        assert (view.machine_version, view.configuration) == (3, {"powered", "dark"})
        assert view.context == {"migrated": True, "v3": True}


async def test_new_instances_use_the_latest_version_and_old_ones_stay_pinned():
    reg = registry(V1)
    async with Harness().runtime(registry=reg) as rt:
        await rt.create("lamp", instance_id="old")
        reg.add(V2)
        await rt.create("lamp", instance_id="new")
        assert (await rt.get("old")).machine_version == 1
        assert (await rt.get("new")).machine_version == 2
        await rt.send("old", "flip", wait=True)
        assert (await rt.get("old")).configuration == {"on"}  # still v1's state names


async def test_migrated_instances_replay_after_a_restart():
    h = Harness()
    reg = registry(V1, V2)
    async with h.runtime(registry=reg) as rt:
        await rt.create("lamp", instance_id="l", version=1)
        await rt.migrate("l", 2)
        await rt.send("l", "flip", wait=True)
        live = await rt.get("l")
    await h.store.drop_snapshots()
    async with h.runtime(registry=reg) as rt:
        assert await rt.get("l") == live
        then = await rt.at_revision("l", 2)
        assert (then.machine_version, then.configuration) == (2, {"dark"})


async def test_migration_errors():
    def broken(configuration, ctx):
        raise RuntimeError("bad hook")

    reg = registry(V1, lamp(2, [S("x")], migrations={1: broken}))
    async with Harness().runtime(registry=reg) as rt:
        await rt.create("lamp", instance_id="l", version=1)
        with pytest.raises(MigrationError) as info:
            await rt.migrate("l", 2)
        assert info.value.reason == "hook_error" and "bad hook" in info.value.detail
        with pytest.raises(UnknownMachine):
            await rt.migrate("l", 7)
        assert (await rt.get("l")).machine_version == 1
        # Asking for the current version changes nothing.
        assert (await rt.migrate("l", 1)).revision == 1


async def test_no_path_and_impossible_states():
    no_hooks = lamp(2, [S("x")])
    reg = registry(V1, no_hooks)
    async with Harness().runtime(registry=reg) as rt:
        await rt.create("lamp", instance_id="l", version=1)
        with pytest.raises(MigrationError) as info:
            await rt.migrate("l", 2)
        assert info.value.reason == "no_migration_path"

    keeps_old_names = lamp(2, [S("dark"), S("lit")], migrations={1: lambda c, ctx: (c, ctx)})
    reg = registry(V1, keeps_old_names)
    async with Harness().runtime(registry=reg) as rt:
        await rt.create("lamp", instance_id="l", version=1)
        with pytest.raises(MigrationError) as info:
            await rt.migrate("l", 2)
        assert info.value.reason == "invalid_configuration" and "unknown state 'off'" in info.value.detail
