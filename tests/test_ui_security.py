"""Cross-site protection of the web UI.

A web page open in a browser on the lab PC must not be able to drive the machines:

* cross-site request forgery — a page on another site posts a form to the local view;
* cross-site WebSocket hijacking — a page opens ``ws://127.0.0.1:8081/ws`` (WebSockets
  ignore the same-origin policy) and sends commands;
* DNS rebinding — a page on ``evil.example`` re-points its own name at ``127.0.0.1``,
  so that its requests to the local view count as same-origin.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import websockets
from websockets.exceptions import InvalidStatus

from labfsm import DomainRuntime
from labfsm.transport.memory import MemoryBus
from labfsm.ui.app import UIServers, serve_ui

from .conftest import LAB_DIR, _free_port

EVIL = "http://evil.example"


@pytest.fixture
async def ui(tmp_path: Path) -> AsyncIterator[UIServers]:
    import lab

    panels = tmp_path / "panels"
    shutil.copytree(LAB_DIR / "panels", panels)
    runtime = DomainRuntime(MemoryBus().transport(), lab.MACHINES, hb_interval=0.2)
    await runtime.start()
    servers = await serve_ui(
        runtime,
        "127.0.0.1",
        _free_port(),
        _free_port(),
        panels,
        allowed_origins=["https://lab.example.org"],
    )
    try:
        yield servers
    finally:
        await servers.stop()
        await runtime.stop()


def local_base(ui: UIServers) -> str:
    return f"http://127.0.0.1:{ui.local_address[1]}"


def overview_base(ui: UIServers) -> str:
    return f"http://127.0.0.1:{ui.overview_address[1]}"


async def local_token(http: httpx.AsyncClient, ui: UIServers) -> str:
    page = (await http.get(local_base(ui) + "/local")).text
    m = re.search(r'"X-FSM-Token": "([^"]+)"', page)
    assert m, "the local page carries its CSRF token"
    return m.group(1)


FORCE = {"machine": "PSU::PowerSupply", "action": "force_state", "state": "fault"}


async def test_cross_site_form_post_is_refused(ui: UIServers) -> None:
    async with httpx.AsyncClient() as http:
        token = await local_token(http, ui)
        url = local_base(ui) + "/local/action"
        # a form on another site: wrong Origin (even with a stolen token), or no token
        r = await http.post(url, data=FORCE, headers={"Origin": EVIL, "X-FSM-Token": token})
        assert r.status_code == 403
        r = await http.post(url, data=FORCE, headers={"Origin": local_base(ui)})
        assert r.status_code == 403
        r = await http.post(url, data=FORCE)
        assert r.status_code == 403
        assert ui.bridge.runtime is not None
        assert ui.bridge.runtime.host("PSU::PowerSupply").state == "off"
        # the local page itself: same origin, with its token
        r = await http.post(
            url, data=FORCE, headers={"Origin": local_base(ui), "X-FSM-Token": token}
        )
        assert r.status_code == 200 and "forced to fault" in r.text


async def test_dns_rebinding_is_refused(ui: UIServers) -> None:
    """The local view answers only to loopback names: a rebound name gets nothing."""
    async with httpx.AsyncClient() as http:
        for host in ("evil.example", f"evil.example:{ui.local_address[1]}"):
            r = await http.get(local_base(ui) + "/local", headers={"Host": host})
            assert r.status_code == 403
        for host in ("127.0.0.1", "localhost", "[::1]"):
            r = await http.get(
                local_base(ui) + "/local", headers={"Host": f"{host}:{ui.local_address[1]}"}
            )
            assert r.status_code == 200


@pytest.mark.parametrize("which", ["local", "overview"])
async def test_cross_site_websocket_is_refused(ui: UIServers, which: str) -> None:
    base = local_base(ui) if which == "local" else overview_base(ui)
    url = base.replace("http", "ws") + "/ws"
    with pytest.raises(InvalidStatus) as err:
        await websockets.connect(url, origin=EVIL)  # type: ignore[arg-type]
    assert err.value.response.status_code == 403
    # same origin (the UI's own pages), and clients that are not browsers (no Origin)
    for origin in (base, None):
        ws = await websockets.connect(url, origin=origin)  # type: ignore[arg-type]
        await ws.close()


async def test_configured_origin_is_accepted(ui: UIServers) -> None:
    """Behind a reverse proxy the browser's Origin is the proxy's: allow it explicitly."""
    url = overview_base(ui).replace("http", "ws") + "/ws"
    ws = await websockets.connect(url, origin="https://lab.example.org")  # type: ignore[arg-type]
    await ws.close()


# -- guards against accidents (not authentication) --------------------------------------------


async def ws_call(ws: object, op: str, **fields: object) -> dict[str, object]:
    import json

    await ws.send(json.dumps({"op": op, "id": 1, **fields}))  # type: ignore[attr-defined]
    while True:
        m = json.loads(await ws.recv())  # type: ignore[attr-defined]
        if m.get("t") == "reply" and m.get("id") == 1:
            return m  # type: ignore[no-any-return]


async def hello(ws: object) -> dict[str, object]:
    import json

    while True:
        m = json.loads(await ws.recv())  # type: ignore[attr-defined]
        if m.get("t") == "hello":
            return m  # type: ignore[no-any-return]


async def test_each_browser_starts_under_its_own_name(ui: UIServers) -> None:
    """Not one shared ``ui@<server>`` name: then ownership taken in one browser would let
    every other browser operate too."""
    ws = await websockets.connect(overview_base(ui).replace("http", "ws") + "/ws")
    try:
        assert (await hello(ws))["user"] == "ui@127.0.0.1"
    finally:
        await ws.close()


async def test_read_only_overview(tmp_path: Path) -> None:
    import lab

    runtime = DomainRuntime(MemoryBus().transport(), lab.MACHINES, hb_interval=0.2)
    await runtime.start()
    ui = await serve_ui(runtime, "127.0.0.1", _free_port(), _free_port(), read_only=True)
    try:
        ws = await websockets.connect(overview_base(ui).replace("http", "ws") + "/ws")
        try:
            assert (await hello(ws))["read_only"] is True
            r = await ws_call(ws, "send", name="PSU::PowerSupply", event="switch_on")
            assert r["ok"] is False and "read-only" in str(r["error"])
            r = await ws_call(ws, "take", name="PSU::PowerSupply")
            assert r["ok"] is False
            assert (await ws_call(ws, "names"))["ok"] is True  # watching is fine
        finally:
            await ws.close()
        # the local expert view on the PC itself is not affected
        local = await websockets.connect(local_base(ui).replace("http", "ws") + "/ws")
        try:
            assert (await hello(local))["read_only"] is False
            r = await ws_call(local, "send", name="PSU::PowerSupply", event="switch_on")
            assert r["ok"] is True
        finally:
            await local.close()
        assert runtime.host("PSU::PowerSupply").state == "on"
    finally:
        await ui.stop()
        await runtime.stop()
