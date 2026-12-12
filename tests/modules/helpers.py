"""Write machine modules into a temporary folder."""

from __future__ import annotations

import textwrap
from pathlib import Path

LAMP_SPEC = textwrap.dedent("""
    machine: lamp
    version: 1
    initial: off
    hooks: hooks
    states:
      off:
        on:
          toggle: { to: on, guard: has_power }
      on:
        on:
          toggle: off
""")

LAMP_HOOKS = textwrap.dedent("""
    from fsm import guard

    @guard
    def has_power(ctx, event):
        return ctx.get("power", True)
""")


def write_module(
    root: Path,
    name: str,
    spec: str,
    hooks: str | None = None,
    *,
    spec_file: str | None = None,
    files: dict[str, str] | None = None,
) -> Path:
    """Create ``root/name/`` with a spec (and optional hooks and other files); return the spec path."""
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    spec_path = folder / (spec_file or f"{name}.yaml")
    spec_path.write_text(textwrap.dedent(spec))
    if hooks is not None:
        (folder / "hooks.py").write_text(textwrap.dedent(hooks))
    for file_name, content in (files or {}).items():
        (folder / file_name).write_text(textwrap.dedent(content))
    return spec_path
