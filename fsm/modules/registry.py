"""Registry of loaded machine definitions, keyed by (type, version).

Modules come from machines directories and from installed packages that
declare an ``fsm.machines`` entry point. The entry point names a package (its
folder is the module folder, or a folder of module folders) or a callable that
returns such a path.

``reload()`` only ever adds versions. A spec that fails to load is refused and
the versions already loaded keep serving. A (type, version) that is already
loaded is skipped when its files are unchanged, and refused when they changed:
instances pinned to that version replay its log, so its definition must not
change. Bump the version instead.
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

from fsm.core import MachineDefinition

from .loader import LoadedMachine, ModuleError, compile_source, find_spec_files, read_source

ENTRY_POINT_GROUP = "fsm.machines"


class UnknownMachine(LookupError):
    """No machine of that type, or not that version."""


@dataclass
class ReloadReport:
    loaded: list[tuple[str, int]] = field(default_factory=list)
    unchanged: list[tuple[str, int]] = field(default_factory=list)
    refused: list[ModuleError] = field(default_factory=list)


class Registry:
    def __init__(
        self, machine_dirs: Iterable[Path | str] = (), *, entry_point_group: str | None = ENTRY_POINT_GROUP
    ) -> None:
        self.machine_dirs = [Path(p) for p in machine_dirs]
        self.entry_point_group = entry_point_group
        self._machines: dict[tuple[str, int], LoadedMachine] = {}

    # Loading --------------------------------------------------------------------------------

    def reload(self) -> ReloadReport:
        """Load every spec that is not loaded yet. Never removes or replaces a version."""
        report = ReloadReport()
        for path in self._spec_files(report):
            try:
                source = read_source(path)
                existing = self._machines.get(source.key)
                if existing is not None:
                    if existing.digest == source.digest:
                        report.unchanged.append(source.key)
                        continue
                    raise ModuleError(
                        path,
                        [
                            f"{source.key[0]} v{source.key[1]} is already loaded from {existing.source} "
                            "with different content; bump the version instead of changing it"
                        ],
                    )
                loaded = compile_source(source)
            except ModuleError as exc:
                report.refused.append(exc)
                continue
            self._machines[loaded.key] = loaded
            report.loaded.append(loaded.key)
        return report

    def add(self, definition: MachineDefinition) -> None:
        """Register a definition built in code (tests, embedded machines)."""
        key = (definition.type, definition.version)
        if key in self._machines:
            raise ModuleError(f"{key[0]} v{key[1]}", ["this version is already loaded"])
        self._machines[key] = LoadedMachine(definition, Path("<code>"), f"code:{id(definition)}")

    def _spec_files(self, report: ReloadReport) -> list[Path]:
        roots: list[Path] = list(self.machine_dirs)
        if self.entry_point_group:
            for ep in importlib.metadata.entry_points(group=self.entry_point_group):
                try:
                    roots.append(_entry_point_path(ep))
                except Exception as exc:  # noqa: BLE001 - a broken package must not stop the others
                    report.refused.append(
                        ModuleError(f"entry point {ep.name!r}", [f"{type(exc).__name__}: {exc}"])
                    )
        files: list[Path] = []
        for root in roots:
            try:
                files.extend(find_spec_files(root))
            except ModuleError as exc:
                report.refused.append(exc)
        return files

    # Lookup ---------------------------------------------------------------------------------

    def get(self, machine_type: str, version: int | None = None) -> MachineDefinition:
        """The given version, or the latest one when ``version`` is None."""
        if version is None:
            return self.latest(machine_type)
        try:
            return self._machines[(machine_type, version)].definition
        except KeyError:
            raise UnknownMachine(f"{machine_type} v{version}") from None

    def latest(self, machine_type: str) -> MachineDefinition:
        versions = self.versions(machine_type)
        if not versions:
            raise UnknownMachine(machine_type)
        return self._machines[(machine_type, versions[-1])].definition

    def versions(self, machine_type: str) -> list[int]:
        return sorted(v for t, v in self._machines if t == machine_type)

    def machines(self) -> dict[str, list[int]]:
        """Every loaded type with its versions, oldest first."""
        return {t: self.versions(t) for t in sorted({t for t, _ in self._machines})}

    def loaded(self, machine_type: str, version: int) -> LoadedMachine:
        try:
            return self._machines[(machine_type, version)]
        except KeyError:
            raise UnknownMachine(f"{machine_type} v{version}") from None

    def source(self, machine_type: str, version: int) -> Path:
        try:
            return self._machines[(machine_type, version)].source
        except KeyError:
            raise UnknownMachine(f"{machine_type} v{version}") from None

    def __contains__(self, key: object) -> bool:
        return key in self._machines

    def __len__(self) -> int:
        return len(self._machines)


def _entry_point_path(ep: importlib.metadata.EntryPoint) -> Path:
    target = ep.load()
    if isinstance(target, ModuleType):
        if target.__file__ is None:
            raise ValueError(f"package {target.__name__} has no folder")
        return Path(target.__file__).parent
    if isinstance(target, (str, Path)):
        return Path(target)
    if callable(target):
        return Path(target())
    raise ValueError(f"entry point must name a package or a callable returning a path, got {target!r}")
