"""Diagrams of machines and of the domain tree (``labfsm diagram``).

Per-machine diagrams come from python-statemachine itself: Mermaid always, Graphviz
DOT/SVG when ``pydot`` and the ``dot`` binary are installed (extra ``[diagrams]``). Without
Graphviz, SVG falls back to the UI's built-in renderer. The domain tree (parents, children
and peers, grouped by domain) is generated here.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence

from .machine import MachineSpec
from .runtime import build_meta
from .ui.diagram import render_svg

__all__ = ["graphviz_available", "machine_diagram", "tree_dot", "tree_mermaid", "tree_svg"]


def graphviz_available() -> bool:
    """Whether pydot and the Graphviz ``dot`` binary are both installed."""
    import importlib.util

    return importlib.util.find_spec("pydot") is not None and shutil.which("dot") is not None


def machine_diagram(spec: MachineSpec, fmt: str) -> str:
    """Diagram of one machine in ``fmt``: ``mermaid``, ``dot`` or ``svg``.

    Args:
        spec: The machine.
        fmt: ``"mermaid"``, ``"dot"`` or ``"svg"``.
    """
    if fmt == "mermaid":
        return format(spec.cls, "mermaid")
    if fmt == "dot":
        if not graphviz_available():
            raise RuntimeError("DOT output needs pydot and Graphviz: pip install pydot")
        return format(spec.cls, "dot")
    if fmt == "svg":
        if graphviz_available():
            from statemachine.contrib.diagram import DotGraphMachine

            graph = DotGraphMachine(spec.cls).get_graph()  # type: ignore[no-untyped-call]
            return bytes(graph.create_svg()).decode()
        return render_svg(build_meta(spec.full_name, spec.cls))
    raise ValueError(f"unknown diagram format {fmt!r}")


def _edges(specs: Sequence[MachineSpec]) -> list[tuple[str, str, str]]:
    edges = []
    for spec in specs:
        for rel in spec.cls.fsm_relationships.values():
            for target in rel.names:
                edges.append((spec.full_name, target, "peer" if rel.kind == "peer" else "child"))
    return edges


def _node_id(name: str) -> str:
    return "n_" + "".join(c if c.isalnum() else "_" for c in name)


def tree_mermaid(specs: Sequence[MachineSpec]) -> str:
    """Mermaid flowchart of the tree: domains as subgraphs, children solid, peers dotted.

    Args:
        specs: Every machine of the tree.
    """
    names = {s.full_name for s in specs} | {t for _, t, _ in _edges(specs)}
    by_domain: dict[str, list[str]] = {}
    for n in sorted(names):
        by_domain.setdefault(n.split("::", 1)[0], []).append(n)
    lines = ["flowchart TD"]
    for domain, members in by_domain.items():
        lines.append(f"    subgraph {domain}")
        for n in members:
            lines.append(f'        {_node_id(n)}["{n.split("::", 1)[1]}"]')
        lines.append("    end")
    for src, dst, kind in _edges(specs):
        arrow = "-.->" if kind == "peer" else "-->"
        lines.append(f"    {_node_id(src)} {arrow} {_node_id(dst)}")
    return "\n".join(lines) + "\n"


def tree_dot(specs: Sequence[MachineSpec]) -> str:
    """Graphviz DOT source of the tree.

    Args:
        specs: Every machine of the tree.
    """
    names = {s.full_name for s in specs} | {t for _, t, _ in _edges(specs)}
    by_domain: dict[str, list[str]] = {}
    for n in sorted(names):
        by_domain.setdefault(n.split("::", 1)[0], []).append(n)
    lines = ["digraph tree {", "  rankdir=TB; node [shape=box, style=rounded];"]
    for domain, members in by_domain.items():
        lines.append(f'  subgraph cluster_{_node_id(domain)} {{ label="{domain}";')
        for n in members:
            lines.append(f'    {_node_id(n)} [label="{n.split("::", 1)[1]}"];')
        lines.append("  }")
    for src, dst, kind in _edges(specs):
        style = " [style=dashed]" if kind == "peer" else ""
        lines.append(f"  {_node_id(src)} -> {_node_id(dst)}{style};")
    lines.append("}")
    return "\n".join(lines) + "\n"


def tree_svg(specs: Sequence[MachineSpec]) -> str:
    """SVG of the tree (Graphviz when available, else a simple layered layout).

    Args:
        specs: Every machine of the tree.
    """
    if shutil.which("dot"):
        result = subprocess.run(
            ["dot", "-Tsvg"], input=tree_dot(specs), capture_output=True, text=True, check=True
        )
        return result.stdout
    names = sorted({s.full_name for s in specs} | {t for _, t, _ in _edges(specs)})
    children: dict[str, list[str]] = {n: [] for n in names}
    has_parent: set[str] = set()
    for src, dst, kind in _edges(specs):
        if kind == "child":
            children[src].append(dst)
            has_parent.add(dst)
    level: dict[str, int] = {}

    def place(n: str, depth: int) -> None:
        if level.get(n, -1) >= depth or depth > len(names):
            return
        level[n] = depth
        for c in children[n]:
            place(c, depth + 1)

    for n in names:
        if n not in has_parent:
            place(n, 0)
    for n in names:
        level.setdefault(n, 0)
    rows: dict[int, list[str]] = {}
    for n in names:
        rows.setdefault(level[n], []).append(n)
    w, h, gx, gy = 140, 34, 20, 60
    pos = {
        n: (20 + i * (w + gx), 20 + lv * (h + gy))
        for lv, ns in rows.items()
        for i, n in enumerate(ns)
    }
    width = 40 + max(len(ns) for ns in rows.values()) * (w + gx)
    height = 40 + (max(rows) + 1) * (h + gy)
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        'font-family="sans-serif" font-size="11"><defs><marker id="a" viewBox="0 0 10 10" '
        'refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">'
        '<path d="M0,0L10,5L0,10z"/></marker></defs>'
    ]
    for src, dst, kind in _edges(specs):
        (x1, y1), (x2, y2) = pos[src], pos[dst]
        dash = ' stroke-dasharray="4 3"' if kind == "peer" else ""
        out.append(
            f'<line x1="{x1 + w / 2}" y1="{y1 + h}" x2="{x2 + w / 2}" y2="{y2}" '
            f'stroke="#64748b"{dash} marker-end="url(#a)"/>'
        )
    for n, (x, y) in pos.items():
        out.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="#f1f5f9" '
            f'stroke="#475569"/><text x="{x + w / 2}" y="{y + 21}" '
            f'text-anchor="middle">{n}</text>'
        )
    out.append("</svg>")
    return "".join(out)
