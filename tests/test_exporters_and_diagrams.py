"""Exporters (InfluxDB line protocol, Prometheus) and the diagram command."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import httpx

from statemachine_dist import DomainRuntime
from statemachine_dist.exporters import InfluxLineExporter, PrometheusExporter, influx_line
from statemachine_dist.runtime import ParameterChange
from statemachine_dist.transport.memory import MemoryBus

from .conftest import LAB_FILE, ROOT
from .helpers import eventually


def test_influx_line_protocol() -> None:
    line = influx_line(ParameterChange("PSU::ps 1", "v,set", 12.5, "ok", 1.5, "V"))
    assert line == r"smd,machine=PSU::ps\ 1,param=v\,set,quality=ok,unit=V value=12.5 1500000000"
    assert influx_line(ParameterChange("A::b", "n", 3, "ok", 2.0)) == (
        "smd,machine=A::b,param=n,quality=ok value=3i 2000000000"
    )
    assert influx_line(ParameterChange("A::b", "s", 'say "hi"', "ok", 0.0)).endswith(
        'value="say \\"hi\\"" 0'
    )
    assert influx_line(ParameterChange("A::b", "f", True, "error", 0.0)).startswith(
        "smd,machine=A::b,param=f,quality=error value=true"
    )
    assert influx_line(ParameterChange("A::b", "x", None, "ok", 0.0)) is None
    assert influx_line(ParameterChange("A::b", "x", float("nan"), "ok", 0.0)) is None


async def test_exporters_on_a_running_lab() -> None:
    import lab

    runtime = DomainRuntime(MemoryBus().transport(), lab.MACHINES, hb_interval=0.2)
    await runtime.start()
    written: list[str] = []
    influx = InfluxLineExporter(written.append, flush_interval=0.05).attach(runtime)
    prom = await PrometheusExporter(port=0, host="127.0.0.1").attach(runtime)
    try:
        await runtime.hosts["PSU::PowerSupply"].submit(_cmd("switch_on"))
        await eventually(lambda: any("param=voltage" in w for w in written), timeout=3)
        await eventually(lambda: prom.states.get("PSU::PowerSupply") == "on")
        async with httpx.AsyncClient() as http:
            text = (await http.get(f"http://127.0.0.1:{prom.port}/metrics")).text
            assert (await http.get(f"http://127.0.0.1:{prom.port}/")).status_code == 404
        assert 'smd_state{machine="PSU::PowerSupply",state="on"} 1' in text
        assert 'smd_param{machine="TEMP::Chiller",param="temp",unit="°C"}' in text
        assert 'smd_param_ok{machine="PSU::PowerSupply",param="voltage"} 1' in text
    finally:
        await influx.close()
        await prom.close()
        await runtime.stop()


def _cmd(event: str):  # type: ignore[no-untyped-def]
    from statemachine_dist.messages import CommandMsg

    return CommandMsg(machine="PSU::PowerSupply", event=event, sender="test")


def test_diagram_command(tmp_path: Path) -> None:
    def run(*args: str) -> str:
        proc = subprocess.run(
            [sys.executable, "-m", "statemachine_dist.cli", "diagram", str(LAB_FILE), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    md = run()
    assert "flowchart TD" in md and "n_LAB__Measurement --> n_PSU__PowerSupply" in md
    assert "n_DAQ__Digitizer -.-> n_TEMP__Chiller" in md  # peer
    assert "## PowerSupply (PSU)" in md and "stateDiagram-v2" in md
    assert md.count("## HVChannel") == 1  # one diagram per class
    out = tmp_path / "lab.svg"
    run("-o", str(out))
    assert out.read_text().startswith("<svg") or "<svg" in out.read_text()
    psu = (tmp_path / "lab.PowerSupply.svg").read_text()
    assert "<svg" in psu and "fault" in psu
    run("-o", str(tmp_path / "lab.md"))
    assert "stateDiagram-v2" in (tmp_path / "lab.md").read_text()


def test_doctest_examples() -> None:
    import doctest

    from statemachine_dist import exporters

    assert doctest.testmod(exporters).failed == 0
