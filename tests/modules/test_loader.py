import json
from pathlib import Path

import pytest

from fsm.core import Event, Notify, Reason, start, step
from fsm.modules import ModuleError, find_spec_files, load_machine
from fsm.modules.loader import read_source

from ..core.helpers import order_machine
from .helpers import LAMP_HOOKS, LAMP_SPEC, write_module

ORDER = Path(__file__).resolve().parents[2] / "machines" / "order" / "order.yaml"


def refused(path: Path) -> str:
    with pytest.raises(ModuleError) as info:
        load_machine(path)
    return "\n".join(info.value.problems)


# The order module from DESIGN.md ---------------------------------------------------------


def test_order_yaml_compiles_to_the_same_tree_as_the_python_build():
    loaded = load_machine(ORDER)
    assert loaded.key == ("order", 4)
    assert loaded.definition.states == order_machine().states


def test_order_hooks_come_from_the_module_folder():
    d = load_machine(ORDER).definition
    (submit,) = d.states["draft"].transitions
    assert submit.guard.fn.__module__.startswith("_fsm_hooks_order_v4_")


def test_order_runs_end_to_end_from_yaml():
    d = load_machine(ORDER).definition
    e = lambda name: Event(name, instance_id="o-1", ts=100.0)  # noqa: E731
    state = start(d, e("fsm.start"), {"id": "o-1", "items": ["book"]}).state
    for name in ["submit", "approve", "paid", "shipped"]:
        state = step(d, state, e(name)).state
    result = step(d, state, e("delivered"))
    assert result.state.configuration == {"completed"}
    assert result.effects == (Notify("order.completed", {"id": "o-1"}),)
    assert result.state.context["submitted_at"] == 100.0


def test_order_context_schema_is_enforced():
    d = load_machine(ORDER).definition
    result = start(d, Event("fsm.start", instance_id="o-1"), {"items": "not a list"})
    assert result.reason is Reason.CONTEXT_INVALID
    assert "$.items" in result.detail


# Hooks -----------------------------------------------------------------------------------


def test_lamp_module_loads(tmp_path):
    loaded = load_machine(write_module(tmp_path, "lamp", LAMP_SPEC, LAMP_HOOKS))
    assert set(loaded.definition.states) >= {"off", "on"}
    assert loaded.definition.initial == "off"


def test_missing_hooks_file(tmp_path):
    assert "hooks module hooks.py not found" in refused(write_module(tmp_path, "lamp", LAMP_SPEC))


def test_hook_named_without_a_hooks_module(tmp_path):
    spec = LAMP_SPEC.replace("hooks: hooks\n", "")
    msg = refused(write_module(tmp_path, "lamp", spec))
    assert "guard 'has_power' needs a hooks module, and the spec names none" in msg


def test_undefined_hook(tmp_path):
    hooks = "from fsm import guard\n"
    msg = refused(write_module(tmp_path, "lamp", LAMP_SPEC, hooks))
    assert "state 'off', event 'toggle': guard 'has_power' is not defined in the hooks module" in msg


@pytest.mark.parametrize(
    ("hooks", "message"),
    [
        ("def has_power(ctx, event):\n    return True\n", "'has_power' is not decorated; a guard needs @guard"),
        ("from fsm import action\n@action\ndef has_power(ctx, event):\n    return True\n",
         "'has_power' is decorated with @action; a guard needs @guard"),
        ("from fsm import guard\n@guard\ndef has_power(ctx):\n    return True\n",
         "guard 'has_power' must accept (ctx, event)"),
        ("has_power = 3\n", "guard 'has_power' is not a function"),
    ],
)
def test_badly_declared_hooks(tmp_path, hooks, message):
    assert message in refused(write_module(tmp_path, "lamp", LAMP_SPEC, hooks))


def test_hooks_that_fail_to_import(tmp_path):
    msg = refused(write_module(tmp_path, "lamp", LAMP_SPEC, "raise RuntimeError('broken')\n"))
    assert "hooks module hooks.py failed to import: RuntimeError: broken" in msg


def test_each_version_keeps_its_own_hooks(tmp_path):
    v1 = write_module(tmp_path, "lamp", LAMP_SPEC.replace("hooks: hooks", "hooks: hooks_v1"), spec_file="lamp.v1.yaml",
                      files={"hooks_v1.py": LAMP_HOOKS})
    v2 = write_module(tmp_path, "lamp", LAMP_SPEC.replace("version: 1", "version: 2"), LAMP_HOOKS)
    g1 = load_machine(v1).definition.states["off"].transitions[0].guard.fn
    g2 = load_machine(v2).definition.states["off"].transitions[0].guard.fn
    assert g1 is not g2
    assert g1.__module__ != g2.__module__


