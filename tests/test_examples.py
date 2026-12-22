"""Every example runs as documented (the docs quote their output)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from labfsm import instance
from labfsm.testing import TreeFactory

from .conftest import ROOT, _free_port

EXAMPLES = {
    "hello/heater.py": [
        "state: off | events allowed: ['switch_on']",
        "switch_on -> heating",
        "rejected: target: 90.0 is outside range [20, 70]",
        "state: overheated",
        "reset -> off",
    ],
    "interlock/vacuum_hv.py": [
        "ramp_up refused while vented: Can't Ramp up when in Off.",
        "HV on at 1000 V",
        "vacuum lost -> HV tripped",
        "gauge DEAD -> HV tripped",
    ],
    "ramp/hv_ramp.py": [
        "ramp_up -> ramping",
        "on at 1000 V",
        "ramp_down during the ramp -> off",
        "ramp_up raised CommandInterrupted",
        "spark -> tripped: the ramp stopped at 600 V, output 0 V",
        "abort -> True",
        "held in ramping at",
    ],
    "crate/crate.py": [
        "crate on | 16 on",
        "ch03 tripped -> crate partial",
        "ch03 excluded -> crate on | excluded: ['HV::ch03']",
        "three more trips -> crate fault | 12 on, 4 tripped",
        "power_off -> crate off | 15 off, 1 tripped",
    ],
    "instrument/bench_psu.py": [
        "connected to SIMCO,PSU-3005,0001,1.2",
        "output on: 12.0 V, 1.5 A",
        "state offline | voltage: error - OSError: write failed: device disconnected",
        "link back -> state off",
        "after a crash and a restart -> state on (resumed from OUTP?)",
        "stopped normally -> output off",
    ],
    "daq/daq_machine.py": [
        "ready",
        "run 1: ",
        "run_000002.dat",
        "header of run 1: {'bias_V': 80.0, 'bias_state': 'on'",
    ],
    "lab/drive.py": [
        "configure -> ready",
        "start -> running",
        "shutdown -> idle",
    ],
}


@pytest.mark.parametrize("script", sorted(EXAMPLES))
def test_example_runs(script: str) -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "examples" / script)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    for line in EXAMPLES[script]:
        assert line in proc.stdout, (line, proc.stdout)


MACHINE_FILES = [
    "hello/heater.py",
    "interlock/vacuum_hv.py",
    "crate/crate.py",
    "ramp/hv_ramp.py",
    "instrument/bench_psu.py",
    "daq/daq_machine.py",
    "lab/lab.py",
]


@pytest.mark.parametrize("script", MACHINE_FILES)
def test_example_loads_for_fsm_run(script: str) -> None:
    """`labfsm diagram` loads the file the way `labfsm run` does."""
    proc = subprocess.run(
        [sys.executable, "-m", "labfsm.cli", "diagram", str(ROOT / "examples" / script)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "stateDiagram-v2" in proc.stdout


async def test_the_daq_example_fails_safe(tree_factory: TreeFactory, tmp_path: Path) -> None:
    """The DAQ guide's "Failure behaviour": the DAQ process disappears during a run."""
    path = ROOT / "examples" / "daq" / "daq_machine.py"
    spec = importlib.util.spec_from_file_location("daq_machine", path)
    assert spec is not None and spec.loader is not None
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    port = _free_port()
    script = str(path.with_name("daq_server.py"))
    server = subprocess.Popen(
        [sys.executable, script, "--port", str(port), "--out", str(tmp_path)],
        stdout=subprocess.PIPE,
    )
    try:
        assert server.stdout is not None
        server.stdout.readline()  # listening
        tree = await tree_factory(
            example.RunControl, example.Bias, instance(example.Digitizer, port=port)
        )
        control, daq = await tree.get("RUN::control"), await tree.get("DAQ::digitizer")
        await daq.wait_param("daq_state", lambda s: s == "IDLE")
        await control.send("configure")
        await control.wait_for("ready", timeout=10)
        await control.send("start")
        await daq.wait_param("event_count", lambda n: n > 0)
        server.kill()
        await control.wait_for("error", timeout=10)
        assert daq.state == "error"
        health = [daq.params[n] for n in ("daq_state", "event_count", "rate", "current_file")]
        assert [p.quality for p in health] == ["error"] * 4
        assert health[1].value > 0 and health[3].value.endswith("run_000001.dat")  # kept
    finally:
        server.kill()
        server.communicate()
