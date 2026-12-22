"""CLI smoke tests: every command, as a subprocess, against the lab on a real nats-server;
and the CLI's errors when there is no server or nothing to host."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import time
from typing import Any

import pytest
from typer.testing import CliRunner

from labfsm import DistributedStateMachine, DomainRuntime, State
from labfsm import cli as cli_module
from labfsm.messages import ArgMeta
from labfsm.transport import make_transport

from .conftest import LAB_MACHINES, ROOT, NatsLab, NatsServer, _free_port


def cli(
    server: NatsServer, *args: str, ok: bool = True, code: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``labfsm ARGS --bus URL`` and check its exit status (0 if ``ok``,
    1 for a refused operation, or ``code``)."""
    cmd = [sys.executable, "-m", "labfsm.cli", *args, "--bus", server.url]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=30)
    expected = code if code is not None else (0 if ok else 1)
    assert proc.returncode == expected, (args, proc.stdout, proc.stderr)
    return proc


def test_send_keeps_text_where_the_event_declares_text() -> None:
    def parse(raw: str, **meta: Any) -> Any:
        return cli_module._parse_arg(raw, ArgMeta(name="x", **meta))

    assert parse("42", type="str") == "42"
    assert parse("null", type="str") == "null"
    assert parse("null", type="str", nullable=True) is None
    assert parse("42", type="int") == 42
    assert parse("1", type="enum", choices=["1", "2"]) == "1"
    assert parse("1", type="enum", choices=[1, 2]) == 1
    assert cli_module._parse_arg("42", None) == 42


def test_send_refuses_timeout_as_an_event_argument() -> None:
    result = CliRunner().invoke(cli_module.app, ["send", "D::m", "start", "timeout=3"])
    assert result.exit_code == 2
    text = re.sub(r"\x1b\[[0-9;]*m", "", result.output)  # coloured in GitHub Actions
    assert "--timeout" in text


@pytest.mark.nats
async def test_cli_event_arguments(fresh_nats_server: NatsServer) -> None:
    class Run(DistributedStateMachine, domain="CLI", name="run"):
        idle = State(initial=True)
        running = State()
        start = idle.to(running)
        stop = running.to(idle)
        got: tuple[int, str] | None = None

        def on_start(self, run: int, comment: str = "") -> None:
            self.got = (run, comment)

    runtime = DomainRuntime(make_transport(fresh_nats_server.url), [Run], hb_interval=0.25)
    await runtime.start()
    try:

        async def run(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return await asyncio.to_thread(cli, fresh_nats_server, *args, **kwargs)

        out = (await run("get", "CLI::run")).stdout
        assert "events: start(run: int, comment: str = '')" in out
        data = json.loads((await run("get", "CLI::run", "--json")).stdout)
        assert [a["name"] for a in data["event_args"]["start"]] == ["run", "comment"]
        err = (await run("send", "CLI::run", "start", ok=False)).stderr
        assert "ArgumentRejected: start: missing argument 'run'" in err
        out = (await run("send", "CLI::run", "start", "run=42", "comment=7")).stdout
        assert out.strip() == "running"
        assert runtime.hosts["CLI::run"].machine.got == (42, "7")  # type: ignore[union-attr]
    finally:
        await runtime.stop()


@pytest.mark.nats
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


# -- errors without a server / with nothing to host ------------------------------------------


def test_client_command_gives_up_without_a_server() -> None:
    """With nobody listening, a client command fails within its connect timeout (it used to
    retry forever, printing nothing)."""
    url = f"nats://127.0.0.1:{_free_port()}"
    cmd = [sys.executable, "-m", "labfsm.cli", "tree", "--bus", url]
    start = time.monotonic()
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=30)
    elapsed = time.monotonic() - start
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert proc.stderr.strip() == f"error: cannot reach the NATS server at {url}"
    assert proc.stdout == ""
    assert elapsed < cli_module.CONNECT_TIMEOUT + 10


@pytest.mark.parametrize(
    "args",
    [
        ["tree"],
        ["get", "PSU::PowerSupply"],
        ["send", "LAB::Measurement", "configure"],
        ["set", "PSU::PowerSupply.v_set", "12"],
        ["watch", "*"],
        ["take", "LAB::Measurement"],
    ],
    ids=lambda args: args[0],
)
def test_every_client_command_gives_up_without_a_server(
    args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_module, "CONNECT_TIMEOUT", 0.3)
    url = f"nats://127.0.0.1:{_free_port()}"
    result = CliRunner().invoke(cli_module.app, [*args, "--bus", url])
    assert result.exit_code == 1, result.output
    assert result.stderr.strip() == f"error: cannot reach the NATS server at {url}"


def test_run_unknown_domain_is_a_usage_error() -> None:
    file = ROOT / "examples" / "hello" / "heater.py"
    result = CliRunner().invoke(cli_module.app, ["run", str(file), "-d", "NOPE"])
    assert result.exit_code == 2, result.output
    assert "no machine in domain(s) ['NOPE']" in result.stderr
    assert "Traceback" not in result.output
    assert not isinstance(result.exception, ValueError)


async def test_only_clients_give_up_the_first_connection() -> None:
    """``initial_connect_timeout`` (what the CLI's client commands use) bounds the first
    connection; without it (runtimes, ``labfsm run``) the transport keeps trying."""
    pytest.importorskip("nats")
    from labfsm.errors import BusUnreachable
    from labfsm.transport.nats import NatsTransport

    url = f"nats://127.0.0.1:{_free_port()}"
    client = NatsTransport(url, initial_connect_timeout=0.3)
    with pytest.raises(BusUnreachable, match="cannot reach the NATS server at"):
        await client.connect()
    assert not client.connected
    await client.close()

    runtime = NatsTransport(url)
    with pytest.raises(TimeoutError):  # still retrying when we stop waiting
        await asyncio.wait_for(runtime.connect(), 1.0)
    await runtime.close()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["run", "nope.py"], "'nope.py' does not exist"),
        (
            ["run", "examples/hello/heater.py", "--config", "nope.yaml"],
            "'nope.yaml' does not exist",
        ),
        (["run", "examples/hello"], "is a directory"),
        (["diagram", "nope.py"], "'nope.py' does not exist"),
    ],
    ids=["run-file", "run-config", "run-directory", "diagram-file"],
)
def test_missing_file_is_a_usage_error(
    args: list[str], message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(ROOT)
    result = CliRunner().invoke(cli_module.app, args)
    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert not isinstance(result.exception, FileNotFoundError)


def test_version() -> None:
    from labfsm import __version__

    result = CliRunner().invoke(cli_module.app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"labfsm {__version__}"
