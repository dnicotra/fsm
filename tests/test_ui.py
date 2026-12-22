"""Web UI tests: HTTP + WebSocket against real servers, plus a Playwright browser test."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets
from statemachine import State

from labfsm import DistributedStateMachine, DomainRuntime, Monitored, reads
from labfsm.readers import reader_state
from labfsm.transport.memory import MemoryBus
from labfsm.ui.app import UIServers, serve_ui

from .conftest import LAB_DIR, _free_port
from .helpers import eventually


@pytest.fixture
async def ui(tmp_path: Path) -> AsyncIterator[UIServers]:
    """The example lab in one runtime with its UI; panels copied to a temp dir."""
    import lab

    panels = tmp_path / "panels"
    shutil.copytree(LAB_DIR / "panels", panels)
    runtime = DomainRuntime(MemoryBus().transport(), lab.MACHINES, hb_interval=0.2)
    await runtime.start()
    servers = await serve_ui(runtime, "127.0.0.1", _free_port(), _free_port(), panels)
    servers.bridge.reload_interval = 0.05
    try:
        yield servers
    finally:
        await servers.stop()
        await runtime.stop()


def base(servers: UIServers, local: bool = False) -> str:
    host, port = servers.local_address if local else servers.overview_address
    return f"http://{host}:{port}"


class WS:
    """A tiny client for the bridge protocol."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.inbox: list[dict[str, Any]] = []
        self.next = 1

    @classmethod
    async def open(cls, servers: UIServers, local: bool = False) -> WS:
        url = base(servers, local).replace("http", "ws") + "/ws"
        ws = cls(await websockets.connect(url))
        hello = await ws.recv(lambda m: m["t"] == "hello")
        assert hello["local"] is local
        return ws

    async def recv(self, pred: Any, timeout: float = 5.0) -> dict[str, Any]:
        for i, m in enumerate(self.inbox):
            if pred(m):
                return self.inbox.pop(i)
        async with asyncio.timeout(timeout):
            while True:
                m = json.loads(await self.conn.recv())
                if pred(m):
                    return m
                self.inbox.append(m)

    async def call(self, op: str, **fields: Any) -> dict[str, Any]:
        rid = self.next
        self.next += 1
        await self.conn.send(json.dumps({"op": op, "id": rid, **fields}))
        return await self.recv(lambda m: m["t"] == "reply" and m["id"] == rid)

    async def close(self) -> None:
        await self.conn.close()


async def test_local_view_is_loopback_only(ui: UIServers) -> None:
    host, _ = ui.local_address
    assert host == "127.0.0.1"
    async with httpx.AsyncClient() as http:
        assert (await http.get(base(ui) + "/local")).status_code == 404
        assert (await http.get(base(ui, local=True) + "/local")).status_code == 200
    # if this machine has a non-loopback address, the local port is not reachable on it
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("10.255.255.255", 1))
        lan_ip = probe.getsockname()[0]
        probe.close()
    except OSError:
        lan_ip = None
    if lan_ip and not lan_ip.startswith("127."):
        with pytest.raises(OSError), socket.create_connection((lan_ip, ui.local_address[1]), 1):
            pass


async def test_buttons_follow_allowed_events(ui: UIServers) -> None:
    ws = await WS.open(ui)
    try:
        await ws.call("sub", names=["PSU::PowerSupply"])
        m = await ws.recv(lambda m: m["t"] == "machine" and m["name"] == "PSU::PowerSupply")
        assert m["state"] == "off" and m["allowed"] == ["switch_on"]
        assert m["meta"]["panel"]["title"] == "Bench PSU"
        reply = await ws.call("send", name="PSU::PowerSupply", event="switch_on")
        assert reply["ok"] and reply["result"] == "on"
        st = await ws.recv(lambda m: m["t"] == "state" and m["state"] == "on")
        # the library lists the automatic "trip" too; buttons leave automatic events out
        auto = set(m["meta"]["automatic"])
        assert [e for e in st["allowed"] if e not in auto] == ["switch_off"]
        assert "trip" in st["allowed"]
        reply = await ws.call("send", name="PSU::PowerSupply", event="reset")
        assert not reply["ok"] and reply["error_type"] == "TransitionNotAllowed"
    finally:
        await ws.close()


