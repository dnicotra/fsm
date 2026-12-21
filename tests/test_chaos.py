"""Chaos test: the example lab across three OS processes while processes are killed and
restarted and their NATS connections are cut and restored at random.

Duration: ``FSM_CHAOS_SECONDS`` (default 15 s; CI uses 20 s). Invariants checked:

1. no proxy reports a non-DEAD state for a dead (killed or cut-off) machine for longer than
   ``3 * hb + eps``;
2. after a recovery, every proxy converges to the machine's true state within 2 s (measured
   from the first heartbeat of the recovered runtime);
3. no rule fires on stale state: the coordinator's automatic ``to_error`` (whose only
   possible cause in this scenario is a DEAD chiller) never fires unless the chiller's
   process was down or the coordinator's own process was cut off.
"""

from __future__ import annotations

import asyncio
import os
import random
import subprocess
import sys
import time
from dataclasses import dataclass, field

import pytest

from labfsm import DistError, Tree
from labfsm.messages import SnapshotReply, SnapshotRequest, decode, encode
from labfsm.proxies import DEAD, UNKNOWN, RemoteMachine, rpc_subject

from .conftest import LAB_FILE, ROOT, NatsServer, _free_port

pytestmark = [pytest.mark.nats, pytest.mark.slow]

HB = 0.25
EPS = 0.5
CONVERGE = 2.0
GROUPS = {"p1": ["PSU", "DAQ"], "p2": ["TEMP"], "p3": ["HV", "LAB"]}
MACHINES = {
    "p1": ["PSU::PowerSupply", "DAQ::Digitizer"],
    "p2": ["TEMP::Chiller"],
    "p3": ["LAB::Measurement", "HV::ch00", "HV::ch01", "HV::ch02", "HV::ch03"],
}


