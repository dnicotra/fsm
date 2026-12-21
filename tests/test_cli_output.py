"""CLI output on streams that are not UTF-8 (Windows pipes and redirects use cp1252)."""

from __future__ import annotations

import io
import sys

import pytest

from labfsm import cli


def test_unit_symbols_and_tree_lines_degrade_to_ascii(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="cp1252", newline="\n", write_through=True)
    monkeypatch.setattr(sys, "stdout", out)
    assert not cli.can_encode("└")
    cli.make_output_safe()
    print("sim_load = 10 Ω, bias 3 µA at 4 °C, └─ child")  # would raise UnicodeEncodeError
    text = raw.getvalue().decode("cp1252")
    # cp1252 has µ and °: they stay; Ω and the box line do not
    assert "10 Ohm" in text and "3 µA" in text and "4 °C" in text and "?? child" in text


def test_utf8_streams_are_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="utf-8", newline="\n", write_through=True)
    monkeypatch.setattr(sys, "stdout", out)
    cli.make_output_safe()
    assert out.errors == "strict"
    print("└─ 10 Ω")
    assert raw.getvalue().decode() == "└─ 10 Ω\n"