async def test_setting_rejects_out_of_range(ui: UIServers) -> None:
    ws = await WS.open(ui)
    try:
        reply = await ws.call("set", name="PSU::PowerSupply", param="v_set", value=99)
        assert not reply["ok"] and reply["error_type"] == "SettingRejected"
        assert "outside range" in reply["error"]
        reply = await ws.call("set", name="PSU::PowerSupply", param="v_set", value=12)
        assert reply["ok"] and reply["result"] == 12.0
    finally:
        await ws.close()


async def test_overview_cannot_use_expert_actions(ui: UIServers) -> None:
    ws = await WS.open(ui)
    local = await WS.open(ui, local=True)
    try:
        reply = await ws.call(
            "control", name="PSU::PowerSupply", action="force_state", kwargs={"state": "fault"}
        )
        assert not reply["ok"] and reply["error_type"] == "PermissionError"
        reply = await ws.call("take", name="PSU::PowerSupply", force=True)
        assert not reply["ok"]
        reply = await local.call(
            "control", name="PSU::PowerSupply", action="force_state", kwargs={"state": "fault"}
        )
        assert reply["ok"]
    finally:
        await ws.close()
        await local.close()


async def test_ownership_through_the_ui(ui: UIServers) -> None:
    alice = await WS.open(ui)
    bob = await WS.open(ui)
    try:
        await alice.call("user", user="alice")
        await bob.call("user", user="bob")
        assert (await alice.call("take", name="LAB::Measurement"))["ok"]
        await asyncio.sleep(0.2)
        reply = await bob.call("send", name="PSU::PowerSupply", event="switch_on")
        assert not reply["ok"] and reply["error_type"] == "NotOwner"
        assert (await alice.call("send", name="PSU::PowerSupply", event="switch_on"))["ok"]
        assert (await alice.call("release", name="LAB::Measurement"))["ok"]
    finally:
        await alice.close()
        await bob.close()


async def test_panels_override_and_overview_synoptic(ui: UIServers) -> None:
    async with httpx.AsyncClient() as http:
        root = (await http.get(base(ui) + "/")).text
        assert "Cryo bench" in root and "<sm-include" in root  # the lab's overview.html
        tree = (await http.get(base(ui) + "/tree")).text
        assert 'data-machine="LAB::Measurement"' in tree
        chiller = (await http.get(base(ui) + "/m/TEMP::Chiller")).text
        assert "Chiller (custom panel)" in chiller  # level 3 overrides the generated panel
        psu = (await http.get(base(ui) + "/m/PSU::PowerSupply")).text
        assert '<sm-machine machine="PSU::PowerSupply">' in psu  # level 2 (Panel layout)
        frag = (await http.get(base(ui) + "/fragment/machine/TEMP::Chiller")).text
        assert 'for="TEMP::Chiller"' in frag
        svg = await http.get(base(ui) + "/diagram/PSU::PowerSupply.svg")
        assert svg.headers["content-type"].startswith("image/svg+xml")
        assert 'data-state="fault"' in svg.text
        include = await http.get(base(ui) + "/panels/hv_row.html")
        assert "$ch" in include.text
        assert (await http.get(base(ui) + "/panels/../lab.py")).status_code == 404
        assert (await http.get(base(ui) + "/m/NOPE::x")).status_code == 404


async def test_hot_reload(ui: UIServers) -> None:
    ws = await WS.open(ui)
    try:
        assert ui.bridge.panels_dir is not None
        path = ui.bridge.panels_dir / "chiller.html"
        await asyncio.sleep(0.05)
        path.write_text(path.read_text().replace("Chiller (custom panel)", "Edited chiller"))
        msg = await ws.recv(lambda m: m["t"] == "reload", timeout=3)
        assert msg["panels"] == ["chiller"]
        async with httpx.AsyncClient() as http:
            assert "Edited chiller" in (await http.get(base(ui) + "/m/TEMP::Chiller")).text
        (ui.bridge.panels_dir / "extra.html").write_text("<sm-panel title='new one'></sm-panel>")
        await ws.recv(lambda m: m["t"] == "reload" and m["panels"] == ["extra"], timeout=3)
        async with httpx.AsyncClient() as http:
            assert "new one" in (await http.get(base(ui) + "/p/extra")).text
    finally:
        await ws.close()