def test_migrations_are_collected(tmp_path):
    spec = LAMP_SPEC.replace("version: 1", "version: 3")
    hooks = LAMP_HOOKS + "\ndef migrate_from_2(configuration, ctx):\n    return configuration, ctx\n"
    d = load_machine(write_module(tmp_path, "lamp", spec, hooks)).definition
    assert set(d.migrations) == {2}


@pytest.mark.parametrize(
    ("migration", "message"),
    [
        ("def migrate_from_3(configuration, ctx):\n    return configuration, ctx\n",
         "migrate_from_3: migrations must start from an older version than 3"),
        ("def migrate_from_1(ctx):\n    return ctx\n", "migrate_from_1 must be a function accepting (configuration, ctx)"),
    ],
)
def test_bad_migrations(tmp_path, migration, message):
    spec = LAMP_SPEC.replace("version: 1", "version: 3")
    assert message in refused(write_module(tmp_path, "lamp", spec, LAMP_HOOKS + "\n" + migration))


# Context schema -------------------------------------------------------------------------------

SCHEMA_SPEC = LAMP_SPEC.replace(
    "hooks: hooks", "hooks: hooks\ncontext_schema: ctx.json\ninitial_context: { power: true }"
)


def schema_module(tmp_path, schema) -> Path:
    content = schema if isinstance(schema, str) else json.dumps(schema)
    return write_module(tmp_path, "lamp", SCHEMA_SPEC, LAMP_HOOKS, files={"ctx.json": content})


def test_schema_validates_contexts(tmp_path):
    d = load_machine(schema_module(tmp_path, {"type": "object", "properties": {"power": {"type": "boolean"}}})).definition
    assert d.initial_context == {"power": True}
    ok = start(d, Event("fsm.start"), None)
    assert ok.committed
    bad = start(d, Event("fsm.start"), {"power": "yes"})
    assert bad.reason is Reason.CONTEXT_INVALID and "$.power" in bad.detail


def test_initial_context_must_match_schema(tmp_path):
    msg = refused(schema_module(tmp_path, {"type": "object", "required": ["owner"]}))
    assert "initial_context does not match context_schema" in msg and "'owner' is a required property" in msg


def test_schema_must_be_valid_json_and_json_schema(tmp_path):
    assert "is not valid JSON" in refused(schema_module(tmp_path, "{nope"))
    assert "is not a valid JSON Schema" in refused(schema_module(tmp_path, {"type": "objekt"}))


def test_schema_must_exist_inside_the_module_folder(tmp_path):
    (tmp_path / "outside.json").write_text("{}")
    escaping = SCHEMA_SPEC.replace("ctx.json", "../outside.json")
    assert "must be inside the module folder" in refused(write_module(tmp_path, "lamp", escaping, LAMP_HOOKS))
    missing = write_module(tmp_path / "x", "lamp", SCHEMA_SPEC, LAMP_HOOKS)
    assert "context_schema 'ctx.json' not found" in refused(missing)


# Structural errors from the core are reported as module errors --------------------------------


def test_core_definition_errors_are_wrapped(tmp_path):
    spec = """
        machine: m
        version: 1
        initial: a
        states:
          a: { on: { go: nowhere } }
          b: { states: { c: {} } }
    """
    msg = refused(write_module(tmp_path, "m", spec))
    assert "targets unknown state 'nowhere'" in msg
    assert "compound state 'b' must name its initial child" in msg


# Files ------------------------------------------------------------------------------------------


def test_digest_covers_spec_hooks_and_schema(tmp_path):
    path = schema_module(tmp_path, {"type": "object"})
    first = read_source(path).digest
    (path.parent / "hooks.py").write_text(LAMP_HOOKS + "\n# changed\n")
    second = read_source(path).digest
    (path.parent / "ctx.json").write_text('{"type": "object", "title": "changed"}')
    third = read_source(path).digest
    assert len({first, second, third}) == 3


def test_digest_ignores_file_names_and_comments(tmp_path):
    first = read_source(write_module(tmp_path / "a", "lamp", LAMP_SPEC, LAMP_HOOKS)).digest
    renamed = write_module(tmp_path / "b", "lamp", "# kept for old instances\n" + LAMP_SPEC.replace(
        "hooks: hooks", "hooks: hooks_v1"), spec_file="lamp.v1.yaml", files={"hooks_v1.py": LAMP_HOOKS})
    assert read_source(renamed).digest == first


def test_find_spec_files(tmp_path):
    a = write_module(tmp_path, "a", LAMP_SPEC)
    a_old = write_module(tmp_path, "a", LAMP_SPEC, spec_file="a.v0.yml")
    b = write_module(tmp_path, "b", LAMP_SPEC)
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "x.yaml").write_text("")
    assert find_spec_files(a) == [a]
    assert find_spec_files(a.parent) == [a_old, a]
    assert find_spec_files(tmp_path) == [a_old, a, b]
    with pytest.raises(ModuleError, match="no such file"):
        find_spec_files(tmp_path / "missing")
