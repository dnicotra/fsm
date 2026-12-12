"""Router: finds the live actor for an instance id, or starts one, and queues messages to it.

Instances are reached only by id. Live actors are kept in LRU order; past
``max_actors`` the least recently used idle actor is asked to stop.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Mapping
from typing import Any

from fsm.core import Event, MachineDefinition
from fsm.ports import Placement

from .actor import ActorDeps, Create, Deliver, InstanceActor, Migrate, copy_context
from .errors import CreateRejected, InstanceExists, MailboxFull, ShuttingDown, UnknownInstance
from .migration import MigrationError
from .tracing import tracer
from .status import INSTANCE_EXISTS, EventState, EventStatus

Spawn = Callable[[Coroutine[Any, Any, None]], asyncio.Task[None]]


def new_event_id() -> str:
    return uuid.uuid4().hex


class Router:
    def __init__(self, deps: ActorDeps, placement: Placement, spawn: Spawn) -> None:
        self.deps = deps
        self.placement = placement
        self._spawn = spawn
        self._actors: OrderedDict[str, InstanceActor] = OrderedDict()
        self._closed = False

    # Messages -----------------------------------------------------------------------------

    async def send(self, event: Event, *, wait: bool = False, timeout: float | None = None) -> EventStatus:
        """Queue ``event`` for its instance; with ``wait``, return once it is committed or refused."""
        if event.idempotency_key is not None:
            duplicate = await self.deps.store.find_dedup(event.instance_id, event.idempotency_key)
            if duplicate is not None:
                original = self.deps.tracker.get(duplicate.event_id)
                return EventStatus(
                    duplicate.event_id, event.instance_id, original.event if original else event.name,
                    EventState.COMMITTED, revision=duplicate.revision, duplicate=True,
                )
        actor = await self._accepting_actor(event.instance_id)
        if not actor.exists:
            raise UnknownInstance(event.instance_id)
        event_id = self._enqueue(actor, lambda event_id: Deliver(event_id, event), event.name)
        if wait:
            return await self.deps.tracker.wait(event_id, timeout)
        status = self.deps.tracker.get(event_id)
        assert status is not None
        return status

    async def create(
        self, definition: MachineDefinition, instance_id: str, context: Mapping[str, Any] | None, ts: float
    ) -> EventStatus:
        """Create an instance and wait for its first commit."""
        actor = await self._accepting_actor(instance_id)
        if actor.exists:
            raise InstanceExists(instance_id)
        # The given keys override the machine's initial_context; the rest keep their defaults.
        initial = copy_context({**definition.initial_context, **(context or {})})
        event = Event("fsm.start", {}, instance_id, ts=ts)
        event_id = self._enqueue(actor, lambda event_id: Create(event_id, event, definition, initial), event.name)
        status = await self.deps.tracker.wait(event_id)
        if status.reason == INSTANCE_EXISTS:
            raise InstanceExists(instance_id)
        if status.state is not EventState.COMMITTED:
            raise CreateRejected(status.reason or status.state.value, status.detail)
        return status

    async def migrate(self, instance_id: str, to_version: int, ts: float) -> EventStatus:
        """Move an instance to ``to_version`` and wait for the result."""
        actor = await self._accepting_actor(instance_id)
        if not actor.exists:
            raise UnknownInstance(instance_id)
        event = Event("fsm.migrate", {"to_version": to_version}, instance_id, ts=ts)
        event_id = self._enqueue(actor, lambda event_id: Migrate(event_id, event, to_version), event.name)
        status = await self.deps.tracker.wait(event_id)
        if status.state is EventState.REJECTED:
            raise MigrationError(status.reason or "rejected", status.detail or "")
        return status

    async def actor(self, instance_id: str) -> InstanceActor:
        """The loaded actor for ``instance_id``, started if needed."""
        if self._closed:
            raise ShuttingDown("the runtime is stopping")
        owner = self.placement.owner(instance_id)
        if owner != self.placement.node_id:
            raise NotImplementedError(f"{instance_id} is owned by node {owner!r}; forwarding comes with distribution")
        actor = self._actors.get(instance_id)
        if actor is None:
            actor = InstanceActor(instance_id, self.deps)
            self._actors[instance_id] = actor
            self._spawn(actor.run())
            self._evict_over_limit(keep=actor)
        else:
            self._actors.move_to_end(instance_id)
        await asyncio.shield(actor.ready)
        return actor

    async def _accepting_actor(self, instance_id: str) -> InstanceActor:
        # An actor can stop between being found and being used (idle eviction);
        # `accepting` is checked with no await before the message is queued.
        while True:
            actor = await self.actor(instance_id)
            if actor.accepting:
                return actor

    def _enqueue(self, actor: InstanceActor, make: Callable[[str], Deliver | Create | Migrate], name: str) -> str:
        if actor.queue.qsize() >= self.deps.config.mailbox_size:
            raise MailboxFull(actor.instance_id)
        event_id = new_event_id()
        self.deps.tracker.record(EventStatus(event_id, actor.instance_id, name, EventState.QUEUED))
        span = tracer.start_span(
            f"fsm.event {name}",
            attributes={"fsm.instance_id": actor.instance_id, "fsm.event": name, "fsm.event_id": event_id},
        )
        message = dataclasses.replace(make(event_id), queued_at=asyncio.get_running_loop().time(), span=span)
        actor.queue.put_nowait(message)
        return event_id

    # Actors ---------------------------------------------------------------------------------

    def forget(self, actor: InstanceActor) -> None:
        if self._actors.get(actor.instance_id) is actor:
            del self._actors[actor.instance_id]

    def _evict_over_limit(self, keep: InstanceActor) -> None:
        excess = len(self._actors) - self.deps.config.max_actors
        if excess <= 0:
            return
        for actor in list(self._actors.values()):
            if excess <= 0:
                break
            if actor is not keep and actor.accepting and not actor.busy and actor.queue.empty():
                del self._actors[actor.instance_id]
                actor.stop()
                excess -= 1

    def mailbox_depths(self) -> list[int]:
        return [a.queue.qsize() for a in self._actors.values()]

    def live_actors(self) -> int:
        return len(self._actors)

    def idle(self) -> bool:
        return all(a.ready.done() and not a.busy and a.queue.empty() for a in self._actors.values())

    async def stop(self) -> None:
        """Refuse new messages; every live actor drains its mailbox, snapshots and exits."""
        self._closed = True
        actors = list(self._actors.values())
        self._actors.clear()
        for actor in actors:
            actor.stop()