async def test_local_view_shows_the_stats_of_each_parameters_reader() -> None:
    class Board(DistributedStateMachine, domain="BRD"):
        idle = State(initial=True, final=True)
        online = Monitored(bool)
        label = Monitored(str)
        total = Monitored(int, every=None)

        @reads(online, label, every=77.0)
        def read_board(self) -> tuple[bool, str]:
            return True, "b0"

    runtime = DomainRuntime(MemoryBus().transport(), [Board], hb_interval=0.2)
    await runtime.start()
    servers = await serve_ui(runtime, "127.0.0.1", _free_port(), _free_port(), None)
    try:
        machine = runtime.machine("BRD::Board")
        await eventually(lambda: reader_state(machine, "read_board").polls == 1)
        async with httpx.AsyncClient(base_url=base(servers, local=True)) as http:
            page = (await http.get("/local/fragment")).text
        rows = {
            name: re.search(rf"<td>{name}</td>.*?</tr>", page, re.S)[0]  # type: ignore[index]
            for name in ("online", "label", "total")
        }
        for name in ("online", "label"):
            assert 'value="77.0"' in rows[name] and "<td>1 / 0</td>" in rows[name]
        assert "set_poll" not in rows["total"] and "<td>0 / 0</td>" in rows["total"]
    finally:
        await servers.stop()
        await runtime.stop()


async def test_local_expert_actions(ui: UIServers) -> None:
    async with httpx.AsyncClient(base_url=base(ui, local=True)) as http:
        page = (await http.get("/local")).text
        assert "PSU::PowerSupply" in page and "force-take ownership" in page
        # what htmx does on the page: send the page's CSRF token with every post
        token = re.search(r'"X-FSM-Token": "([^"]+)"', page)
        assert token is not None
        http.headers["X-FSM-Token"] = token.group(1)
        r = await http.post(
            "/local/action",
            data={"machine": "PSU::PowerSupply", "action": "force_state", "state": "fault"},
        )
        assert "forced to fault" in r.text
        r = await http.post(
            "/local/action", data={"machine": "PSU::PowerSupply", "action": "force_take"}
        )
        assert "force-taken by local@" in r.text
        r = await http.post(
            "/local/action",
            data={
                "machine": "PSU::PowerSupply",
                "action": "set_poll",
                "param": "voltage",
                "every": "0.5",
            },
        )
        assert "every 0.5" in r.text
        r = await http.post(
            "/local/action", data={"machine": "PSU::PowerSupply", "action": "reconnect"}
        )
        assert "reconnected" in r.text
        r = await http.post(
            "/local/action",
            data={"machine": "PSU::PowerSupply", "action": "force_state", "state": "nope"},
        )
        assert "CommandRejected" in r.text
        fragment = (await http.get("/local/fragment")).text
        assert "FORCED state" in fragment and "fault" in fragment
    host = ui.bridge.runtime.hosts["PSU::PowerSupply"]  # type: ignore[union-attr]
    assert host.state == "fault"


# -- real browser -------------------------------------------------------------------------


async def launch_browser(p: Any) -> Any:
    try:
        return await p.chromium.launch()
    except Exception:
        exe = os.environ.get("FSM_CHROMIUM", "/opt/pw-browsers/chromium")
        if not Path(exe).exists():
            pytest.skip("no Chromium for Playwright")
        return await p.chromium.launch(executable_path=exe)


