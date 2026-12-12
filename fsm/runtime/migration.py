"""Moving live instances to a newer machine version with ``migrate_from_<n>`` hooks.

The hooks module of version ``v`` may define ``migrate_from_<n>(configuration,
ctx)`` for older versions ``n``; it returns the configuration and context the
instance should have on ``v``. The configuration may name only leaf states:
ancestors and default children are filled in.

To reach a target version the runtime takes the shortest chain of hooks. From
version 3 to 5 it uses ``migrate_from_3`` in version 5 if there is one, and
otherwise ``migrate_from_3`` in version 4 followed by ``migrate_from_4`` in 5.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from fsm.core import MachineDefinition

if TYPE_CHECKING:
    from fsm.modules import Registry


class MigrationError(Exception):
    """No chain of migration hooks leads to the target, or a hook failed (422)."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def migration_path(registry: Registry, machine_type: str, from_version: int, to_version: int) -> list[MachineDefinition]:
    """The definitions to pass through, ending with the target; empty if already there."""
    if from_version == to_version:
        return []
    if to_version < from_version:
        raise MigrationError("no_migration_path", f"cannot migrate backwards from v{from_version} to v{to_version}")
    definitions = {v: registry.get(machine_type, v) for v in registry.versions(machine_type)}
    if to_version not in definitions:
        raise MigrationError("no_migration_path", f"{machine_type} v{to_version} is not loaded")
    previous: dict[int, int] = {}
    queue = deque([from_version])
    while queue:
        version = queue.popleft()
        if version == to_version:
            break
        for candidate in sorted(definitions, reverse=True):  # prefer longer jumps
            if version < candidate <= to_version and version in definitions[candidate].migrations:
                if candidate not in previous:
                    previous[candidate] = version
                    queue.append(candidate)
    if to_version not in previous:
        raise MigrationError(
            "no_migration_path",
            f"no chain of migrate_from_<n> hooks leads from {machine_type} v{from_version} to v{to_version}",
        )
    path = [to_version]
    while path[-1] != from_version:
        path.append(previous[path[-1]])
    return [definitions[v] for v in reversed(path[:-1])]


def run_hooks(
    path: list[MachineDefinition], from_version: int, configuration: frozenset[str], context: Mapping[str, Any]
) -> tuple[frozenset[str], dict[str, Any]]:
    """Apply each hook on the path in turn."""
    version = from_version
    config: Any = configuration
    ctx: Any = dict(context)
    for definition in path:
        hook = definition.migrations[version]
        try:
            result = hook(frozenset(config), dict(ctx))
            config, ctx = result
            config = frozenset(config)
            if not isinstance(ctx, Mapping):
                raise TypeError(f"returned a {type(ctx).__name__} as the context")
        except Exception as exc:  # noqa: BLE001 - a failing hook rejects the migration
            raise MigrationError(
                "hook_error", f"migrate_from_{version} in v{definition.version} failed: {type(exc).__name__}: {exc}"
            ) from exc
        version = definition.version
    return config, dict(ctx)
