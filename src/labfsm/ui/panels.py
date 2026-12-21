"""Panel layout DSL (level 2 of UI customisation) and HTML panel loading (level 3).

Declare a ``Panel`` class inside a machine to replace its generated panel::

    class PowerSupply(DistributedStateMachine, domain="PSU"):
        class Panel:
            title = "Bench PSU"
            layout = [
                Row(Big("voltage"), Big("current")),
                Row(Input("v_set"), Buttons()),
                Trend("voltage", "current", span="10m"),
            ]
            hide = ["raw_status"]

The layout is serialised into the machine's metadata, so any UI connected to the bus can
render it — the UI process does not need to import the machine's module. This module has
no dependency on FastAPI.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "Big",
    "Buttons",
    "Col",
    "Diagram",
    "Html",
    "Input",
    "Row",
    "Select",
    "StateBadge",
    "Toggle",
    "Trend",
    "Value",
    "Widget",
    "load_html_panels",
    "parse_span",
    "serialise_panel",
]


class Widget:
    """Base class of layout widgets."""

    kind = "widget"

    def to_dict(self) -> dict[str, Any]:
        """JSON-able form."""
        raise NotImplementedError


@dataclass
class _Container(Widget):
    """Base of :class:`Row` and :class:`Col`."""

    children: list[Widget] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """JSON-able form, children included."""
        return {"kind": self.kind, "children": [c.to_dict() for c in self.children]}


class Row(_Container):
    """Lay children out horizontally."""

    kind = "row"

    def __init__(self, *children: Widget) -> None:
        """
        Args:
            *children: The widgets, left to right.
        """
        super().__init__(list(children))


class Col(_Container):
    """Lay children out vertically."""

    kind = "col"

    def __init__(self, *children: Widget) -> None:
        """
        Args:
            *children: The widgets, top to bottom.
        """
        super().__init__(list(children))


@dataclass
class _ParamWidget(Widget):
    """Base of the widgets that show one parameter.

    Args:
        param: Parameter name.
        label: Text shown next to the value (default: the parameter name).
        format: printf-style format of a numeric value, e.g. ``"%.2f"``.
    """

    param: str
    label: str | None = None
    format: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """JSON-able form."""
        return {"kind": self.kind, "param": self.param, "label": self.label, "format": self.format}


class Big(_ParamWidget):
    """A parameter shown large.

    Args:
        param: Parameter name.
        label: Text shown next to the value (default: the parameter name).
        format: printf-style format of a numeric value, e.g. ``"%.2f"``.
    """

    kind = "big"


class Value(_ParamWidget):
    """A parameter shown as a compact value with unit.

    Args:
        param: Parameter name.
        label: Text shown next to the value (default: the parameter name).
        format: printf-style format of a numeric value, e.g. ``"%.2f"``.
    """

    kind = "value"


class Input(_ParamWidget):
    """A Setting input with range validation.

    Args:
        param: Parameter name.
        label: Text shown next to the value (default: the parameter name).
        format: printf-style format of a numeric value, e.g. ``"%.2f"``.
    """

    kind = "input"


class Toggle(_ParamWidget):
    """A boolean Setting toggle.

    Args:
        param: Parameter name.
        label: Text shown next to the value (default: the parameter name).
        format: printf-style format of a numeric value, e.g. ``"%.2f"``.
    """

    kind = "toggle"


class Select(_ParamWidget):
    """An enum Setting select.

    Args:
        param: Parameter name.
        label: Text shown next to the value (default: the parameter name).
        format: printf-style format of a numeric value, e.g. ``"%.2f"``.
    """

    kind = "select"


@dataclass
class Buttons(Widget):
    """Buttons for the allowed events (optionally restricted with ``only``).

    Args:
        only: Events to show buttons for (default: every event).
    """

    only: Sequence[str] | None = None
    kind = "buttons"

    def to_dict(self) -> dict[str, Any]:
        """JSON-able form."""
        return {"kind": self.kind, "only": list(self.only) if self.only else None}


class Trend(Widget):
    """Mini trend of one or more parameters over ``span`` (e.g. ``"10m"``)."""

    kind = "trend"

    def __init__(self, *params: str, span: str = "5m") -> None:
        """
        Args:
            *params: Names of the parameters to plot.
            span: Time window, as :func:`parse_span` reads it.
        """
        self.params = list(params)
        self.span = span
        parse_span(span)

    def to_dict(self) -> dict[str, Any]:
        """JSON-able form, with the span in seconds."""
        return {
            "kind": self.kind,
            "params": self.params,
            "span": self.span,
            "seconds": parse_span(self.span),
        }


@dataclass
class StateBadge(Widget):
    """The machine's state, colour coded."""

    kind = "state"

    def to_dict(self) -> dict[str, Any]:
        """JSON-able form."""
        return {"kind": self.kind}


@dataclass
class Diagram(Widget):
    """The machine diagram with the current state highlighted."""

    kind = "diagram"

    def to_dict(self) -> dict[str, Any]:
        """JSON-able form."""
        return {"kind": self.kind}


@dataclass
class Html(Widget):
    """Raw HTML (may contain ``<sm-*>`` custom elements).

    Args:
        raw: The HTML source.
    """

    raw: str
    kind = "html"

    def to_dict(self) -> dict[str, Any]:
        """JSON-able form."""
        return {"kind": self.kind, "raw": self.raw}


def parse_span(span: str) -> float:
    """``"90s"``, ``"10m"``, ``"2h"`` -> seconds.

    Args:
        span: A number followed by ``s``, ``m``, ``h`` or nothing (seconds).
    """
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*", span)
    if not m:
        raise ValueError(f"bad span {span!r} (use e.g. 30s, 10m, 1h)")
    n = float(m.group(1))
    return n * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


def serialise_panel(panel_cls: type) -> dict[str, Any]:
    """Turn a machine's nested ``Panel`` class into a JSON-able dict.

    Args:
        panel_cls: The ``Panel`` class, with optional ``title``, ``layout`` and ``hide``.
    """
    layout = getattr(panel_cls, "layout", None)
    return {
        "title": getattr(panel_cls, "title", None),
        "layout": [w.to_dict() for w in layout] if layout else None,
        "hide": list(getattr(panel_cls, "hide", []) or []),
    }


def load_html_panels(directory: str | Path) -> dict[str, str]:
    """Read every ``*.html`` file of a panels directory: ``{stem: source}``.

    Args:
        directory: The directory; a missing one gives ``{}``.
    """
    path = Path(directory)
    if not path.is_dir():
        return {}
    return {p.stem: p.read_text(encoding="utf-8") for p in sorted(path.glob("*.html"))}
