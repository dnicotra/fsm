"""The ``statemachine-dist`` command line."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from .deploy import apply_config, load_config, load_module, machine_specs, select_specs

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Run and operate hierarchical, distributed state machines.",
)

log = logging.getLogger("statemachine_dist.cli")

DEFAULT_BUS = "nats://127.0.0.1:4222"

BusOpt = Annotated[str, typer.Option("--bus", envvar="SMD_BUS", help="Bus URL (nats://host:port).")]


@app.callback()
def _root() -> None:
    """Run and operate hierarchical, distributed state machines."""


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )


@app.command()
def run(
    file: Annotated[Path, typer.Argument(help="Python file defining the machines.")],
    domain: Annotated[
        list[str] | None, typer.Option("--domain", "-d", help="Domain to host (repeatable).")
    ] = None,
    bus: Annotated[
        str | None,
        typer.Option("--bus", envvar="SMD_BUS", help="Bus URL; default: in-memory (one process)."),
    ] = None,
    ui: Annotated[bool, typer.Option("--ui", help="Serve the web UI.")] = False,
    ui_port: Annotated[
        int, typer.Option("--ui-port", help="Overview UI port (all interfaces).")
    ] = 8080,
    local_port: Annotated[
        int | None, typer.Option("--local-port", help="Local expert UI port (127.0.0.1 only).")
    ] = None,
    ui_host: Annotated[str, typer.Option("--ui-host", help="Overview bind address.")] = "0.0.0.0",
    panels: Annotated[
        Path | None, typer.Option("--panels", help="Directory of HTML panels.")
    ] = None,
    config: Annotated[Path | None, typer.Option("--config", help="deploy.yaml")] = None,
    hb_interval: Annotated[
        float | None, typer.Option("--hb-interval", help="Heartbeat period in seconds.")
    ] = None,
    debug: Annotated[bool, typer.Option("--debug", help="Loop-lag watchdog, debug logs.")] = False,
    log_level: Annotated[str, typer.Option("--log-level")] = "INFO",
) -> None:
    """Host the machines of FILE (optionally only some domains) on a bus."""
    _setup_logging("DEBUG" if debug else log_level)
    cfg = load_config(config)
    module = load_module(file)
    specs = select_specs(apply_config(machine_specs(module), cfg, module), domain, cfg)
    if not specs:
        raise typer.BadParameter("nothing to host")
    url = bus or cfg.bus or "memory://"
    hb = hb_interval or cfg.hb_interval or 1.0
    if panels is None and (Path(file).parent / "panels").is_dir():
        panels = Path(file).parent / "panels"
    asyncio.run(
        _run(specs, url, hb, debug, ui, ui_host, ui_port, local_port or ui_port + 1, panels)
    )


async def _run(
    specs: list[Any],
    url: str,
    hb: float,
    debug: bool,
    ui: bool,
    ui_host: str,
    ui_port: int,
    local_port: int,
    panels: Path | None,
) -> None:
    from .runtime import DomainRuntime
    from .transport import make_transport

    runtime = DomainRuntime(make_transport(url), specs, hb_interval=hb, debug=debug)
    await runtime.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    servers: list[Any] = []
    if ui:
        from .ui.app import serve_ui

        servers = await serve_ui(runtime, ui_host, ui_port, local_port, panels)
    print(
        f"statemachine-dist: hosting {', '.join(runtime.hosts)} on {url}",
        file=sys.stderr,
        flush=True,
    )
    try:
        await stop.wait()
    finally:
        for server in servers:
            server.should_exit = True
        await runtime.stop()


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
