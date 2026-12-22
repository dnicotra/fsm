"""The ``labfsm`` command line."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from .deploy import apply_config, load_config, load_module, machine_specs, select_specs

if TYPE_CHECKING:
    from .messages import ArgMeta

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Run and operate hierarchical, distributed state machines.",
)

log = logging.getLogger("labfsm.cli")

DEFAULT_BUS = "nats://127.0.0.1:4222"

BusOpt = Annotated[
    str, typer.Option("--bus", envvar="LABFSM_BUS", help="Bus URL (nats://host:port).")
]


def _print_version(value: bool) -> None:
    if value:
        from . import __version__

        typer.echo(f"labfsm {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Print the version and exit.",
        ),
    ] = False,
) -> None:
    """Run and operate hierarchical, distributed state machines."""


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )


@app.command()
def run(
    file: Annotated[
        Path,
        typer.Argument(help="Python file defining the machines.", exists=True, dir_okay=False),
    ],
    domain: Annotated[
        list[str] | None, typer.Option("--domain", "-d", help="Domain to host (repeatable).")
    ] = None,
    bus: Annotated[
        str | None,
        typer.Option(
            "--bus", envvar="LABFSM_BUS", help="Bus URL; default: in-memory (one process)."
        ),
    ] = None,
    ui: Annotated[bool, typer.Option("--ui", help="Serve the web UI.")] = False,
    ui_port: Annotated[
        int, typer.Option("--ui-port", help="Overview UI port (all interfaces).")
    ] = 8080,
    local_port: Annotated[
        int | None, typer.Option("--local-port", help="Local expert UI port (127.0.0.1 only).")
    ] = None,
    ui_host: Annotated[str, typer.Option("--ui-host", help="Overview bind address.")] = "0.0.0.0",
    ui_read_only: Annotated[
        bool,
        typer.Option(
            "--ui-read-only",
            help="The overview shows everything but refuses commands (local view unaffected).",
        ),
    ] = False,
    ui_origin: Annotated[
        list[str] | None,
        typer.Option(
            "--ui-origin",
            help="Extra origin allowed to use the overview, e.g. a reverse proxy's "
            "https://lab.example.org (repeatable).",
        ),
    ] = None,
    panels: Annotated[
        Path | None, typer.Option("--panels", help="Directory of HTML panels.")
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="deploy.yaml", exists=True, dir_okay=False),
    ] = None,
    hb_interval: Annotated[
        float | None, typer.Option("--hb-interval", help="Heartbeat period in seconds.")
    ] = None,
    debug: Annotated[bool, typer.Option("--debug", help="Loop-lag watchdog, debug logs.")] = False,
    prometheus: Annotated[
        int | None, typer.Option("--prometheus", help="Serve Prometheus /metrics on this port.")
    ] = None,
    log_level: Annotated[
        str, typer.Option("--log-level", help="Logging level (DEBUG, INFO, WARNING, ERROR).")
    ] = "INFO",
) -> None:
    """Host the machines of FILE (optionally only some domains) on a bus."""
    _setup_logging("DEBUG" if debug else log_level)
    cfg = load_config(config)
    module = load_module(file)
    try:
        specs = select_specs(apply_config(machine_specs(module), cfg, module), domain, cfg)
    except ValueError as err:  # a --domain (or a deploy.yaml domain) with no machine
        raise typer.BadParameter(str(err)) from err
    if not specs:
        raise typer.BadParameter("nothing to host")
    url = bus or cfg.bus or "memory://"
    hb = hb_interval or cfg.hb_interval or 1.0
    if panels is None and (Path(file).parent / "panels").is_dir():
        panels = Path(file).parent / "panels"
    asyncio.run(
        _run(
            specs,
            url,
            hb,
            debug,
            ui,
            ui_host,
            ui_port,
            local_port or ui_port + 1,
            panels,
            prometheus,
            ui_origin or [],
            ui_read_only,
        )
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
    prometheus: int | None = None,
    ui_origins: list[str] | None = None,
    ui_read_only: bool = False,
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
    exporter = None
    if prometheus is not None:
        from .exporters import PrometheusExporter

        exporter = await PrometheusExporter(port=prometheus).attach(runtime)
        print(f"labfsm: metrics on :{exporter.port}/metrics", file=sys.stderr)
    ui_servers = None
    if ui:
        from .ui.app import serve_ui

        ui_servers = await serve_ui(
            runtime,
            ui_host,
            ui_port,
            local_port,
            panels,
            allowed_origins=ui_origins or (),
            read_only=ui_read_only,
        )
        host, port = ui_servers.overview_address
        print(
            f"labfsm: UI on http://{host}:{port}/ "
            f"(local view: http://127.0.0.1:{ui_servers.local_address[1]}/local)",
            file=sys.stderr,
            flush=True,
        )
    print(
        f"labfsm: hosting {', '.join(runtime.hosts)} on {url}",
        file=sys.stderr,
        flush=True,
    )
    try:
        await stop.wait()
    finally:
        if ui_servers is not None:
            await ui_servers.stop()
        if exporter is not None:
            await exporter.close()
        await runtime.stop()


# -- client commands --------------------------------------------------------------------------

UserOpt = Annotated[
    str | None,
    typer.Option("--as", envvar="LABFSM_USER", help="Act as this user (default user@host)."),
]
TimeoutOpt = Annotated[float, typer.Option("--timeout", help="Command timeout in seconds.")]
JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]
WaitOpt = Annotated[
    float, typer.Option("--wait", help="Seconds to listen for heartbeats before answering.")
]


def _parse_value(raw: str) -> Any:
    """``12`` -> 12, ``1.5`` -> 1.5, ``true`` -> True, ``null`` -> None, else the string."""
    import json

    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _parse_arg(raw: str, arg: ArgMeta | None) -> Any:
    """The value of an event argument: like :func:`_parse_value`, but text stays text where
    the event declares it (``comment=42`` for a ``str``)."""
    if arg is None or (arg.nullable and raw == "null"):
        return _parse_value(raw)
    return raw if arg.type == "str" or raw in (arg.choices or ()) else _parse_value(raw)


def _split_param(target: str) -> tuple[str, str | None]:
    """``PSU::PowerSupply.v_set`` -> (``PSU::PowerSupply``, ``v_set``)."""
    if "::" not in target:
        raise typer.BadParameter(f"machine names look like DOMAIN::Name, got {target!r}")
    domain, rest = target.split("::", 1)
    name, _, param = rest.partition(".")
    return f"{domain}::{name}", param or None


CONNECT_TIMEOUT = 5.0
"""Seconds a client command keeps trying to reach the server before it gives up."""


def _client(bus: str, user: str | None, fn: Any) -> Any:
    """Run ``await fn(tree)`` against a connected client tree; errors exit with code 1."""
    from .errors import BusUnreachable, DistError
    from .tree import Tree

    async def go() -> Any:
        tree = Tree.connect(bus, user=user, initial_connect_timeout=CONNECT_TIMEOUT)
        try:
            await tree.start()
            return await fn(tree)
        finally:
            await tree.close()

    _setup_logging("WARNING")
    try:
        return asyncio.run(go())
    except BusUnreachable as err:
        typer.echo(f"error: {err}", err=True)
        raise typer.Exit(1) from err
    except (DistError, TimeoutError, ExceptionGroup) as err:
        typer.echo(f"error: {type(err).__name__}: {err}", err=True)
        raise typer.Exit(1) from err
    except Exception as err:  # TransitionNotAllowed and friends
        from statemachine.exceptions import StateMachineError

        if isinstance(err, StateMachineError):
            typer.echo(f"error: {type(err).__name__}: {err}", err=True)
            raise typer.Exit(1) from err
        raise


def _fmt_value(value: Any, unit: str | None) -> str:
    from .runtime import short_repr

    if isinstance(value, list | tuple | dict):
        return short_repr(value)
    if isinstance(value, float):
        text = f"{value:.6g}"
    else:
        text = repr(value) if isinstance(value, str) else str(value)
    return f"{text} {unit}" if unit else text


@app.command("tree")
def tree_cmd(bus: BusOpt = DEFAULT_BUS, wait: WaitOpt = 1.5, as_json: JsonOpt = False) -> None:
    """Show the live tree: state, owner, DEAD, excluded, manual."""

    async def fn(tree: Any) -> Any:
        names = await tree.names(wait=wait)
        handles = {n: await tree.get(n) for n in names}
        children: dict[str, list[str]] = {}
        for n, h in handles.items():
            children[n] = list(h.meta.children) if h.meta else []
        child_set = {c for cs in children.values() for c in cs}
        roots = [n for n in names if n not in child_set]
        if as_json:
            import json

            typer.echo(
                json.dumps(
                    {
                        n: {
                            "state": h.state,
                            "owner": h.owner,
                            "manual": h.remote.manual,
                            "excluded": list(h.remote.excluded),
                            "children": children[n],
                        }
                        for n, h in handles.items()
                    },
                    indent=2,
                )
            )
            return

        def line(n: str, excluded: bool) -> str:
            h = handles.get(n)
            bits = [n, h.state if h else "DEAD"]
            if h is not None and h.owner:
                bits.append(f"owner={h.owner}")
            if h is not None and h.remote.manual:
                bits.append("MANUAL")
            if excluded:
                bits.append("(excluded)")
            return "  ".join(bits)

        corner, tee, bar = ("└─ ", "├─ ", "│  ") if can_encode("└├│") else ("`- ", "|- ", "|  ")

        def render(n: str, prefix: str, last: bool, excluded: bool, path: set[str]) -> None:
            typer.echo(prefix + (corner if last else tee) + line(n, excluded))
            if n in path:
                return
            kids = children.get(n, [])
            ex = set(handles[n].remote.excluded) if n in handles else set()
            for i, k in enumerate(kids):
                render(
                    k, prefix + ("   " if last else bar), i == len(kids) - 1, k in ex, path | {n}
                )

        for r in roots:
            typer.echo(line(r, False))
            kids = children.get(r, [])
            ex = set(handles[r].remote.excluded)
            for i, k in enumerate(kids):
                render(k, "", i == len(kids) - 1, k in ex, {r})

    _client(bus, None, fn)


@app.command()
def send(
    machine: Annotated[str, typer.Argument(help="DOMAIN::Name")],
    event: Annotated[str, typer.Argument(help="Event to send")],
    args: Annotated[list[str] | None, typer.Argument(help="key=value event arguments")] = None,
    bus: BusOpt = DEFAULT_BUS,
    user: UserOpt = None,
    timeout: TimeoutOpt = 5.0,
) -> None:
    """Send EVENT to MACHINE and print its new state."""
    given: dict[str, str] = {}
    for item in args or []:
        key, sep, raw = item.partition("=")
        if not sep:
            raise typer.BadParameter(f"arguments look like key=value, got {item!r}")
        if key == "timeout":
            raise typer.BadParameter("no event has an argument 'timeout': did you mean --timeout?")
        given[key] = raw

    async def fn(tree: Any) -> None:
        handle = await tree.get(machine)
        declared = {a.name: a for a in handle.meta.event_args.get(event, [])} if handle.meta else {}
        kwargs = {key: _parse_arg(raw, declared.get(key)) for key, raw in given.items()}
        typer.echo(await handle.send(event, timeout=timeout, **kwargs))

    _client(bus, user, fn)


@app.command()
def abort(
    machine: Annotated[str, typer.Argument(help="DOMAIN::Name")],
    bus: BusOpt = DEFAULT_BUS,
    user: UserOpt = None,
    timeout: TimeoutOpt = 5.0,
) -> None:
    """Interrupt the command MACHINE is running and drop the ones waiting behind it."""

    async def fn(tree: Any) -> None:
        handle = await tree.get(machine)
        interrupted = await handle.abort(timeout=timeout)
        typer.echo(f"{machine}: {'interrupted' if interrupted else 'nothing to interrupt'}")
        typer.echo(handle.state)

    _client(bus, user, fn)


@app.command()
def get(
    target: Annotated[str, typer.Argument(help="DOMAIN::Name or DOMAIN::Name.param")],
    bus: BusOpt = DEFAULT_BUS,
    as_json: JsonOpt = False,
) -> None:
    """Print a machine's state and parameters, or one parameter's value."""
    name, param = _split_param(target)

    async def fn(tree: Any) -> None:
        import json

        h = await tree.get(name)
        units = {p.name: p.unit for p in h.meta.params} if h.meta else {}
        if param:
            pv = h.params[param]
            if as_json:
                typer.echo(json.dumps({"value": pv.value, "quality": pv.quality}))
            else:
                q = "" if pv.quality == "ok" else f"  [{pv.quality}]"
                typer.echo(_fmt_value(pv.value, units.get(param)) + q)
            return
        if as_json:
            typer.echo(
                json.dumps(
                    {
                        "state": h.state,
                        "owner": h.owner,
                        "allowed_events": h.allowed_events,
                        "event_args": {
                            e: [a.model_dump(mode="json") for a in args]
                            for e, args in (h.meta.event_args if h.meta else {}).items()
                        },
                        "params": {
                            p.name: {"value": p.value, "quality": p.quality} for p in h.params
                        },
                    }
                )
            )
            return
        typer.echo(f"{name}  {h.state}" + (f"  owner={h.owner}" if h.owner else ""))
        automatic = set(h.meta.automatic) if h.meta else set()
        urgent = set(h.meta.interrupting) if h.meta else set()
        manual = [
            (h.meta.signature(e) if h.meta else e) + (" (interrupts)" if e in urgent else "")
            for e in h.allowed_events
            if e not in automatic
        ]
        auto = [e for e in h.allowed_events if e in automatic]
        if manual:
            typer.echo(f"  events: {', '.join(manual)}")
        if auto:
            typer.echo(f"  automatic: {', '.join(auto)}")
        for p in h.params:
            q = "" if p.quality == "ok" else f"  [{p.quality}]"
            typer.echo(f"  {p.name} = {_fmt_value(p.value, units.get(p.name))}{q}")

    _client(bus, None, fn)


@app.command("set")
def set_cmd(
    target: Annotated[str, typer.Argument(help="DOMAIN::Name.param")],
    value: Annotated[str, typer.Argument(help="New value (JSON or plain text)")],
    bus: BusOpt = DEFAULT_BUS,
    user: UserOpt = None,
    timeout: TimeoutOpt = 5.0,
) -> None:
    """Write a Setting; prints the accepted value."""
    name, param = _split_param(target)
    if param is None:
        raise typer.BadParameter("give MACHINE.param")

    async def fn(tree: Any) -> None:
        h = await tree.get(name)
        typer.echo(await h.params[param].set(_parse_value(value), timeout=timeout))

    _client(bus, user, fn)


@app.command()
def watch(
    pattern: Annotated[str, typer.Argument(help="Glob on machine names, e.g. 'PSU::*'")] = "*",
    bus: BusOpt = DEFAULT_BUS,
    count: Annotated[int | None, typer.Option("--count", help="Stop after N lines.")] = None,
    duration: Annotated[
        float | None, typer.Option("--duration", help="Stop after S seconds.")
    ] = None,
    wait: WaitOpt = 1.5,
) -> None:
    """Stream transitions and parameter changes."""
    import fnmatch
    import time as _time

    async def fn(tree: Any) -> None:
        done = asyncio.Event()
        printed = 0

        def emit(text: str) -> None:
            nonlocal printed
            if count is not None and printed >= count:
                return
            stamp = _time.strftime("%H:%M:%S")
            typer.echo(f"{stamp} {text}")
            printed += 1
            if count is not None and printed >= count:
                done.set()

        def on_change(remote: Any, kind: str) -> None:
            if not fnmatch.fnmatchcase(remote.name, pattern):
                return
            if kind == "state":
                tr = remote.last_transition
                how = f" ({tr.source} -> {tr.event})" if tr and tr.event else ""
                who = f" by {tr.sender}" if tr and tr.sender else ""
                emit(f"{remote.name} {remote.state}{how}{who}")
            elif kind == "param":
                emit_params(remote)
            elif kind in ("dead", "resync"):
                emit(f"{remote.name} {remote.state}")

        last: dict[tuple[str, str], Any] = {}

        def emit_params(remote: Any) -> None:
            for name, pv in remote.params.items():
                key = (remote.name, name)
                cur = (pv.value, pv.quality)
                if last.get(key) != cur:
                    last[key] = cur
                    q = "" if pv.quality == "ok" else f" [{pv.quality}]"
                    emit(f"{remote.name}.{name} = {pv.value!r}{q}")

        names = [n for n in await tree.names(wait=wait) if fnmatch.fnmatchcase(n, pattern)]
        for n in names:
            r = (await tree.get(n)).remote
            for name, pv in r.params.items():
                last[(n, name)] = (pv.value, pv.quality)
        tree.directory.add_listener(on_change)
        try:
            async with asyncio.timeout(duration):
                await done.wait()
        except TimeoutError:
            pass

    _client(bus, None, fn)


@app.command()
def take(
    machine: Annotated[str, typer.Argument(help="DOMAIN::Name")],
    bus: BusOpt = DEFAULT_BUS,
    user: UserOpt = None,
    ttl: Annotated[float, typer.Option("--ttl", help="Lease duration (not renewed).")] = 600.0,
    force: Annotated[bool, typer.Option("--force", help="Take it from its owner.")] = False,
) -> None:
    """Take ownership of MACHINE (and its children) for --ttl seconds."""

    async def fn(tree: Any) -> None:
        who = user or tree.user
        await tree.ownership.take(machine, who, force=force, renew=False, ttl=ttl)
        await tree._wait_owner(machine, lambda o: o == who, 3.0)
        typer.echo(f"{machine} owned by {who} for {ttl:g} s")

    _client(bus, user, fn)


@app.command()
def release(
    machine: Annotated[str, typer.Argument(help="DOMAIN::Name")],
    bus: BusOpt = DEFAULT_BUS,
    user: UserOpt = None,
    force: Annotated[bool, typer.Option("--force", help="Release someone else's lease.")] = False,
) -> None:
    """Release ownership of MACHINE."""

    async def fn(tree: Any) -> None:
        await tree.release(machine, user, force=force)
        typer.echo(f"{machine} released")

    _client(bus, user, fn)


@app.command()
def exclude(
    parent: Annotated[str, typer.Argument(help="DOMAIN::Name of the parent")],
    child: Annotated[str, typer.Argument(help="DOMAIN::Name of the child")],
    bus: BusOpt = DEFAULT_BUS,
    user: UserOpt = None,
) -> None:
    """Exclude CHILD from PARENT (ignored by its rules, gets no commands from it)."""
    _client(bus, user, lambda tree: tree.exclude(parent, child))
    typer.echo(f"{child} excluded from {parent}")


@app.command()
def include(
    parent: Annotated[str, typer.Argument(help="DOMAIN::Name of the parent")],
    child: Annotated[str, typer.Argument(help="DOMAIN::Name of the child")],
    bus: BusOpt = DEFAULT_BUS,
    user: UserOpt = None,
) -> None:
    """Include CHILD in PARENT again."""
    _client(bus, user, lambda tree: tree.include(parent, child))
    typer.echo(f"{child} included in {parent}")


@app.command()
def manual(
    machine: Annotated[str, typer.Argument(help="DOMAIN::Name")],
    on: Annotated[
        bool,
        typer.Argument(help="on/off", parser=lambda v: v.lower() in ("on", "1", "true", "yes")),
    ] = True,
    bus: BusOpt = DEFAULT_BUS,
    user: UserOpt = None,
) -> None:
    """Put MACHINE in manual mode (it ignores its parent's commands), or back."""
    _client(bus, user, lambda tree: tree.set_manual(machine, on))
    typer.echo(f"{machine} manual mode {'on' if on else 'off'}")


@app.command()
def diagram(
    file: Annotated[
        Path,
        typer.Argument(help="Python file defining the machines.", exists=True, dir_okay=False),
    ],
    output: Annotated[
        Path | None,
        typer.Option(
            "-o",
            "--output",
            help="out.svg | out.dot | out.md (default: Markdown "
            "with Mermaid on stdout). One file per machine plus the tree.",
        ),
    ] = None,
) -> None:
    """Draw every machine of FILE (via python-statemachine) and the domain tree."""
    from .diagrams import machine_diagram, tree_dot, tree_mermaid, tree_svg

    module = load_module(file)
    specs = machine_specs(module)
    # one diagram per class (several instances share one)
    by_class = {s.cls: s for s in specs}
    if output is None or output.suffix in (".md", ".mmd"):
        parts = ["# Domain tree\n", "```mermaid", tree_mermaid(specs).rstrip(), "```\n"]
        for cls, spec in by_class.items():
            parts += [
                f"## {cls.__name__} ({spec.domain_name})\n",
                "```mermaid",
                machine_diagram(spec, "mermaid").rstrip(),
                "```\n",
            ]
        text = "\n".join(parts)
        if output is None:
            typer.echo(text)
        else:
            output.write_text(text, encoding="utf-8")
            typer.echo(f"wrote {output}")
        return
    fmt = output.suffix.lstrip(".")
    if fmt not in ("svg", "dot"):
        raise typer.BadParameter("use an .svg, .dot or .md output file")
    tree_text = tree_svg(specs) if fmt == "svg" else tree_dot(specs)
    output.write_text(tree_text, encoding="utf-8")
    written = [output]
    for cls, spec in by_class.items():
        target = output.with_name(f"{output.stem}.{cls.__name__}{output.suffix}")
        try:
            target.write_text(machine_diagram(spec, fmt), encoding="utf-8")
        except RuntimeError as err:
            raise typer.BadParameter(str(err)) from err
        written.append(target)
    typer.echo("wrote " + ", ".join(str(p) for p in written))


# -- terminals that are not UTF-8 ----------------------------------------------------------

_ASCII_FALLBACK = {"Ω": "Ohm", "µ": "u", "μ": "u", "°": "deg", "±": "+/-", "…": "..."}


def _ascii_fallback(err: UnicodeError) -> tuple[str, int]:
    """Codec error handler: common unit symbols as ASCII, anything else as ``?``."""
    if not isinstance(err, UnicodeEncodeError):
        raise err
    bad = err.object[err.start : err.end]
    return "".join(_ASCII_FALLBACK.get(c, "?") for c in bad), err.end


codecs.register_error("fsm-ascii", _ascii_fallback)


def can_encode(text: str, stream: Any = None) -> bool:
    """Whether ``stream`` (default: stdout) can print ``text`` as it is.

    Args:
        text: The text to print.
        stream: A text stream (default: ``sys.stdout``).
    """
    encoding = getattr(stream or sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def make_output_safe() -> None:
    """Keep the CLI from crashing on output it cannot encode.

    On Windows, output that is piped or redirected (``labfsm tree > tree.txt``) uses the ANSI
    code page (cp1252...), which has no box-drawing characters and no ``Ω``: Python would
    raise ``UnicodeEncodeError``. Such streams get the ``fsm-ascii`` error handler: unit
    symbols become ASCII (``Ω`` -> ``Ohm``), the tree is drawn with ASCII lines.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)  # io.TextIOWrapper only
        if reconfigure is not None and not can_encode("└Ωµ°", stream):
            with contextlib.suppress(ValueError):
                reconfigure(errors="fsm-ascii")


def main() -> None:
    """Console-script entry point."""
    make_output_safe()
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
