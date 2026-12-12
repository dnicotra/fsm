"""Load machine modules: a folder with YAML specs and an optional Python hooks file.

Every ``*.yaml`` / ``*.yml`` file in a module folder is one spec, so a folder
can keep older versions next to the current one (``order.yaml`` at version 4,
``order.v3.yaml`` at version 3, each naming its own hooks module). Loading one
spec file:

1. ``read_source``: parse the YAML into a ``MachineSpec`` and hash the spec,
   hooks and schema files. Nothing is imported yet, so the registry can skip a
   version it already has.
2. ``compile_source``: import the hooks module, resolve every guard and action
   name, build the context validator from the JSON Schema, compile the tree
   with ``build_definition`` and run ``validate_definition``.

Any problem raises ``ModuleError`` with every message found.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import jsonschema
import yaml
from pydantic import ValidationError

from fsm.core import DefinitionError, Hook, MachineDefinition, StateDef, TransitionDef, build_definition

from .spec_models import MachineSpec, StateSpec
from .validate import validate_definition

SPEC_SUFFIXES = (".yaml", ".yml")
_MIGRATION = re.compile(r"^migrate_from_(\d+)$")


class ModuleError(Exception):
    """A machine module cannot be loaded; ``problems`` lists every reason."""

    def __init__(self, source: Path | str, problems: Sequence[str]) -> None:
        self.source = str(source)
        self.problems = tuple(dict.fromkeys(problems))  # drop repeats, keep order
        lines = "\n".join(f"  - {p}" for p in self.problems)
        super().__init__(f"{self.source}:\n{lines}")


@dataclass(frozen=True)
class SpecSource:
    """A parsed spec and the files it refers to, before its hooks are imported."""

    path: Path
    spec: MachineSpec
    hooks_path: Path | None
    schema_path: Path | None
    digest: str  # what the machine is: normalised spec, hooks code and schema (see _digest)

    @property
    def key(self) -> tuple[str, int]:
        return (self.spec.machine, self.spec.version)


@dataclass(frozen=True)
class LoadedMachine:
    definition: MachineDefinition
    source: Path
    digest: str
    #: The spec as loaded, normalised (shorthands expanded), or None for definitions built in code.
    spec: Mapping[str, Any] | None = None

    @property
    def key(self) -> tuple[str, int]:
        return (self.definition.type, self.definition.version)


def find_spec_files(path: Path) -> list[Path]:
    """Spec files under ``path``: a spec file, a module folder, or a folder of module folders."""
    path = Path(path)
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise ModuleError(path, ["no such file or directory"])
    own = sorted(p for p in path.iterdir() if p.is_file() and p.suffix in SPEC_SUFFIXES)
    if own:
        return own
    return [
        p
        for folder in sorted(d for d in path.iterdir() if d.is_dir() and not d.name.startswith((".", "_")))
        for p in sorted(folder.iterdir())
        if p.is_file() and p.suffix in SPEC_SUFFIXES
    ]


def load_machine(path: Path) -> LoadedMachine:
    """Read, compile and validate one spec file."""
    return compile_source(read_source(path))


# Step 1: read -----------------------------------------------------------------------------


def read_source(path: Path) -> SpecSource:
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ModuleError(path, [f"cannot read spec: {exc}"]) from exc
    spec = parse_spec(raw, path)

    problems = []
    folder = path.parent
    hooks_path = schema_path = None
    if spec.hooks is not None:
        hooks_path = folder / f"{spec.hooks}.py"
        if not hooks_path.is_file():
            problems.append(f"hooks module {hooks_path.name} not found next to the spec")
    if spec.context_schema is not None:
        schema_path = folder / spec.context_schema
        if not schema_path.resolve().is_relative_to(folder.resolve()):
            problems.append(f"context_schema {spec.context_schema!r} must be inside the module folder")
        elif not schema_path.is_file():
            problems.append(f"context_schema {spec.context_schema!r} not found")
    if problems:
        raise ModuleError(path, problems)

    return SpecSource(path, spec, hooks_path, schema_path, _digest(spec, hooks_path, schema_path))


def _digest(spec: MachineSpec, hooks_path: Path | None, schema_path: Path | None) -> str:
    """A fingerprint of what the machine is, not of how its files are named or commented.

    It covers the normalised spec (without the names of the hooks and schema
    files) and the contents of those files, so copying ``order.yaml`` to
    ``order.v4.yaml`` with its hooks renamed to ``hooks_v4.py`` is still the same v4.
    """
    shape = spec.model_dump(mode="json", exclude={"hooks", "context_schema"})
    digest = hashlib.sha256(json.dumps(shape, sort_keys=True).encode())
    for extra in (hooks_path, schema_path):
        digest.update(b"\0" + (extra.read_bytes() if extra else b""))
    return digest.hexdigest()


class _SpecLoader(yaml.SafeLoader):
    """SafeLoader with YAML 1.2 booleans and no duplicate keys.

    PyYAML follows YAML 1.1, where ``on``, ``off``, ``yes`` and ``no`` are
    booleans; the ``on:`` key of every state would load as ``True``.
    """

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        self.flatten_mapping(node)
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            try:
                duplicate = key in seen
            except TypeError:
                continue  # unhashable; the base constructor reports it
            if duplicate:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping", node.start_mark, f"found duplicate key {key!r}", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep)


_BOOL = "tag:yaml.org,2002:bool"
_SpecLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != _BOOL]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_SpecLoader.add_implicit_resolver(_BOOL, re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))


def load_yaml(text: str | bytes) -> Any:
    return yaml.load(text, Loader=_SpecLoader)  # noqa: S506 - a SafeLoader subclass


def parse_spec(raw: str | bytes, source: Path | str = "<spec>") -> MachineSpec:
    try:
        data = load_yaml(raw)
    except yaml.YAMLError as exc:
        raise ModuleError(source, [f"invalid YAML: {exc}"]) from exc
    if not isinstance(data, dict):
        raise ModuleError(source, ["a spec must be a YAML mapping"])
    try:
        return MachineSpec.model_validate(data)
    except ValidationError as exc:
        raise ModuleError(source, [_pydantic_problem(err) for err in exc.errors()]) from exc


def _pydantic_problem(err: Mapping[str, Any]) -> str:
    loc = ".".join(str(part) for part in err["loc"])
    return f"{loc}: {err['msg']}" if loc else err["msg"]


# Step 2: compile ---------------------------------------------------------------------------


def compile_source(source: SpecSource) -> LoadedMachine:
    spec = source.spec
    hooks = _import_hooks(source) if source.hooks_path else None
    validate_context = _schema_validator(source) if source.schema_path else None
    compiler = _Compiler(spec, hooks)
    states = [compiler.state(name, s) for name, s in spec.states.items()]
    migrations = compiler.migrations()
    if compiler.problems:
        raise ModuleError(source.path, compiler.problems)
    try:
        definition = build_definition(
            machine=spec.machine,
            version=spec.version,
            initial=spec.initial,
            states=states,
            on_unhandled=spec.on_unhandled,
            initial_context=spec.initial_context,
            validate_context=validate_context,
            migrations=migrations,
        )
    except DefinitionError as exc:
        raise ModuleError(source.path, exc.problems) from exc
    problems = validate_definition(definition)
    if problems:
        raise ModuleError(source.path, problems)
    return LoadedMachine(definition, source.path, source.digest, spec.model_dump(mode="json", exclude_defaults=True))


def _import_hooks(source: SpecSource) -> ModuleType:
    """Import the hooks file as a new module object, so each version keeps its own functions."""
    assert source.hooks_path is not None
    name = f"_fsm_hooks_{source.spec.machine}_v{source.spec.version}_{source.digest[:12]}"
    if name in sys.modules:
        return sys.modules[name]
    module_spec = importlib.util.spec_from_file_location(name, source.hooks_path)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[name] = module
    try:
        module_spec.loader.exec_module(module)
    except Exception as exc:
        del sys.modules[name]
        raise ModuleError(
            source.path, [f"hooks module {source.hooks_path.name} failed to import: {type(exc).__name__}: {exc}"]
        ) from exc
    return module


def _schema_validator(source: SpecSource) -> Callable[[Mapping[str, Any]], None]:
    assert source.schema_path is not None
    name = source.schema_path.name
    try:
        schema = json.loads(source.schema_path.read_text())
    except (OSError, ValueError) as exc:
        raise ModuleError(source.path, [f"context_schema {name} is not valid JSON: {exc}"]) from exc
    cls = jsonschema.validators.validator_for(schema)
    try:
        cls.check_schema(schema)
    except jsonschema.SchemaError as exc:
        raise ModuleError(source.path, [f"context_schema {name} is not a valid JSON Schema: {exc.message}"]) from exc
    validator = cls(schema)

    def validate_context(ctx: Mapping[str, Any]) -> None:
        # jsonschema only treats a real dict as an "object".
        error = jsonschema.exceptions.best_match(validator.iter_errors(dict(ctx)))
        if error is not None:
            raise ValueError(f"{error.json_path}: {error.message}")

    return validate_context


class _Compiler:
    """Turns spec models into ``StateDef`` objects, resolving hook names in the hooks module."""

    def __init__(self, spec: MachineSpec, hooks: ModuleType | None) -> None:
        self.spec = spec
        self.hooks = hooks
        self.problems: list[str] = []

    def state(self, name: str, s: StateSpec) -> StateDef:
        return StateDef(
            name=name,
            states=[self.state(child, cs) for child, cs in s.states.items()],
            initial=s.initial,
            type=s.type,
            final=s.final,
            on={
                event: [
                    TransitionDef(
                        to=t.to,
                        guard=self.hook(t.guard, "guard", f"state {name!r}, event {event!r}") if t.guard else None,
                        actions=[self.hook(a, "action", f"state {name!r}, event {event!r}") for a in t.actions],
                    )
                    for t in transitions
                ]
                for event, transitions in s.on.items()
            },
            after=dict(s.after),
            entry=[self.hook(a, "action", f"entry of {name!r}") for a in s.entry],
            exit=[self.hook(a, "action", f"exit of {name!r}") for a in s.exit],
        )

    def hook(self, name: str, role: str, where: str) -> Hook:
        placeholder = Hook(name, _missing)
        if self.hooks is None:
            self.problems.append(f"{where}: {role} {name!r} needs a hooks module, and the spec names none")
            return placeholder
        fn = getattr(self.hooks, name, None)
        if fn is None:
            self.problems.append(f"{where}: {role} {name!r} is not defined in the hooks module")
            return placeholder
        if not callable(fn):
            self.problems.append(f"{where}: {role} {name!r} is not a function")
            return placeholder
        marked = getattr(fn, "__fsm_hook__", None)
        if marked != role:
            how = f"is decorated with @{marked}" if marked else "is not decorated"
            self.problems.append(f"{where}: {name!r} {how}; a {role} needs @{role}")
            return placeholder
        if not _accepts_two_args(fn):
            self.problems.append(f"{where}: {role} {name!r} must accept (ctx, event)")
            return placeholder
        return Hook(name, fn)

    def migrations(self) -> dict[int, Callable[..., Any]]:
        found: dict[int, Callable[..., Any]] = {}
        if self.hooks is None:
            return found
        for attr, fn in vars(self.hooks).items():
            match = _MIGRATION.match(attr)
            if not match:
                continue
            if not callable(fn) or not _accepts_two_args(fn):
                self.problems.append(f"{attr} must be a function accepting (configuration, ctx)")
                continue
            found[int(match.group(1))] = fn
        return found


def _accepts_two_args(fn: Callable[..., Any]) -> bool:
    try:
        inspect.signature(fn).bind(object(), object())
    except (TypeError, ValueError):
        return False
    return True


def _missing(*_: Any) -> Any:  # stands in for a hook that failed to resolve; never runs
    raise AssertionError("unresolved hook")
