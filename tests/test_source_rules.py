"""Rules about the library's own source code."""

from __future__ import annotations

from .conftest import ROOT


def test_no_asyncio_wait_for() -> None:
    """``asyncio.wait_for`` on Python 3.11 can turn a cancellation that lands at its
    timeout into a ``TimeoutError``. A loop that ignores timeouts then never stops: the
    scheduler hung ``host.stop()`` that way, and CI's 3.11 job with it. Use
    ``async with asyncio.timeout(...)``, which handles cancellation correctly."""
    offenders = [
        f"{path.relative_to(ROOT)}:{n}"
        for path in sorted((ROOT / "src" / "labfsm").rglob("*.py"))
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "asyncio.wait_for(" in line and not line.lstrip().startswith("#")
    ]
    assert offenders == []
