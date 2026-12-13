"""Web UI server (filled in by the UI phase)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


async def serve_ui(
    runtime: Any, host: str, port: int, local_port: int, panels: Path | None
) -> list[Any]:
    """Start the overview and local UI servers."""
    raise NotImplementedError("the web UI is not available yet")
