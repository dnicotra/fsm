"""Replay check: rebuild stored instances from their logs and compare them with their snapshots.

Run it in CI against a copy of production data, or before deploying new hooks:
a difference means a hook is not deterministic, a hooks module changed without
a version bump, or the store is damaged.

    fsm-check --config fsm.toml
    fsm-check --database fsm.db --machines machines
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fsm.ports import EventStore

from .actor import rebuild
from .errors import ReplayError

if TYPE_CHECKING:
    from fsm.modules import Registry


@dataclass
class CheckReport:
    checked: int = 0
    problems: list[tuple[str, str]] = field(default_factory=list)  # (instance id, problem)

    @property
    def ok(self) -> bool:
        return not self.problems


async def check_replay(store: EventStore, registry: Registry, instance_ids: Iterable[str] | None = None) -> CheckReport:
    from fsm.modules import UnknownMachine

    report = CheckReport()
    ids = list(instance_ids) if instance_ids is not None else [i async for i in store.instance_ids()]
    for instance_id in ids:
        report.checked += 1
        records = [r async for r in store.read_log(instance_id)]
        if not records:
            report.problems.append((instance_id, "no log records"))
            continue
        try:
            rebuild(registry, None, records)
        except (ReplayError, UnknownMachine) as exc:
            report.problems.append((instance_id, f"log does not replay: {exc}"))
            continue
        snapshot, _ = await store.load(instance_id)
        if snapshot is None:
            continue
        rebuilt = rebuild(registry, None, [r for r in records if r.revision <= snapshot.revision])
        if rebuilt is None:
            report.problems.append((instance_id, f"snapshot at revision {snapshot.revision} is ahead of the log"))
            continue
        definition, state = rebuilt
        expected = (definition.type, definition.version, state.revision, state.configuration,
                    dict(state.context), state.timers)
        actual = (snapshot.machine_type, snapshot.machine_version, snapshot.revision, snapshot.configuration,
                  dict(snapshot.context), snapshot.timers)
        if expected != actual:
            names = ["machine", "version", "revision", "configuration", "context", "timers"]
            differs = [n for n, a, b in zip(names, expected, actual, strict=True) if a != b]
            report.problems.append(
                (instance_id, f"snapshot at revision {snapshot.revision} differs from replay in: {', '.join(differs)}")
            )
    return report


def main(argv: Sequence[str] | None = None) -> int:
    from fsm.adapters import SqliteEventStore
    from fsm.config import Config
    from fsm.modules import Registry

    parser = argparse.ArgumentParser(prog="fsm-check", description="Replay stored instances and compare snapshots.")
    parser.add_argument("--config", help="TOML config file; its database and machines are used")
    parser.add_argument("--database", help="SQLite file")
    parser.add_argument("--machines", action="append", help="machines directory; repeat for several")
    parser.add_argument("instance", nargs="*", help="instance ids to check (default: all)")
    args = parser.parse_args(argv)
    config = Config.from_toml(args.config) if args.config else Config()
    database = args.database or config.database
    registry = Registry(args.machines or config.machines)
    reload_report = registry.reload()
    for refused in reload_report.refused:
        print(f"warning: {refused}", file=sys.stderr)

    async def run() -> CheckReport:
        store = SqliteEventStore(database)
        try:
            return await check_replay(store, registry, args.instance or None)
        finally:
            await store.aclose()

    report = asyncio.run(run())
    for instance_id, problem in report.problems:
        print(f"FAIL {instance_id}: {problem}")
    print(f"checked {report.checked} instances, {len(report.problems)} problems")
    return 0 if report.ok else 1


def main_exit() -> None:
    sys.exit(main())


if __name__ == "__main__":
    main_exit()
