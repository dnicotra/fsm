import importlib.metadata
from pathlib import Path
from types import ModuleType

import pytest

from fsm.modules import ModuleError, Registry, UnknownMachine

from ..core.helpers import order_machine
from .helpers import LAMP_HOOKS, LAMP_SPEC, write_module

MACHINES = Path(__file__).resolve().parents[2] / "machines"


def registry(*dirs) -> Registry:
    return Registry(dirs, entry_point_group=None)


def lamp_v(version: int) -> str:
    return LAMP_SPEC.replace("version: 1", f"version: {version}")


def guard_fn(reg: Registry, version: int):
    return reg.get("lamp", version).states["off"].transitions[0].guard.fn


def test_loads_the_repository_machines():
    reg = registry(MACHINES)
    report = reg.reload()
    assert report.loaded == [("order", 4)] and report.refused == []
    assert reg.machines() == {"order": [4]}
    assert reg.get("order").version == 4
    assert reg.get("order", 4) is reg.latest("order")
    assert reg.source("order", 4) == MACHINES / "order" / "order.yaml"


def test_unknown_machines():
    reg = registry(MACHINES)
    reg.reload()
    for args in [("nope",), ("order", 3)]:
        with pytest.raises(UnknownMachine):
            reg.get(*args)


def test_several_versions_are_served_side_by_side(tmp_path):
    write_module(tmp_path, "lamp", lamp_v(1).replace("hooks: hooks", "hooks: hooks_v1"), spec_file="lamp.v1.yaml",
                 files={"hooks_v1.py": LAMP_HOOKS})
    write_module(tmp_path, "lamp", lamp_v(2), LAMP_HOOKS)
    reg = registry(tmp_path)
    assert sorted(reg.reload().loaded) == [("lamp", 1), ("lamp", 2)]
    assert reg.versions("lamp") == [1, 2]
    assert reg.get("lamp").version == 2


def test_reload_adds_new_versions_and_skips_unchanged_ones(tmp_path):
    write_module(tmp_path, "lamp", lamp_v(1), LAMP_HOOKS, spec_file="lamp.v1.yaml")
    reg = registry(tmp_path)
    reg.reload()
    v1_guard = guard_fn(reg, 1)

    write_module(tmp_path, "lamp", lamp_v(2), spec_file="lamp.yaml")
    report = reg.reload()
    assert report.loaded == [("lamp", 2)]
    assert report.unchanged == [("lamp", 1)]
    assert guard_fn(reg, 1) is v1_guard  # not re-imported


def test_changing_a_loaded_version_is_refused(tmp_path):
    spec = write_module(tmp_path, "lamp", LAMP_SPEC, LAMP_HOOKS)
    reg = registry(tmp_path)
    reg.reload()
    before = reg.get("lamp", 1)
    spec.write_text(spec.read_text().replace("toggle: off", "toggle: { to: off }\n      flip: off"))
    report = reg.reload()
    assert report.loaded == []
    (error,) = report.refused
    assert "bump the version instead of changing it" in str(error)
    assert reg.get("lamp", 1) is before


def test_upgrade_workflow_keeps_the_old_version_beside_the_new(tmp_path):
    spec = write_module(tmp_path, "lamp", LAMP_SPEC, LAMP_HOOKS)
    reg = registry(tmp_path)
    reg.reload()
    # Keep v1 under new file names, and turn lamp.yaml into v2 with new hooks.
    folder = spec.parent
    (folder / "hooks_v1.py").write_text((folder / "hooks.py").read_text())
    (folder / "lamp.v1.yaml").write_text(spec.read_text().replace("hooks: hooks", "hooks: hooks_v1"))
    spec.write_text(lamp_v(2))
    (folder / "hooks.py").write_text(LAMP_HOOKS + "\n# v2\n")
    report = reg.reload()
    assert report.refused == []
    assert report.loaded == [("lamp", 2)] and report.unchanged == [("lamp", 1)]


def test_a_broken_new_version_is_refused_and_the_old_one_keeps_serving(tmp_path):
    write_module(tmp_path, "lamp", lamp_v(1), LAMP_HOOKS, spec_file="lamp.v1.yaml")
    broken = write_module(tmp_path, "lamp", lamp_v(2).replace("toggle: off", "toggle: nowhere"), spec_file="lamp.yaml")
    reg = registry(tmp_path)
    report = reg.reload()
    assert report.loaded == [("lamp", 1)]
    assert "targets unknown state 'nowhere'" in str(report.refused[0])
    assert reg.get("lamp").version == 1

    broken.write_text(lamp_v(2))
    assert reg.reload().loaded == [("lamp", 2)]
    assert reg.get("lamp").version == 2


def test_missing_machines_dir_is_reported(tmp_path):
    report = registry(tmp_path / "nope").reload()
    assert "no such file or directory" in str(report.refused[0])


def test_add_definition_from_code():
    reg = registry()
    reg.add(order_machine())
    assert reg.get("order").version == 4
    with pytest.raises(ModuleError, match="already loaded"):
        reg.add(order_machine())


# Entry points ---------------------------------------------------------------------------------


class FakeEntryPoint:
    def __init__(self, name, target):
        self.name = name
        self._target = target

    def load(self):
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


def test_entry_points_discover_installed_machines(tmp_path, monkeypatch):
    by_path = write_module(tmp_path / "pkg1", "lamp", LAMP_SPEC, LAMP_HOOKS).parent
    write_module(tmp_path / "pkg2", "door", LAMP_SPEC.replace("machine: lamp", "machine: door"), LAMP_HOOKS)
    package = ModuleType("door_machines")
    package.__file__ = str(tmp_path / "pkg2" / "door" / "__init__.py")
    points = [
        FakeEntryPoint("lamp", str(by_path)),
        FakeEntryPoint("door", package),
        FakeEntryPoint("broken", ImportError("no module named broken_machines")),
    ]
    seen_groups = []

    def entry_points(group):
        seen_groups.append(group)
        return points

    monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)
    reg = Registry()
    report = reg.reload()
    assert seen_groups == ["fsm.machines"]
    assert sorted(report.loaded) == [("door", 1), ("lamp", 1)]
    (error,) = report.refused
    assert "entry point 'broken'" in str(error) and "ImportError" in str(error)
