"""The web UI: FastAPI apps and the WebSocket bridge to the transport.

Two apps share one :class:`UIBridge`:

* the **overview** app (``/``), meant to be bound to all interfaces: every known machine,
  machine panels, HTML panels; commands go through the normal proxy API as the user the
  browser announces (subject to ownership);
* the **local** app (``/local``), always served on a separate listener bound to
  ``127.0.0.1``: the machines hosted by this runtime with expert information and expert
  actions (force state, force-take, poll interval, driver reconnect). The overview app has
  no route to it.

The browser never talks to the bus: it talks JSON over ``/ws`` to the bridge, which
subscribes to exactly the machines the open page displays.

Both apps refuse cross-site requests (:mod:`labfsm.ui.security`, decision D18), so that a web
page from elsewhere, open in a browser on a lab PC, cannot drive the machines.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import re
import socket
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import uvicorn
from fastapi import FastAPI, Form, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from ..errors import DistError
from ..messages import ParamValue
from ..proxies import DEAD, UNKNOWN, Directory, MachineHandle, RemoteMachine
from ..runtime import short_repr
from .diagram import render_svg
from .panels import load_html_panels
from .security import OriginGuard, new_token

if TYPE_CHECKING:
    from ..ownership import Ownership
    from ..runtime import DomainRuntime

__all__ = ["FAULT_STATES", "UIBridge", "UIServers", "create_app", "serve_ui"]

log = logging.getLogger("labfsm.ui")

HERE = Path(__file__).parent
FAULT_STATES = {"fault", "error", "tripped", "alarm", "interlock", DEAD}
"""States pinned at the top of the overview (plus DEAD)."""

OVERVIEW_CONTROLS = {"exclude", "include", "manual", "abort"}
MUTATING_OPS = {"send", "set", "control", "take", "release"}
"""WebSocket operations refused by a read-only overview."""
LOCAL_CONTROLS = OVERVIEW_CONTROLS | {"force_state", "set_poll", "reconnect"}

_PANEL_FOR = re.compile(r"<sm-panel\b[^>]*\bfor=\"([^\"]+)\"", re.IGNORECASE)


UI_MAX_VALUE = 64 * 1024
"""Encoded values larger than this reach browsers as a placeholder, not as data."""


def _param_json(p: ParamValue) -> dict[str, Any]:
    if p.size > UI_MAX_VALUE:
        v: Any = {"__large__": p.size}  # not decoded here, not sent to the browser
    else:
        v = _json(p.value)
    return {"v": v, "q": "stale" if p.omitted else p.quality, "ts": p.ts, "e": p.error}


def _json(value: Any) -> Any:
    """Make msgpack-decoded values JSON-safe."""
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_json(v) for v in value]
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    return value


@dataclass(eq=False)
class Connection:
    """One browser WebSocket."""

    ws: WebSocket
    local: bool
    user: str
    subs: set[str] = field(default_factory=set)
    all: bool = False
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)


class UIBridge:
    """Bridges browser WebSockets to the transport through a :class:`Directory`."""

    def __init__(
        self,
        directory: Directory,
        ownership: Ownership,
        *,
        runtime: DomainRuntime | None = None,
        panels_dir: str | Path | None = None,
        user: str | None = None,
        title: str = "labfsm",
        reload_interval: float = 0.3,
        read_only: bool = False,
    ) -> None:
        """
        Args:
            directory: Tracks the machines shown.
            ownership: Ownership table, for take/release from the UI.
            runtime: The runtime of this process, if any (its machines are listed as hosted here).
            panels_dir: Directory of HTML panels, reloaded when its files change.
            user: Name every overview browser starts as (default: ``ui@<browser address>``).
            title: Page title.
            reload_interval: Seconds between two scans of ``panels_dir``.
            read_only: The overview refuses commands, setting writes and ownership changes.
        """
        self.directory = directory
        self.ownership = ownership
        self.runtime = runtime
        self.panels_dir = Path(panels_dir) if panels_dir else None
        host = socket.gethostname()
        self.fixed_user = user
        """Name every overview browser starts as; ``None``: ``ui@<browser address>``."""
        self.local_user = f"local@{host}"
        self.read_only = read_only
        """Overview refuses commands, setting writes and ownership changes."""
        self.title = title
        self.reload_interval = reload_interval
        self.connections: set[Connection] = set()
        self.panels: dict[str, str] = {}
        self._mtimes: dict[str, float] = {}
        self._task: asyncio.Task[None] | None = None
        self.log_entries: list[dict[str, Any]] = []

    # -- lifecycle --------------------------------------------------------------------

    async def start(self) -> None:
        """Start listening to the directory and watching the panels directory."""
        self.directory.add_listener(self._on_change)
        self._scan_panels()
        self._task = asyncio.get_running_loop().create_task(self._watch_panels())

    async def close(self) -> None:
        """Stop."""
        self.directory.remove_listener(self._on_change)
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    # -- panels -------------------------------------------------------------------------

    def _scan_panels(self) -> list[str]:
        if self.panels_dir is None or not self.panels_dir.is_dir():
            return []
        changed = []
        seen = set()
        for path in self.panels_dir.glob("*.html"):
            seen.add(path.stem)
            mtime = path.stat().st_mtime_ns
            if self._mtimes.get(path.stem) != mtime:
                self._mtimes[path.stem] = mtime
                changed.append(path.stem)
        for gone in set(self._mtimes) - seen:
            del self._mtimes[gone]
            changed.append(gone)
        if changed:
            self.panels = load_html_panels(self.panels_dir)
        return changed

    async def _watch_panels(self) -> None:
        while True:
            await asyncio.sleep(self.reload_interval)
            changed = self._scan_panels()
            if changed:
                log.info("panels changed: %s", ", ".join(sorted(changed)))
                self._broadcast({"t": "reload", "panels": sorted(changed)})

    def panel_for(self, machine: str) -> str | None:
        """Stem of an HTML panel declaring ``<sm-panel for="machine">``, if any.

        Args:
            machine: Full machine name.
        """
        for stem, source in sorted(self.panels.items()):
            m = _PANEL_FOR.search(source)
            if m and m.group(1) == machine:
                return stem
        return None

    # -- machine data -------------------------------------------------------------------

    def names(self) -> list[str]:
        """Every known machine (announced by heartbeats or tracked)."""
        return self.directory.known_machines()

    def hosted(self) -> list[str]:
        """Machines hosted by this process."""
        return list(self.runtime.hosts) if self.runtime is not None else []

    def machine_msg(self, remote: RemoteMachine, with_meta: bool = True) -> dict[str, Any]:
        """Full description of a machine for the browser.

        Args:
            remote: The tracked view of the machine.
            with_meta: Include its static metadata (states, events, parameters, panel).
        """
        return {
            "t": "machine",
            "name": remote.name,
            "state": remote.state,
            "owner": remote.owner,
            "excluded": list(remote.excluded),
            "manual": remote.manual,
            "allowed": list(remote.allowed_events),
            "params": {n: _param_json(p) for n, p in remote.params.items()},
            "meta": remote.meta.model_dump(mode="json") if (with_meta and remote.meta) else None,
            "hosted": remote.name in self.hosted(),
        }

    def _on_change(self, remote: RemoteMachine, kind: str) -> None:
        if kind == "state":
            tr = remote.last_transition
            msg: dict[str, Any] = {
                "t": "state",
                "name": remote.name,
                "state": remote.state,
                "owner": remote.owner,
                "excluded": list(remote.excluded),
                "manual": remote.manual,
                "allowed": list(remote.allowed_events),
                "event": tr.event if tr else None,
                "source": tr.source if tr else None,
                "sender": tr.sender if tr else None,
                "ts": tr.ts if tr else time.time(),
            }
            if msg["event"]:
                self.log_entries.append(msg)
                del self.log_entries[:-200]
        elif kind == "param":
            msg = {
                "t": "params",
                "name": remote.name,
                "params": {n: _param_json(p) for n, p in remote.params.items()},
            }
        else:  # dead, unknown, resync
            msg = self.machine_msg(remote, with_meta=kind == "resync")
        for conn in list(self.connections):
            if conn.all or remote.name in conn.subs:
                conn.queue.put_nowait(msg)

    def _broadcast(self, msg: dict[str, Any]) -> None:
        for conn in list(self.connections):
            conn.queue.put_nowait(msg)

    # -- WebSocket ----------------------------------------------------------------------

    async def handle(self, ws: WebSocket, local: bool) -> None:
        """Serve one browser connection.

        Args:
            ws: The browser's WebSocket, not yet accepted.
            local: Whether it is a local-view connection (acts as ``local@<host>``).
        """
        await ws.accept()
        conn = Connection(ws, local, self.local_user if local else self.default_user(ws))
        self.connections.add(conn)
        sender = asyncio.get_running_loop().create_task(self._sender(conn))
        read_only = self.read_only and not local
        try:
            await ws.send_text(
                json.dumps(
                    {
                        "t": "hello",
                        "user": conn.user,
                        "local": local,
                        "read_only": read_only,
                        "names": self.names(),
                    }
                )
            )
            while True:
                msg = json.loads(await ws.receive_text())
                asyncio.get_running_loop().create_task(self._dispatch(conn, msg))
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            self.connections.discard(conn)
            sender.cancel()

    async def _sender(self, conn: Connection) -> None:
        while True:
            msg = await conn.queue.get()
            try:
                await conn.ws.send_text(json.dumps(msg, default=str))
            except Exception:
                return

    async def _dispatch(self, conn: Connection, msg: dict[str, Any]) -> None:
        op = msg.get("op")
        rid = msg.get("id")
        try:
            result = await self._op(conn, op, msg)
            if rid is not None:
                conn.queue.put_nowait(
                    {"t": "reply", "id": rid, "ok": True, "result": _json(result)}
                )
        except Exception as err:
            if not isinstance(err, DistError | ValueError | KeyError | TimeoutError):
                from statemachine.exceptions import StateMachineError

                if not isinstance(err, StateMachineError | ExceptionGroup):
                    log.exception("UI operation %s failed", op)
            if rid is not None:
                conn.queue.put_nowait(
                    {
                        "t": "reply",
                        "id": rid,
                        "ok": False,
                        "error_type": type(err).__name__,
                        "error": str(err),
                    }
                )

    def _handle(self, conn: Connection, name: str) -> MachineHandle:
        user = conn.user
        return MachineHandle(self.directory.get(name), user, lambda: user)

    def default_user(self, ws: WebSocket) -> str:
        """The name an overview browser starts as: ``ui@<its address>``, so that one
        browser's ownership keeps the others out (unless they type the owner's name: this
        is a guard against accidents, not an authentication).

        Args:
            ws: The browser's WebSocket.
        """
        if self.fixed_user:
            return self.fixed_user
        client = ws.client.host if ws.client is not None else "unknown"
        return f"ui@{client}"

    async def _op(self, conn: Connection, op: str | None, msg: dict[str, Any]) -> Any:
        if op in MUTATING_OPS and self.read_only and not conn.local:
            raise PermissionError("this overview is read-only (labfsm run --ui-read-only)")
        if op == "user":
            if not conn.local and msg.get("user"):
                conn.user = str(msg["user"])[:64]
            return conn.user
        if op == "names":
            return self.names()
        if op == "sub":
            for name in msg.get("names", []):
                conn.subs.add(name)
                remote = self.directory.get(name)
                if not remote._ready.is_set():
                    await remote.wait_ready(2.0)
                conn.queue.put_nowait(self.machine_msg(remote))
            return None
        if op == "unsub":
            for name in msg.get("names", []):
                conn.subs.discard(name)
            return None
        if op == "sub_all":
            conn.all = True
            for name in self.names():
                conn.queue.put_nowait(self.machine_msg(self.directory.get(name), with_meta=False))
            return self.log_entries[-50:]
        name = str(msg.get("name", ""))
        if op == "send":
            handle = self._handle(conn, name)
            return await handle.send(
                str(msg["event"]),
                timeout=float(msg.get("timeout", 10)),
                **dict(msg.get("kwargs") or {}),
            )
        if op == "set":
            handle = self._handle(conn, name)
            return await handle.params[str(msg["param"])].set(msg.get("value"))
        if op == "control":
            action = str(msg["action"])
            allowed = LOCAL_CONTROLS if conn.local else OVERVIEW_CONTROLS
            if action not in allowed:
                raise PermissionError(f"{action!r} is only available in the local view")
            if action == "force_state":
                log.warning("UI %s forces %s to %s", conn.user, name, msg.get("kwargs"))
            return await self._handle(conn, name).control(action, **dict(msg.get("kwargs") or {}))
        if op == "take":
            force = bool(msg.get("force"))
            if force and not conn.local:
                raise PermissionError("force-take is only available in the local view")
            if force:
                log.warning("UI %s force-takes %s", conn.user, name)
            await self.ownership.take(name, conn.user, force=force)
            return conn.user
        if op == "release":
            await self.ownership.release(name, conn.user, force=conn.local)
            return None
        raise ValueError(f"unknown operation {op!r}")


# -- apps -------------------------------------------------------------------------------------


def create_app(bridge: UIBridge, *, local: bool, allowed_origins: Sequence[str] = ()) -> FastAPI:
    """Build the overview app (``local=False``) or the local expert app.

    Both refuse cross-site requests (:class:`~labfsm.ui.security.OriginGuard`). The local app
    also answers only to loopback host names and requires its CSRF token on posts.

    Args:
        bridge: The bridge both apps share.
        local: Build the local expert app instead of the overview.
        allowed_origins: Extra origins the overview accepts, such as a reverse proxy's
            public ``https://lab.example.org``.
    """
    app = FastAPI(title=bridge.title, docs_url=None, redoc_url=None, openapi_url=None)
    token = new_token() if local else None
    app.add_middleware(
        OriginGuard,
        loopback_only=local,
        token=token,
        allowed_origins=() if local else allowed_origins,
    )
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    def page(request: Request, template: str, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(
            request, template, {"title": bridge.title, "local": local, "token": token, **ctx}
        )

    def remote_or_404(name: str) -> RemoteMachine:
        if name not in bridge.names():
            raise HTTPException(404, f"unknown machine {name}")
        return bridge.directory.get(name)

    @app.get("/favicon.ico")
    async def favicon() -> Response:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><circle cx="8" '
            'cy="8" r="6" fill="#2563eb"/></svg>'
        )
        return Response(svg, media_type="image/svg+xml")

    @app.get("/panels/{path:path}")
    async def panel_file(path: str) -> Response:
        if bridge.panels_dir is None:
            raise HTTPException(404)
        root = bridge.panels_dir.resolve()
        target = (root / path).resolve()
        if root not in target.parents or not target.is_file():
            raise HTTPException(404)
        from fastapi.responses import FileResponse

        return FileResponse(target, headers={"Cache-Control": "no-cache"})

    @app.get("/diagram/{name}.svg")
    async def diagram(name: str) -> Response:
        remote = remote_or_404(name)
        await remote.wait_ready(2.0)
        if remote.meta is None:
            raise HTTPException(404, "no metadata yet")
        return Response(render_svg(remote.meta), media_type="image/svg+xml")

    @app.get("/api/names")
    async def api_names() -> JSONResponse:
        return JSONResponse(bridge.names())

    @app.get("/api/machine/{name}")
    async def api_machine(name: str) -> JSONResponse:
        remote = remote_or_404(name)
        await remote.wait_ready(2.0)
        return JSONResponse(bridge.machine_msg(remote))

    @app.get("/m/{name}", response_class=HTMLResponse)
    async def machine_page(request: Request, name: str) -> HTMLResponse:
        remote_or_404(name)
        stem = bridge.panel_for(name)
        if stem is not None:
            return page(request, "panel.html", panel=bridge.panels[stem], stem=stem)
        return page(request, "machine.html", name=name)

    @app.get("/fragment/machine/{name}", response_class=HTMLResponse)
    async def machine_fragment(name: str) -> HTMLResponse:
        remote_or_404(name)
        stem = bridge.panel_for(name)
        if stem is not None:
            return HTMLResponse(bridge.panels[stem])
        return HTMLResponse(f'<sm-machine machine="{html.escape(name)}"></sm-machine>')

    @app.get("/p/{stem}", response_class=HTMLResponse)
    async def html_panel(request: Request, stem: str) -> HTMLResponse:
        if stem not in bridge.panels:
            raise HTTPException(404)
        return page(request, "panel.html", panel=bridge.panels[stem], stem=stem)

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        await bridge.handle(websocket, local)

    def overview_rows() -> list[dict[str, Any]]:
        rows = []
        for name in bridge.names():
            remote = bridge.directory.get(name)
            rows.append(
                {
                    "name": name,
                    "state": remote.state,
                    "owner": remote.owner,
                    "fault": remote.state in FAULT_STATES
                    or any(s in FAULT_STATES for s in remote.state.split(",")),
                    "dead": remote.state in (DEAD, UNKNOWN),
                }
            )
        rows.sort(key=lambda r: (not r["fault"], r["name"]))
        return rows

    if not local:

        @app.get("/", response_class=HTMLResponse)
        async def overview(request: Request) -> HTMLResponse:
            if "overview" in bridge.panels:
                return page(request, "panel.html", panel=bridge.panels["overview"], stem="overview")
            return page(request, "overview.html", rows=overview_rows())

        @app.get("/tree", response_class=HTMLResponse)
        async def tree(request: Request) -> HTMLResponse:
            return page(request, "overview.html", rows=overview_rows())

        return app

    # -- local expert view ------------------------------------------------------------

    @app.get("/")
    async def root() -> RedirectResponse:
        return RedirectResponse("/local")

    def expert_info() -> list[dict[str, Any]]:
        from ..params import param_state
        from ..readers import ReaderState, reader_of, reader_state

        rt = bridge.runtime
        out: list[dict[str, Any]] = []
        if rt is None:
            return out
        for name, host in rt.hosts.items():
            machine = host.machine
            if machine is None:
                continue
            params = []
            for pname in host.cls.fsm_params:
                st = param_state(machine, pname)
                reader = reader_of(host.cls, pname)
                stats = ReaderState() if reader is None else reader_state(machine, reader.name)
                params.append(
                    {
                        "name": pname,
                        "value": "<too large for the bus>"
                        if st.too_large
                        else f"<{len(st.packed or b'') / 1e6:.2f} MB, kept encoded>"
                        if st.packed_only
                        else short_repr(st.value),
                        "quality": st.quality,
                        "error": st.error,
                        "every": stats.every,
                        "polls": stats.polls,
                        "errors": stats.errors,
                        "duration": None
                        if stats.last_poll_duration is None
                        else round(stats.last_poll_duration * 1000, 1),
                        "has_reader": reader is not None,
                    }
                )
            out.append(
                {
                    "name": name,
                    "state": host.state,
                    "params": params,
                    "states": [s.id for s in host.cls.states_map.values()],
                    "log": list(host.local_log)[-30:][::-1],
                    "rule_errors": host.rule_errors[-5:],
                    "rules_halted": host.rules_halted,
                    "manual": host.manual,
                    "excluded": sorted(host.excluded),
                    "owner": host.effective_owner(),
                    "queue": host.pending_commands,
                    "running": host.running,
                    "reconnect": hasattr(machine, "reconnect"),
                }
            )
        return out

    @app.get("/local", response_class=HTMLResponse)
    async def local_page(request: Request) -> HTMLResponse:
        return page(
            request,
            "local.html",
            machines=expert_info(),
            hosted=bridge.hosted(),
            fmt_ts=lambda ts: time.strftime("%H:%M:%S", time.localtime(ts)),
        )

    @app.get("/local/fragment", response_class=HTMLResponse)
    async def local_fragment(request: Request) -> HTMLResponse:
        return page(
            request,
            "local_fragment.html",
            machines=expert_info(),
            fmt_ts=lambda ts: time.strftime("%H:%M:%S", time.localtime(ts)),
        )

    @app.post("/local/action", response_class=HTMLResponse)
    async def local_action(
        machine: str = Form(...),
        action: str = Form(...),
        state: str | None = Form(None),
        param: str | None = Form(None),
        every: str | None = Form(None),
    ) -> HTMLResponse:
        handle = MachineHandle(
            bridge.directory.get(machine), bridge.local_user, lambda: bridge.local_user
        )
        try:
            if action == "force_state":
                log.warning("local UI forces %s to %s", machine, state)
                await handle.control("force_state", state=state)
                text = f"{machine} forced to {state}"
            elif action == "force_take":
                log.warning("local UI force-takes %s", machine)
                await bridge.ownership.take(machine, bridge.local_user, force=True)
                text = f"{machine} force-taken by {bridge.local_user}"
            elif action == "release":
                await bridge.ownership.release(machine, bridge.local_user, force=True)
                text = f"{machine} released"
            elif action == "set_poll":
                value = None if not every else float(every)
                await handle.control("set_poll", param=param, every=value)
                text = f"{machine}.{param} polled every {value} s"
            elif action == "reconnect":
                await handle.control("reconnect")
                text = f"{machine}: driver reconnected"
            else:
                raise ValueError(f"unknown action {action}")
            cls = "ok"
        except Exception as err:
            text, cls = f"{type(err).__name__}: {err}", "err"
        return HTMLResponse(f'<span class="flash {cls}">{html.escape(text)}</span>')

    return app


# -- servers ----------------------------------------------------------------------------------


class _Server(uvicorn.Server):
    """A uvicorn server that leaves signal handling to the runtime."""

    def install_signal_handlers(self) -> None:  # uvicorn < 0.29
        return

    @contextlib.contextmanager
    def capture_signals(self) -> Any:  # uvicorn >= 0.29
        yield


@dataclass
class UIServers:
    """The running UI servers."""

    bridge: UIBridge
    """The bridge both apps share."""
    overview: uvicorn.Server
    """The overview server."""
    local: uvicorn.Server
    """The local expert view server (loopback only)."""
    tasks: list[asyncio.Task[None]]
    """The tasks running the servers."""

    @property
    def overview_address(self) -> tuple[str, int]:
        """(host, port) the overview is bound to."""
        sock = self.overview.servers[0].sockets[0]
        host, port = sock.getsockname()[:2]
        return str(host), int(port)

    @property
    def local_address(self) -> tuple[str, int]:
        """(host, port) the local view is bound to (always loopback)."""
        sock = self.local.servers[0].sockets[0]
        host, port = sock.getsockname()[:2]
        return str(host), int(port)

    async def stop(self) -> None:
        """Shut both servers down."""
        self.overview.should_exit = True
        self.local.should_exit = True
        for t in self.tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                async with asyncio.timeout(5):
                    await t
        await self.bridge.close()


async def serve_ui(
    runtime: DomainRuntime,
    host: str = "0.0.0.0",
    port: int = 8080,
    local_port: int = 8081,
    panels: str | Path | None = None,
    *,
    title: str | None = None,
    allowed_origins: Sequence[str] = (),
    read_only: bool = False,
) -> UIServers:
    """Start the overview (on ``host:port``) and local (on ``127.0.0.1:local_port``) UIs
    for a running runtime.

    Args:
        runtime: The started runtime whose bus the UIs show.
        host: Overview bind address.
        port: Overview port (``0`` picks a free one; see :attr:`UIServers.overview_address`).
        local_port: Local expert view port, always bound to ``127.0.0.1``.
        panels: Directory of HTML panels.
        title: Page title (default: ``labfsm — `` and the runtime's domains).
        allowed_origins: Origins, besides the overview's own address, whose pages may use
            the overview (a reverse proxy's public origin, e.g. ``https://lab.example.org``).
        read_only: The overview shows everything but refuses commands, setting writes and
            ownership changes (the local view is not affected).
    """
    bridge = UIBridge(
        runtime.directory,
        runtime.ownership,
        runtime=runtime,
        panels_dir=panels,
        title=title or "labfsm — " + ", ".join(runtime.domains),
        read_only=read_only,
    )
    await bridge.start()

    def server(app: FastAPI, bind: str, p: int) -> _Server:
        return _Server(
            uvicorn.Config(app, host=bind, port=p, log_level="warning", lifespan="off", ws="auto")
        )

    overview = server(create_app(bridge, local=False, allowed_origins=allowed_origins), host, port)
    local = server(create_app(bridge, local=True), "127.0.0.1", local_port)
    loop = asyncio.get_running_loop()
    tasks = [loop.create_task(overview.serve()), loop.create_task(local.serve())]
    deadline = loop.time() + 10
    while not (overview.started and local.started):
        for t in tasks:
            if t.done():
                t.result()  # surface bind errors
        if loop.time() > deadline:
            raise RuntimeError("the UI servers did not start")
        await asyncio.sleep(0.02)
    servers = UIServers(bridge, overview, local, tasks)
    log.info(
        "UI: overview on http://%s:%d/ , local view on http://127.0.0.1:%d/local",
        *servers.overview_address,
        servers.local_address[1],
    )
    return servers
