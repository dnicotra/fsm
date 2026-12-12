"""A small harness for running an example as a story on a fake clock."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fsm.adapters import FakeClock
from fsm.modules import Registry
from fsm.runtime import Runtime

EXAMPLE_MACHINES = Path(__file__).resolve().parent / "machines"


def example_registry() -> Registry:
    registry = Registry([EXAMPLE_MACHINES], entry_point_group=None)
    report = registry.reload()
    if report.refused:
        raise RuntimeError("\n".join(str(e) for e in report.refused))
    return registry


class Story:
    """Runs a runtime with simulated devices; ``wait`` moves the fake clock deadline by deadline."""

    def __init__(self, adapters: Mapping[str, Any], say: Callable[[str], None] = print) -> None:
        self.clock = FakeClock()
        self.start = self.clock.now()
        self.say = say
        self.adapters = dict(adapters)
        self.runtime = Runtime(example_registry(), clock=self.clock, adapters=self.adapters)
        self.notifications: list[tuple[float, str, dict]] = []
        self._subscription = None

    async def __aenter__(self) -> Story:
        await self.runtime.__aenter__()
        self._subscription = self.runtime.subscribe()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.runtime.__aexit__(*exc)

    @property
    def t(self) -> float:
        return self.clock.now() - self.start

    def tell(self, text: str) -> None:
        self.say(f"[{self.t:>7.1f}s] {text}")

    async def settle(self) -> None:
        await self.runtime.settle()
        self._collect()

    async def wait(self, seconds: float) -> None:
        """Let ``seconds`` pass, stopping at every timer or device deadline on the way."""
        end = self.clock.now() + seconds
        while True:
            await self.settle()
            upcoming = [row.due_at for row in self.runtime.timers.pending()]
            for adapter in {id(a): a for a in self.adapters.values()}.values():
                upcoming += list(getattr(adapter, "_tasks", {}).values())
            future = [due for due in upcoming if self.clock.now() < due <= end]
            if not future:
                break
            await self.clock.set(min(future))
        await self.clock.set(max(end, self.clock.now()))
        await self.settle()

    async def send(self, instance_id: str, event: str, payload: Mapping[str, Any] | None = None):
        status = await self.runtime.send(instance_id, event, payload, wait=True)
        await self.settle()
        return status

    async def states(self, instance_id: str) -> list[str]:
        view = await self.runtime.get(instance_id)
        definition = self.runtime.registry.get(view.machine_type, view.machine_version)
        leaves = [s for s in view.configuration if definition.states[s].is_atomic]
        return sorted(leaves, key=lambda s: definition.states[s].order)

    def _collect(self) -> None:
        sub = self._subscription
        while sub is not None and sub.pending():
            message = sub.get_nowait()
            if message.topic != "fsm.transition":
                self.notifications.append((message.ts - self.start, message.topic, dict(message.payload)))
                self.tell(f"notification {message.topic}: {dict(message.payload)}")
