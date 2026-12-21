"""A small, dependency-free SVG renderer for machine diagrams (used by the UI).

States are laid out in columns by distance from the initial state; each state is a
``<g class="sm-st" data-state="ID">`` so the browser can highlight the active one by toggling
a CSS class. For publication-quality diagrams use ``labfsm diagram`` (Graphviz).
"""

from __future__ import annotations

import html
import math
from collections import deque

from ..messages import MachineMeta

__all__ = ["render_svg"]

BOX_W, BOX_H, COL_GAP, ROW_GAP, PAD = 120, 36, 70, 26, 20


def _layers(meta: MachineMeta) -> dict[str, int]:
    start = meta.initial or (meta.states[0] if meta.states else None)
    depth: dict[str, int] = {}
    if start is not None:
        depth[start] = 0
        queue = deque([start])
        while queue:
            s = queue.popleft()
            for src, _, dst in meta.transitions:
                if src == s and dst not in depth:
                    depth[dst] = depth[s] + 1
                    queue.append(dst)
    deepest = max(depth.values(), default=-1)
    for s in meta.states:
        if s not in depth:
            deepest += 1
            depth[s] = deepest
    return depth


def render_svg(meta: MachineMeta) -> str:
    """SVG source of ``meta``'s state diagram.

    Args:
        meta: The machine's metadata.
    """
    depth = _layers(meta)
    columns: dict[int, list[str]] = {}
    for s in meta.states:
        columns.setdefault(depth[s], []).append(s)
    pos: dict[str, tuple[float, float]] = {}
    for col, states in columns.items():
        for row, s in enumerate(states):
            pos[s] = (PAD + col * (BOX_W + COL_GAP), PAD + 18 + row * (BOX_H + ROW_GAP))
    width = PAD * 2 + (max(columns, default=0) + 1) * (BOX_W + COL_GAP) - COL_GAP
    height = PAD * 2 + 36 + max((len(v) for v in columns.values()), default=1) * (BOX_H + ROW_GAP)
    auto = set(meta.automatic)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" class="sm-diagram" viewBox="0 0 {width} '
        f'{height}" width="{width}" height="{height}" font-family="sans-serif" font-size="11">',
        "<defs><marker id='arr' viewBox='0 0 10 10' refX='9' refY='5' markerWidth='7' "
        "markerHeight='7' orient='auto-start-reverse'><path d='M0,0L10,5L0,10z' "
        "fill='currentColor'/></marker></defs>",
    ]
    # merge labels of parallel edges
    edges: dict[tuple[str, str], list[str]] = {}
    for src, ev, dst in meta.transitions:
        if src in pos and dst in pos:
            edges.setdefault((src, dst), []).append(ev)
    for (src, dst), events in edges.items():
        label = html.escape(", ".join(dict.fromkeys(events)))
        cls = "sm-edge auto" if any(e in auto for e in events) else "sm-edge"
        x1, y1 = pos[src]
        x2, y2 = pos[dst]
        if src == dst:
            cx, cy = x1 + BOX_W / 2, y1
            parts.append(
                f'<g class="{cls}"><path d="M{cx - 15},{cy} C{cx - 25},{cy - 30} {cx + 25},'
                f'{cy - 30} {cx + 15},{cy}" fill="none" stroke="currentColor" '
                f'marker-end="url(#arr)"/><text x="{cx}" y="{cy - 26}" text-anchor="middle">'
                f"{label}</text></g>"
            )
            continue
        ax, ay = x1 + BOX_W / 2, y1 + BOX_H / 2
        bx, by = x2 + BOX_W / 2, y2 + BOX_H / 2
        backwards = (src, dst) in edges and (dst, src) in edges and src > dst
        dx, dy = bx - ax, by - ay
        dist = math.hypot(dx, dy) or 1
        # clip the centre-to-centre segment to both box borders
        hw, hh = BOX_W / 2, BOX_H / 2
        t = min(hw / abs(dx) if dx else math.inf, hh / abs(dy) if dy else math.inf)
        sx, sy = ax + dx * t, ay + dy * t
        ex, ey = bx - dx * t, by - dy * t
        bend = 22 if backwards or depth[dst] <= depth[src] else 0
        mx = (sx + ex) / 2 - dy / dist * bend
        my = (sy + ey) / 2 + dx / dist * bend
        parts.append(
            f'<g class="{cls}"><path d="M{sx:.1f},{sy:.1f} Q{mx:.1f},{my:.1f} {ex:.1f},{ey:.1f}" '
            f'fill="none" stroke="currentColor" marker-end="url(#arr)"/>'
            f'<text x="{mx:.1f}" y="{my - 4:.1f}" text-anchor="middle">{label}</text></g>'
        )
    for s in meta.states:
        x, y = pos[s]
        name = html.escape(s)
        initial = " initial" if s == meta.initial else ""
        parts.append(
            f'<g class="sm-st{initial}" data-state="{name}"><rect x="{x}" y="{y}" '
            f'width="{BOX_W}" height="{BOX_H}" rx="8"/><text x="{x + BOX_W / 2}" '
            f'y="{y + BOX_H / 2 + 4}" text-anchor="middle">{name}</text></g>'
        )
    parts.append("</svg>")
    return "".join(parts)