async def test_browser_buttons_and_inputs(ui: UIServers) -> None:
    pw = pytest.importorskip("playwright.async_api")
    async with pw.async_playwright() as p:
        browser = await launch_browser(p)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            await page.goto(base(ui) + "/m/PSU::PowerSupply")
            buttons = page.locator("sm-buttons button.sm-event")
            await buttons.first.wait_for()
            assert await buttons.all_inner_texts() == ["switch on"]
            assert await page.locator("sm-buttons button.sm-abort").count() == 1
            await page.click("sm-buttons button[data-event=switch_on]")
            await page.locator("sm-buttons button[data-event=switch_off]").wait_for()
            assert await buttons.all_inner_texts() == ["switch off"]
            assert await page.locator("sm-state").first.inner_text() == "on"
            # out-of-range input is refused in the browser and never sent
            field = page.locator("sm-input[param='PSU::PowerSupply.v_set'] input")
            await field.fill("99")
            await field.press("Enter")
            err = page.locator("sm-input[param='PSU::PowerSupply.v_set'] .sm-err")
            await err.wait_for()
            assert "outside range" in await err.inner_text()
            host = ui.bridge.runtime.hosts["PSU::PowerSupply"]  # type: ignore[union-attr]
            assert host.machine.v_set == 0.0  # type: ignore[union-attr, attr-defined]
            await field.fill("12")
            await field.press("Enter")
            await page.wait_for_function(
                "document.querySelector(\"sm-value[param='PSU::PowerSupply.voltage']\")"
                ".dataset.value == '12'"
            )
            # the synoptic overview renders without errors and updates live
            await page.goto(base(ui) + "/")
            await page.click("sm-button[event=configure] button")
            await page.wait_for_function(
                "document.querySelector(\"sm-state[machine='LAB::Measurement']\")"
                ".dataset.state == 'ready'"
            )
            assert await page.locator("sm-include sm-state").count() == 4
            assert errors == []
        finally:
            await browser.close()


async def test_browser_buttons_stay_usable_when_the_state_does_not_change(tmp_path: Path) -> None:
    """After a self-transition or a failed event the same events are allowed, so the buttons
    are not rebuilt: they must be enabled again when the reply arrives."""
    pw = pytest.importorskip("playwright.async_api")

    class Counter(DistributedStateMachine, domain="D"):
        idle = State(initial=True)
        again = idle.to.itself()
        broken = idle.to.itself()

        runs = 0

        def on_again(self) -> None:
            self.runs += 1

        def before_broken(self) -> None:
            raise RuntimeError("does not work")

    (tmp_path / "overview.html").write_text(
        '<sm-buttons machine="D::Counter"></sm-buttons>'
        '<sm-button machine="D::Counter" event="again">again</sm-button>'
        '<sm-button machine="D::Counter" event="broken">broken</sm-button>'
    )
    runtime = DomainRuntime(MemoryBus().transport(), [Counter], hb_interval=0.2)
    await runtime.start()
    servers = await serve_ui(runtime, "127.0.0.1", _free_port(), _free_port(), tmp_path)
    try:
        async with pw.async_playwright() as p:
            browser = await launch_browser(p)
            page = await browser.new_page()
            page.set_default_timeout(5000)
            try:
                await page.goto(base(servers) + "/")
                machine = runtime.hosts["D::Counter"].machine
                runs = 0
                for selector in (
                    "sm-buttons button[data-event=again]",
                    "sm-button[event=again] button",
                ):
                    for _ in range(3):  # a click waits until the button is enabled
                        await page.click(selector)
                        runs += 1
                        await eventually(lambda n=runs: machine.runs == n)  # type: ignore[misc]
                for parent, button in (
                    ("sm-buttons", "button[data-event=broken]"),
                    ("sm-button[event=broken]", "button"),
                ):
                    await page.click(f"{parent} {button}")
                    await page.locator(f"{parent} > .sm-err").wait_for()
                    await page.click(f"{parent} {button}")
            finally:
                await browser.close()
    finally:
        await servers.stop()
        await runtime.stop()


async def test_browser_local_view_actions(ui: UIServers) -> None:
    """The local page's forms send its CSRF token (htmx ``hx-headers``) and its panels'
    WebSocket is same-origin: the cross-site protection lets the page itself through."""
    pw = pytest.importorskip("playwright.async_api")
    async with pw.async_playwright() as p:
        browser = await launch_browser(p)
        page = await browser.new_page()
        try:
            await page.goto(base(ui, local=True) + "/local")
            section = page.locator('section[data-machine="PSU::PowerSupply"]')
            await section.locator("select[name=state]").select_option("fault")
            await section.locator('button:has-text("force state")').click()
            await page.locator("#flash .flash.ok").wait_for(timeout=5000)
            assert "forced to fault" in await page.locator("#flash").inner_text()
            badge = page.locator("sm-machine[machine='PSU::PowerSupply'] sm-state").first
            await badge.wait_for(timeout=5000)
            assert "fault" in await badge.inner_text()
        finally:
            await browser.close()