class TcpProxy:
    """A cuttable TCP relay between one process and the nats-server."""

    def __init__(self, target_port: int) -> None:
        self.target_port = target_port
        self.port = _free_port()
        self.is_cut = False
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)

    async def _pump(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.is_cut:
            writer.close()
            return
        try:
            up_r, up_w = await asyncio.open_connection("127.0.0.1", self.target_port)
        except OSError:
            writer.close()
            return
        self._writers |= {writer, up_w}
        await asyncio.gather(self._pump(reader, up_w), self._pump(up_r, writer))
        self._writers -= {writer, up_w}

    def cut(self) -> None:
        self.is_cut = True
        for w in list(self._writers):
            w.close()

    def restore(self) -> None:
        self.is_cut = False

    async def close(self) -> None:
        self.cut()
        if self._server is not None:
            self._server.close()


@dataclass
class Group:
    name: str
    proxy: TcpProxy
    proc: subprocess.Popen[bytes] | None = None
    down_since: float | None = None  # wall time when killed or cut
    cut: bool = False
    windows: list[tuple[float, float]] = field(default_factory=list)  # (down, up) wall times

    @property
    def is_down(self) -> bool:
        return self.down_since is not None

    def spawn(self) -> None:
        cmd = [
            sys.executable,
            "-m",
            "labfsm.cli",
            "run",
            str(LAB_FILE),
            "--bus",
            f"nats://127.0.0.1:{self.proxy.port}",
            "--hb-interval",
            str(HB),
            "--log-level",
            "ERROR",
        ]
        for d in GROUPS[self.name]:
            cmd += ["--domain", d]
        self.proc = subprocess.Popen(
            cmd, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    def went_down(self) -> None:
        self.down_since = time.time()

    def came_up(self) -> None:
        assert self.down_since is not None
        self.windows.append((self.down_since, time.time()))
        self.down_since = None


async def truth(tree: Tree, name: str) -> str | None:
    """The machine's real state, by a fresh snapshot request (None if unreachable)."""
    try:
        data = await tree.transport.request(
            rpc_subject(name, "snapshot"),
            encode(SnapshotRequest(machine=name, with_meta=False)),
            timeout=0.5,
        )
    except DistError:
        return None
    return decode(SnapshotReply, data).state


async def test_chaos(fresh_nats_server: NatsServer) -> None:
    duration = float(os.environ.get("FSM_CHAOS_SECONDS", "15"))
    rng = random.Random(int(os.environ.get("FSM_CHAOS_SEED", str(int(time.time())))))
    groups = {g: Group(g, TcpProxy(fresh_nats_server.port)) for g in GROUPS}
    for g in groups.values():
        await g.proxy.start()
        g.spawn()
    observer = Tree.connect(fresh_nats_server.url, hb_interval=HB)
    await observer.start()
    violations: list[str] = []
    rule_errors: list[float] = []
    all_names = [n for names in MACHINES.values() for n in names]
    remotes: dict[str, RemoteMachine] = {}

    def on_change(remote: RemoteMachine, kind: str) -> None:
        tr = remote.last_transition
        if (
            kind == "state"
            and remote.name == "LAB::Measurement"
            and tr is not None
            and tr.sender == "rule"
            and tr.event == "to_error"
        ):
            rule_errors.append(tr.ts)

    try:
        for n in all_names:
            remotes[n] = (await observer.get(n)).remote
        remotes["LAB::Measurement"].add_listener(on_change)
        await wait_all_alive(remotes, 20)

        async def watch_dead() -> None:
            """Invariant 1, sampled every 20 ms."""
            while True:
                now = time.time()
                for g in groups.values():
                    if g.down_since is not None and now - g.down_since > 3 * HB + EPS:
                        for n in MACHINES[g.name]:
                            if remotes[n].state != DEAD:
                                violations.append(
                                    f"{n} reported {remotes[n].state} "
                                    f"{now - g.down_since:.2f} s after its process went down"
                                )
                await asyncio.sleep(0.02)

        async def converge(g: Group, since: float) -> None:
            """Invariant 2 for the machines of ``g``."""
            await wait_heartbeat(observer, GROUPS[g.name], since, timeout=20)
            t0 = time.monotonic()
            for n in MACHINES[g.name]:
                while True:
                    real = await truth(observer, n)
                    seen = remotes[n].state
                    if real is not None and seen == real:
                        break
                    if time.monotonic() - t0 > CONVERGE:
                        violations.append(
                            f"{n}: proxy says {seen}, machine is {real} "
                            f"{time.monotonic() - t0:.2f} s after recovery"
                        )
                        break
                    await asyncio.sleep(0.02)

        async def poke() -> None:
            """Keep the coordinator busy so its rules have something to do."""
            lab = await observer.get("LAB::Measurement")
            while True:
                await asyncio.sleep(rng.uniform(0.05, 0.2))
                event = {
                    "idle": "configure",
                    "error": "recover",
                    "ready": "start",
                    "running": "stop",
                }.get(lab.state)
                if event:
                    try:
                        await lab.send(event, timeout=2)
                    except Exception:
                        pass

        watcher = asyncio.ensure_future(watch_dead())
        poker = asyncio.ensure_future(poke())
        checks: list[asyncio.Future[None]] = []
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            await asyncio.sleep(rng.uniform(0.5, 1.5))
            g = rng.choice(list(groups.values()))
            if g.is_down:
                since = time.time()
                if g.cut:
                    g.proxy.restore()
                    g.cut = False
                else:
                    g.spawn()
                g.came_up()
                checks.append(asyncio.ensure_future(converge(g, since)))
            elif not any(x.is_down for x in groups.values()):
                if rng.random() < 0.5:
                    assert g.proc is not None
                    g.proc.kill()
                    g.proc.wait(5)
                else:
                    g.proxy.cut()
                    g.cut = True
                g.went_down()
        # recover everything and check the final convergence
        for g in groups.values():
            if g.is_down:
                since = time.time()
                if g.cut:
                    g.proxy.restore()
                    g.cut = False
                else:
                    g.spawn()
                g.came_up()
                checks.append(asyncio.ensure_future(converge(g, since)))
        await asyncio.gather(*checks)
        watcher.cancel()
        poker.cancel()
        await wait_all_alive(remotes, 20)
        for n in all_names:
            assert remotes[n].state not in (DEAD, UNKNOWN)
        await deterministic_phase(observer, groups, rule_errors, violations, converge)

        # Invariant 3: to_error may only fire while the chiller (p2) was down or the
        # coordinator (p3) was cut off; allow 1 s for the views to catch up.
        allowed = groups["p2"].windows + [w for w in groups["p3"].windows]
        for ts in rule_errors:
            if not any(lo - 0.2 <= ts <= hi + 3 * HB + 1.0 for lo, hi in allowed):
                violations.append(
                    f"to_error fired at {ts:.2f} with the chiller alive and "
                    f"the coordinator connected"
                )
        print(
            f"chaos: {len(rule_errors)} automatic to_error, "
            f"{sum(len(g.windows) for g in groups.values())} outages"
        )
        if os.environ.get("FSM_CHAOS_DEBUG"):
            print(
                "rule_errors",
                rule_errors,
                "allowed",
                allowed,
                {g.name: g.windows for g in groups.values()},
            )
        assert not violations, "\n".join(violations[:20])
    finally:
        await observer.close()
        for g in groups.values():
            if g.proc is not None and g.proc.poll() is None:
                g.proc.terminate()
                try:
                    g.proc.wait(5)
                except subprocess.TimeoutExpired:
                    g.proc.kill()
            await g.proxy.close()


async def deterministic_phase(observer, groups, rule_errors, violations, converge) -> None:  # type: ignore[no-untyped-def]
    """Invariant 3, deterministically: with the coordinator ``ready``, the PSU/DAQ process
    goes away (network cut, then crash) and comes back: its machines are DEAD, then
    UNKNOWN, then fresh, and ``to_error`` must not fire on any of it. Then the chiller's
    process dies: ``to_error`` must fire (positive control)."""
    lab = await observer.get("LAB::Measurement")
    chiller = await observer.get("TEMP::Chiller")
    configured = False
    for _ in range(100):
        state = lab.state
        try:
            if state == "ready" and configured:
                break
            if state == "error":
                await lab.send("recover", timeout=3)
            elif state == "running":
                await lab.send("stop", timeout=3)
            elif state == "ready":
                await lab.send("shutdown", timeout=3)
            elif state == "idle":
                await lab.send("configure", timeout=3)
                configured = True
        except Exception as err:
            if os.environ.get("FSM_CHAOS_DEBUG"):
                print("deterministic phase:", state, type(err).__name__, err)
            await asyncio.sleep(0.1)
    await lab.wait_for("ready", timeout=5)
    await chiller.wait_for("stable", timeout=10)
    before = len(rule_errors)
    p1 = groups["p1"]
    for how in ("cut", "kill"):
        since = time.time()
        if how == "cut":
            p1.proxy.cut()
        else:
            p1.proc.kill()
            p1.proc.wait(5)
        await asyncio.sleep(3 * HB + 1.0)
        if how == "cut":
            p1.proxy.restore()
        else:
            p1.spawn()
        await converge(p1, since)
        await asyncio.sleep(0.5)
        if len(rule_errors) != before or lab.state != "ready":
            violations.append(f"to_error fired while only PSU/DAQ were {how} (stale, not faulty)")
    p2 = groups["p2"]
    p2.went_down()
    p2.proc.kill()
    p2.proc.wait(5)
    try:
        await lab.wait_for("error", timeout=3 * HB + 2)
    except TimeoutError:
        violations.append("to_error did not fire when the chiller died")
    else:
        # Invariant 3 counts the transitions published with sender "rule": if this one
        # is not counted, the invariant checks nothing.
        for _ in range(50):
            if len(rule_errors) > before:
                break
            await asyncio.sleep(0.02)
        else:
            violations.append("to_error fired but was not published as fired by a rule")
    since = time.time()
    p2.spawn()
    p2.came_up()
    await converge(p2, since)


async def wait_all_alive(remotes: dict[str, RemoteMachine], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while any(r.state in (DEAD, UNKNOWN) for r in remotes.values()):
        if time.monotonic() > deadline:
            raise TimeoutError({n: r.state for n, r in remotes.items()})
        await asyncio.sleep(0.05)


async def wait_heartbeat(tree: Tree, domains: list[str], since: float, timeout: float) -> None:
    """Wait for a heartbeat of every domain received after wall time ``since``."""
    deadline = time.monotonic() + timeout
    start_mono = time.monotonic() - (time.time() - since)
    while True:
        if all(
            (w := tree.directory.domains.get(d)) is not None and w.last >= start_mono
            for d in domains
        ):
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"no heartbeat from {domains}")
        await asyncio.sleep(0.02)
