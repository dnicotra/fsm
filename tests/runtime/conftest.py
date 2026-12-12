"""Every runtime test runs twice: on the in-memory store and on SQLite."""

import pytest

from . import helpers


@pytest.fixture(autouse=True, params=["memory", "sqlite"])
def backend(request, tmp_path, monkeypatch):
    monkeypatch.setattr(helpers, "BACKEND", request.param)
    monkeypatch.setattr(helpers, "DATA_DIR", tmp_path)
    return request.param
