"""Exporting parameter values to external systems.

labfsm stores nothing: a runtime calls ``on_parameter_change`` callbacks for
every published parameter change of the machines it hosts (and ``on_state_change`` for
transitions), and exporters forward them. Two examples ship here, without extra
dependencies:

* :class:`InfluxLineExporter` — InfluxDB line protocol, batched, to an InfluxDB v2 HTTP
  endpoint or to any ``write(lines)`` callable (a file, a UDP socket, Telegraf...);
* :class:`PrometheusExporter` — a ``/metrics`` endpoint with the last value of every
  parameter and the current state of every machine.

Usage::

    runtime = DomainRuntime(transport, machines)
    InfluxLineExporter.to_influxdb("http://influx:8086", org="lab", bucket="fsm",
                                   token="...").attach(runtime)
    await PrometheusExporter(port=9108).attach(runtime)

or from the command line: ``labfsm run lab.py --prometheus 9108``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
import urllib.request
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .messages import StateMsg
from .runtime import ParameterChange

if TYPE_CHECKING:
    from .runtime import DomainRuntime

__all__ = ["InfluxLineExporter", "PrometheusExporter", "influx_line", "on_parameter_change"]

log = logging.getLogger("labfsm.exporters")


def on_parameter_change(runtime: DomainRuntime, callback: Callable[[ParameterChange], Any]) -> None:
    """Register ``callback(change)`` for every parameter change of ``runtime``'s machines
    (sync or async). Same as ``runtime.on_parameter_change(callback)``.

    Args:
        runtime: The runtime whose machines are watched.
        callback: Called with a :class:`~labfsm.ParameterChange`; may be ``async``.
    """
    runtime.on_parameter_change(callback)


# -- InfluxDB line protocol ---------------------------------------------------------------


def _escape_tag(value: str) -> str:
    return value.replace("\\", "\\\\").replace(",", r"\,").replace("=", r"\=").replace(" ", r"\ ")


def _field(value: Any) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"{value}i"
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else repr(value)
    if isinstance(value, str):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return None


def influx_line(change: ParameterChange, measurement: str = "fsm") -> str | None:
    """One InfluxDB line for ``change`` (``None`` for values with no line-protocol form).

    >>> influx_line(ParameterChange("PSU::ps1", "voltage", 12.5, "ok", 1.5, "V"))
    'fsm,machine=PSU::ps1,param=voltage,quality=ok,unit=V value=12.5 1500000000'

    Args:
        change: The parameter change.
        measurement: Influx measurement name.
    """
    value = _field(change.value)
    if value is None:
        return None
    tags = [
        f"machine={_escape_tag(change.machine)}",
        f"param={_escape_tag(change.param)}",
        f"quality={_escape_tag(change.quality)}",
    ]
    if change.unit:
        tags.append(f"unit={_escape_tag(change.unit)}")
    return f"{_escape_tag(measurement)},{','.join(tags)} value={value} {int(change.ts * 1e9)}"


class InfluxLineExporter:
    """Batches parameter changes as line protocol and hands them to ``write``.

    ``write(text)`` is called (in a worker thread) with newline-separated lines at most every
    ``flush_interval`` seconds. Failures are logged and the batch is dropped.
    """

    def __init__(
        self,
        write: Callable[[str], None],
        *,
        measurement: str = "fsm",
        flush_interval: float = 1.0,
        max_batch: int = 5000,
    ) -> None:
        """
        Args:
            write: Called with a batch of newline-terminated lines; it may block.
            measurement: Influx measurement name of every line.
            flush_interval: Seconds between two flushes.
            max_batch: Most lines kept between flushes; the oldest are dropped beyond it.
        """
        self.write = write
        self.measurement = measurement
        self.flush_interval = flush_interval
        self.max_batch = max_batch
        self._lines: list[str] = []
        self._task: asyncio.Task[None] | None = None

    @classmethod
    def to_influxdb(
        cls, url: str, *, org: str, bucket: str, token: str, **kwargs: Any
    ) -> InfluxLineExporter:
        """An exporter posting to an InfluxDB v2 ``/api/v2/write`` endpoint.

        Args:
            url: Base URL of the InfluxDB server (``http://influx:8086``).
            org: InfluxDB organisation.
            bucket: Bucket to write to.
            token: API token with write access to ``bucket``.
            **kwargs: Passed to the constructor (``measurement``, ``flush_interval``,
                ``max_batch``).
        """
        from urllib.parse import urlencode

        endpoint = f"{url.rstrip('/')}/api/v2/write?" + urlencode(
            {"org": org, "bucket": bucket, "precision": "ns"}
        )

        def post(text: str) -> None:
            req = urllib.request.Request(
                endpoint,
                data=text.encode(),
                method="POST",
                headers={"Authorization": f"Token {token}", "Content-Type": "text/plain"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                resp.read()

        return cls(post, **kwargs)

    def __call__(self, change: ParameterChange) -> None:
        """Buffer ``change`` as one line (values with no line-protocol form are skipped).

        Args:
            change: The parameter change.
        """
        line = influx_line(change, self.measurement)
        if line is not None:
            self._lines.append(line)
            if len(self._lines) > self.max_batch:
                del self._lines[: len(self._lines) - self.max_batch]

    def attach(self, runtime: DomainRuntime) -> InfluxLineExporter:
        """Register on ``runtime`` and start the flush loop.

        Args:
            runtime: A started runtime.
        """
        runtime.on_parameter_change(self)
        self._task = asyncio.get_running_loop().create_task(self._run())
        return self

    async def flush(self) -> None:
        """Send what is buffered now."""
        if not self._lines:
            return
        batch, self._lines = self._lines, []
        try:
            await asyncio.to_thread(self.write, "\n".join(batch) + "\n")
        except Exception as err:
            log.warning("InfluxDB export failed (%d lines dropped): %s", len(batch), err)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.flush_interval)
            await self.flush()

    async def close(self) -> None:
        """Flush and stop."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self.flush()


# -- Prometheus ---------------------------------------------------------------------------


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class PrometheusExporter:
    """Serves ``/metrics`` in the Prometheus text format.

    * ``fsm_param{machine,param,unit}`` — last numeric value of every parameter;
    * ``fsm_param_ok{machine,param}`` — 1 if its quality is ``ok``, else 0;
    * ``fsm_state{machine,state}`` — 1 for the machine's current state.
    """

    def __init__(self, port: int = 9108, host: str = "0.0.0.0") -> None:
        """
        Args:
            port: TCP port to serve on (``0`` picks a free one; see ``port`` after
                :meth:`attach`).
            host: Address to bind.
        """
        self.port = port
        self.host = host
        self.values: dict[tuple[str, str], tuple[float, str, str | None]] = {}
        self.states: dict[str, str] = {}
        self._server: asyncio.Server | None = None

    def on_param(self, change: ParameterChange) -> None:
        """Record a parameter change.

        Args:
            change: The parameter change; non-numeric values are ignored.
        """
        value = change.value
        if isinstance(value, bool):
            value = float(value)
        if isinstance(value, int | float):
            self.values[(change.machine, change.param)] = (
                float(value),
                change.quality,
                change.unit,
            )

    def on_state(self, msg: StateMsg) -> None:
        """Record a state publication.

        Args:
            msg: The state publication.
        """
        self.states[msg.machine] = msg.state

    def render(self) -> str:
        """The metrics page."""
        out = ["# HELP fsm_param Last value of a machine parameter.", "# TYPE fsm_param gauge"]
        for (m, p), (v, _, unit) in sorted(self.values.items()):
            out.append(
                f'fsm_param{{machine="{_label(m)}",param="{_label(p)}",'
                f'unit="{_label(unit or "")}"}} {v!r}'
            )
        out += [
            "# HELP fsm_param_ok 1 if the parameter's quality is ok.",
            "# TYPE fsm_param_ok gauge",
        ]
        for (m, p), (_, q, _) in sorted(self.values.items()):
            out.append(
                f'fsm_param_ok{{machine="{_label(m)}",param="{_label(p)}"}} {1 if q == "ok" else 0}'
            )
        out += ["# HELP fsm_state Current state of a machine (1).", "# TYPE fsm_state gauge"]
        for m, s in sorted(self.states.items()):
            out.append(f'fsm_state{{machine="{_label(m)}",state="{_label(s)}"}} 1')
        out.append(f"# generated {time.time():.3f}")
        return "\n".join(out) + "\n"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await reader.readline()
            while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                pass
            path = request.split()[1].decode() if len(request.split()) > 1 else "/"
            if path.split("?")[0] == "/metrics":
                body, status = self.render().encode(), "200 OK"
            else:
                body, status = b"see /metrics\n", "404 Not Found"
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: text/plain; version=0.0.4\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except (ConnectionError, IndexError):
            pass
        finally:
            writer.close()

    async def attach(self, runtime: DomainRuntime) -> PrometheusExporter:
        """Register on ``runtime``, seed current values, and start serving.

        Args:
            runtime: A started runtime.
        """
        runtime.on_parameter_change(self.on_param)
        runtime.on_state_change(self.on_state)
        from .params import param_state

        for name, host in runtime.hosts.items():
            if host.machine is None:
                continue
            self.states[name] = host.state
            for pname, param in host.cls.fsm_params.items():
                st = param_state(host.machine, pname)
                self.on_param(ParameterChange(name, pname, st.value, st.quality, st.ts, param.unit))
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def close(self) -> None:
        """Stop serving."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
