"""Ownership leases, propagation, include/exclude and manual mode."""

from __future__ import annotations

import asyncio

import pytest
from statemachine import State

from statemachine_dist import (
    Child,
    Children,
    DistributedStateMachine,
    NotOwner,
    RemoteError,
    Setting,
    Tree,
    instance,
)
from statemachine_dist.testing import TreeFactory

from .helpers import eventually


class Unit(DistributedStateMachine, domain="U"):
    off = State(initial=True)
    on = State()
    bad = State()
    switch_on = off.to(on)
    switch_off = on.to(off)
    break_ = off.to(bad) | on.to(bad)
    fix = bad.to(off)
    level = Setting(float, default=0.0)


class Boss(DistributedStateMachine, domain="B"):
    idle = State(initial=True)
    active = State()
    alarm = State()
    a = Child("U::a")
    rest = Children("U::{b,c}")
    activate = idle.to(active)
    deactivate = active.to(idle)
    to_alarm = (idle.to(alarm) | active.to(alarm)).when(a.is_("bad") | rest.any("bad"))
    clear = alarm.to(idle)

    async def on_activate(self) -> None:
        await self.a.send("switch_on")
        await self.rest.send("switch_on")

    async def on_deactivate(self) -> None:
        await self.a.send("switch_off")
        await self.rest.send("switch_off")


MACHINES = [Boss, instance(Unit, name="a"), instance(Unit, name="b"), instance(Unit, name="c")]


async def make(tree_factory: TreeFactory, user: str = "alice", ttl: float = 10.0) -> Tree:
    return await tree_factory(*MACHINES, hb_interval=0.1, user=user, lease_ttl=ttl)


async def other_client(tree: Tree, user: str) -> Tree:
    """A second client on the same in-memory bus, as another user."""
    assert tree.bus is not None
    client = Tree(tree.bus.transport(), user=user, hb_interval=0.1, lease_ttl=tree.lease_ttl)
    await client.start()
    return client


async def test_unowned_machines_accept_anyone(tree_factory: TreeFactory) -> None:
    tree = await make(tree_factory)
    bob = await other_client(tree, "bob")
    try:
        unit = await bob.get("U::a")
        assert unit.owner is None
        assert await unit.send("switch_on") == "on"
    finally:
        await bob.close()


async def test_not_owner_is_rejected(tree_factory: TreeFactory) -> None:
    tree = await make(tree_factory)
    bob = await other_client(tree, "bob")
    try:
        await tree.take("U::a")
        a_alice, a_bob = await tree.get("U::a"), await bob.get("U::a")
        assert a_alice.owner == "alice"
        await eventually(lambda: a_bob.owner == "alice")
        with pytest.raises(NotOwner, match="owned by alice"):
            await a_bob.send("switch_on")
        with pytest.raises(NotOwner):
            await a_bob.params.level.set(3)
        with pytest.raises(NotOwner):
            await bob.take("U::a")
        assert await a_alice.send("switch_on") == "on"
        assert await a_alice.params.level.set(3) == 3.0
        await tree.release("U::a")
        await eventually(lambda: a_bob.owner is None)
        assert await a_bob.send("switch_off") == "off"
    finally:
        await bob.close()


async def test_ownership_propagates_to_children(tree_factory: TreeFactory) -> None:
    tree = await make(tree_factory)
    bob = await other_client(tree, "bob")
    try:
        await tree.take("B::Boss")
        for n in ("U::a", "U::b", "U::c"):
            h = await bob.get(n)
            await eventually(lambda h=h: h.owner == "alice")
            with pytest.raises(NotOwner):
                await h.send("switch_on")
        # the parent commands its children on alice's behalf
        boss = await tree.get("B::Boss")
        assert await boss.send("activate") == "active"
        assert (await tree.get("U::b")).state == "on"
        # bob cannot take a child that alice owns through its parent
        with pytest.raises(NotOwner):
            await bob.take("U::b")
        # ... unless he forces it (logged); then the parent can no longer command it
        await bob.take("U::b", force=True)
        b_seen_by_alice = await tree.get("U::b")
        await eventually(lambda: b_seen_by_alice.owner == "bob")
        with pytest.raises(RemoteError, match="1 of 2 children failed") as info:
            await boss.send("deactivate")  # the parent's callback raised an ExceptionGroup
        assert info.value.error_type == "ExceptionGroup"
    finally:
        await bob.close()


async def test_lease_expires_when_the_holder_crashes(tree_factory: TreeFactory) -> None:
    tree = await make(tree_factory, ttl=0.5)
    holder = await other_client(tree, "carol")
    await holder.take("U::c")
    c = await tree.get("U::c")
    await eventually(lambda: c.owner == "carol")
    await asyncio.sleep(0.8)  # renewed while carol is alive
    assert c.owner == "carol"
    with pytest.raises(NotOwner):
        await c.send("switch_on")
    # carol's process dies: no release, the renewals simply stop
    for h in holder.ownership._holders.values():
        h.stop()
    assert holder.transport is not None
    await holder.transport.close()
    await eventually(lambda: c.owner is None, timeout=2)
    assert await c.send("switch_on") == "on"
    await holder.close()


async def test_excluded_child_is_ignored_by_rules_and_commands(tree_factory: TreeFactory) -> None:
    tree = await make(tree_factory)
    boss = await tree.get("B::Boss")
    await tree.exclude("B::Boss", "U::b")
    await eventually(lambda: boss.excluded_children == ["U::b"])
    machine = tree.machine("B::Boss")
    assert machine.rest.excluded == ["U::b"]  # type: ignore[attr-defined]
    b = await tree.get("U::b")
    await b.send("break_")
    await tree.settle()
    assert boss.state == "idle"  # rules ignore the excluded child
    await b.send("fix")
    await boss.send("activate")
    assert b.state == "off"  # the parent's command skipped it
    assert (await tree.get("U::c")).state == "on"
    # excluded children leave the parent's ownership tree
    await tree.take("B::Boss")
    await eventually(lambda: b.owner is None and (boss.owner == tree.user))
    bob = await other_client(tree, "bob")
    try:
        assert await (await bob.get("U::b")).send("switch_on") == "on"
        with pytest.raises(NotOwner):
            await (await bob.get("U::c")).send("switch_off")
    finally:
        await bob.close()
    # include it again: rules see it, ownership flows down again
    await tree.include("B::Boss", "U::b")
    await eventually(lambda: b.owner == tree.user)
    await b.send("break_")
    await boss.wait_for("alarm")


async def test_manual_mode(tree_factory: TreeFactory) -> None:
    tree = await make(tree_factory)
    boss = await tree.get("B::Boss")
    a = await tree.get("U::a")
    await tree.set_manual("U::a", True)
    await eventually(lambda: a.manual)
    await boss.send("activate")
    assert a.state == "off"  # ignored its parent
    assert (await tree.get("U::b")).state == "on"
    assert await a.send("switch_on") == "on"  # direct commands still work
    await a.send("break_")
    await boss.wait_for("alarm")  # and it still publishes its state
    await tree.set_manual("U::a", False)
    await a.send("fix")
    await boss.send("clear")
    for n in ("U::b", "U::c"):
        await (await tree.get(n)).send("switch_off")
    await boss.send("activate")
    assert a.state == "on"
