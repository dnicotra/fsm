"""CLI smoke tests: every command, as a subprocess, against the lab on a real nats-server."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from .conftest import LAB_MACHINES, ROOT, NatsLab, NatsServer

pytestmark = pytest.mark.nats


def cli(
    server: NatsServer, *args: str, ok: bool = True, code: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``statemachine-dist ARGS --bus URL`` and check its exit status (0 if ``ok``,
    1 for a refused operation, or ``code``)."""
    cmd = [sys.executable, "-m", "statemachine_dist.cli", *args, "--bus", server.url]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=30)
    expected = code if code is not None else (0 if ok else 1)
    assert proc.returncode == expected, (args, proc.stdout, proc.stderr)
    return proc


async def test_cli_commands(fresh_nats_server: NatsServer) -> None:
    server = fresh_nats_server
    lab = NatsLab(server, hb=0.25)
    await lab.start(LAB_MACHINES)
    try:
        # tree
        out = cli(server, "tree", "--wait", "0.6").stdout
        assert "LAB::Measurement  idle" in out
        assert "├─ PSU::PowerSupply  off" in out
        assert "└─ HV::ch03  off" in out
        data = json.loads(cli(server, "tree", "--wait", "0.6", "--json").stdout)
        assert data["LAB::Measurement"]["state"] == "idle"
        assert "TEMP::Chiller" in data["LAB::Measurement"]["children"]

        # get
        out = cli(server, "get", "PSU::PowerSupply").stdout
        assert out.startswith("PSU::PowerSupply  off")
        assert "events: switch_on" in out and "v_set = 0 V" in out
        assert cli(server, "get", "PSU::PowerSupply.v_set").stdout.strip() == "0 V"
        assert json.loads(cli(server, "get", "PSU::PowerSupply.v_set", "--json").stdout) == {
            "value": 0.0,
            "quality": "ok",
        }

        # set
        assert cli(server, "set", "PSU::PowerSupply.v_set", "12").stdout.strip() == "12.0"
        err = cli(server, "set", "PSU::PowerSupply.v_set", "99", ok=False).stderr
        assert "SettingRejected" in err and "range" in err

        # send (with key=value arguments ignored by this event) and rejection
        assert cli(server, "send", "LAB::Measurement", "configure").stdout.strip() == "ready"
        err = cli(server, "send", "LAB::Measurement", "recover", ok=False).stderr
        assert "TransitionNotAllowed" in err
        err = cli(server, "send", "LAB::Measurement", "configure", "x", code=2)  # usage
        assert "key=value" in err.stderr

        # watch: streams parameter changes of the cooling chiller
        out = cli(
            server, "watch", "TEMP::*", "--count", "2", "--duration", "10", "--wait", "0.6"
        ).stdout
        lines = out.strip().splitlines()
        assert len(lines) == 2 and all("TEMP::Chiller" in line for line in lines)

        # take / release, with another user rejected meanwhile
        assert "owned by alice" in cli(server, "take", "LAB::Measurement", "--as", "alice").stdout
        err = cli(server, "send", "PSU::PowerSupply", "switch_off", "--as", "bob", ok=False).stderr
        assert "NotOwner" in err and "alice" in err
        err = cli(server, "take", "PSU::PowerSupply", "--as", "bob", ok=False).stderr
        assert "NotOwner" in err
        out = cli(server, "tree", "--wait", "0.6").stdout
        assert "LAB::Measurement  ready  owner=alice" in out
        assert "PSU::PowerSupply  on  owner=alice" in out
        cli(server, "release", "LAB::Measurement", "--as", "alice")
        assert (
            cli(server, "send", "PSU::PowerSupply", "switch_off", "--as", "bob").stdout.strip()
            == "off"
        )

        # exclude / include
        cli(server, "exclude", "LAB::Measurement", "HV::ch01")
        assert "HV::ch01  on  (excluded)" in cli(server, "tree", "--wait", "0.6").stdout
        cli(server, "include", "LAB::Measurement", "HV::ch01")
        assert "(excluded)" not in cli(server, "tree", "--wait", "0.6").stdout

        # manual
        cli(server, "manual", "HV::ch00", "on")
        assert "HV::ch00  on  MANUAL" in cli(server, "tree", "--wait", "0.6").stdout
        cli(server, "manual", "HV::ch00", "off")
        assert "MANUAL" not in cli(server, "tree", "--wait", "0.6").stdout

        # unknown machine
        err = cli(server, "send", "NOPE::x", "go", ok=False).stderr
        assert "MachineDead" in err
    finally:
        await lab.close()
