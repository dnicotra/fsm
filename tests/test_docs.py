"""The documentation stays true: its links resolve, its diagrams match the code, and its examples run."""

import asyncio
import re
import textwrap
from pathlib import Path

import pytest

from fsm.core import to_mermaid
from fsm.modules import find_spec_files, load_machine, parse_spec, validate_definition

ROOT = Path(__file__).resolve().parents[1]
DOCS = sorted([ROOT / "README.md", ROOT / "DESIGN.md", ROOT / "examples" / "README.md", *(ROOT / "docs").glob("*.md")])


def blocks(path: Path, language: str) -> list[str]:
    return re.findall(rf"```{language}\n(.*?)```", path.read_text(), re.S)


def block(path: Path, language: str, containing: str) -> str:
    found = [b for b in blocks(path, language) if containing in b]
    assert found, f"no {language} block containing {containing!r} in {path.name}"
    return found[0]


# Links and anchors --------------------------------------------------------------------------------------


def slugs(path: Path) -> set[str]:
    """GitHub's anchors for a Markdown file's headings."""
    seen: dict[str, int] = {}
    out = set()
    text = re.sub(r"```.*?```", "", path.read_text(), flags=re.S)
    for heading in re.findall(r"^#{1,6} (.+)$", text, re.M):
        slug = re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        out.add(slug if n == 0 else f"{slug}-{n}")
    return out


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_links_resolve(doc):
    text = re.sub(r"```.*?```", "", doc.read_text(), flags=re.S)
    problems = []
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if re.match(r"[a-z]+:", target):
            continue  # http:, https:, ws:, mailto:
        path_part, _, anchor = target.partition("#")
        resolved = (doc.parent / path_part).resolve() if path_part else doc
        if not resolved.exists():
            problems.append(f"{target}: no such file")
        elif anchor and resolved.suffix == ".md" and anchor not in slugs(resolved):
            problems.append(f"{target}: no heading #{anchor}")
    assert problems == []


# Diagrams -------------------------------------------------------------------------------------------------


def all_definitions():
    defs = {}
    for root in (ROOT / "examples" / "machines", ROOT / "machines"):
        for path in find_spec_files(root):
            d = load_machine(path).definition
            defs[d.type] = d
    return defs


def test_example_diagrams_match_the_machines():
    defs = all_definitions()
    text = (ROOT / "docs" / "examples.md").read_text()
    marked = re.findall(r"<!-- diagram: (\w+) -->\n```mermaid\n(.*?)```", text, re.S)
    assert {name for name, _ in marked} == set(defs)
    for name, diagram in marked:
        assert diagram == to_mermaid(defs[name]), f"docs/examples.md diagram of {name} is stale"


def test_tutorial_diagram_matches_the_smart_lock():
    lock = load_machine(ROOT / "examples" / "machines" / "smart_lock" / "smart_lock.yaml").definition
    assert block(ROOT / "docs" / "getting-started.md", "mermaid", "lockout") == to_mermaid(lock)


# Specs printed in the docs --------------------------------------------------------------------------------


def write_module(tmp_path, name, spec, hooks=None):
    folder = tmp_path / name
    folder.mkdir()
    (folder / f"{name}.yaml").write_text(spec)
    if hooks is not None:
        (folder / "hooks.py").write_text(hooks)
    return folder / f"{name}.yaml"


def test_readme_machine_loads(tmp_path):
    readme = ROOT / "README.md"
    spec = block(readme, "yaml", "machine: smart_lock")
    hooks = block(readme, "python", "def code_matches")
    loaded = load_machine(write_module(tmp_path, "smart_lock", spec, hooks))
    assert validate_definition(loaded.definition) == []


def test_documented_specs_match_the_files():
    pairs = [
        (block(ROOT / "docs" / "getting-started.md", "yaml", "context_schema: smart_lock.schema.json"),
         ROOT / "examples" / "machines" / "smart_lock" / "smart_lock.yaml"),
        (block(ROOT / "docs" / "spec-reference.md", "yaml", "done.state.fulfilment: { to: completed"),
         ROOT / "machines" / "order" / "order.yaml"),
    ]
    for documented, path in pairs:
        assert parse_spec(documented) == parse_spec(path.read_text()), f"the spec of {path.name} in the docs differs"


# Code in the getting-started guide --------------------------------------------------------------------------


def run_tests_in(code: str, namespace: dict) -> list[str]:
    exec(compile(code, "<docs>", "exec"), namespace)  # noqa: S102 - our own documentation
    names = [n for n in namespace if n.startswith("test_")]
    for name in names:
        result = namespace[name]()
        if asyncio.iscoroutine(result):
            asyncio.run(result)
    return names


def test_getting_started_first_machine_and_its_tests(tmp_path, monkeypatch):
    guide = ROOT / "docs" / "getting-started.md"
    first_spec = block(guide, "yaml", "initial_context: { code: \"1234\" }")
    hooks = block(guide, "python", "def code_matches")
    folder = tmp_path / "my_machines"
    folder.mkdir()
    write_module(folder, "smart_lock", first_spec, hooks)
    monkeypatch.chdir(tmp_path)
    assert run_tests_in(block(guide, "python", "def test_right_code_unlocks"), {}) == [
        "test_right_code_unlocks", "test_wrong_code_is_refused"]


def test_getting_started_timer_test_runs_on_the_finished_lock():
    guide = ROOT / "docs" / "getting-started.md"
    lock = load_machine(ROOT / "examples" / "machines" / "smart_lock" / "smart_lock.yaml").definition
    from fsm.core import Event, start, step

    namespace = {"lock": lock, "Event": Event, "start": start, "step": step}
    assert run_tests_in(block(guide, "python", "def test_auto_lock_after_30_seconds"), namespace)


# Code in the testing guide and the Python API ---------------------------------------------------------------


def test_testing_guide_examples_run(monkeypatch):
    guide = ROOT / "docs" / "testing.md"
    monkeypatch.chdir(ROOT)
    assert len(run_tests_in(block(guide, "python", "def test_heats_below_the_band"), {})) == 3
    run_tests_in(block(guide, "python", "async def scenario()"), {})  # runs asyncio.run(scenario()) itself
    assert run_tests_in(block(guide, "python", "def test_obstruction_reverses_the_door"), {"print": lambda *a: None})
    assert run_tests_in(block(guide, "python", "def test_smart_lock_invariants"), {})


def test_python_api_definition_example_is_valid():
    namespace: dict = {}
    exec(compile(block(ROOT / "docs" / "python-api.md", "python", "counter = build_definition"), "<docs>", "exec"),
         namespace)  # noqa: S102
    assert validate_definition(namespace["counter"]) == []


def test_hooks_guide_examples_compile():
    for code in blocks(ROOT / "docs" / "hooks.md", "python"):
        code = textwrap.dedent(code)
        if code.lstrip().startswith("return "):  # a fragment from inside an action
            code = "def fragment(ctx, event, code=None):\n" + textwrap.indent(code, "    ")
        compile(code, "<docs>", "exec")
