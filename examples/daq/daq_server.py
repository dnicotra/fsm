"""A stand-in for real data-acquisition software: a separate process that owns the data
path. It knows nothing about labfsm. It writes events straight to disk and offers a tiny
control interface (one JSON line per request over TCP):

    {"cmd": "status"}                                  -> state, rate, events, file, ...
    {"cmd": "configure", "trigger": 25.0}              -> takes ~1 s, then READY
    {"cmd": "start", "run": 42, "metadata": {...}}     -> RUNNING, writes run_000042.dat
    {"cmd": "stop"}                                    -> flushes, then READY

Run it on its own (the labfsm side is examples/daq/daq_machine.py):

    python examples/daq/daq_server.py --port 7531 --out /tmp/runs
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import struct
import time
from pathlib import Path
from typing import Any


class Daq:
    def __init__(self, out_dir: Path, rate: float = 2000.0) -> None:
        self.out_dir = out_dir
        self.rate = rate
        self.state = "IDLE"
        self.events = 0
        self.run: int | None = None
        self.file: Path | None = None
        self.trigger = 0.0
        self._tasks: set[asyncio.Task[None]] = set()

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def status(self) -> dict[str, object]:
        return {
            "state": self.state,
            "events": self.events,
            "run": self.run,
            "file": str(self.file) if self.file else "",
            "rate": self.rate if self.state == "RUNNING" else 0.0,
        }

    async def configure(self, trigger: float) -> None:
        self.state = "CONFIGURING"
        self.trigger = trigger
        await asyncio.sleep(1.0)  # loading firmware, calibrating...
        self.state = "READY"

    async def acquire(self, run: int, metadata: dict[str, object]) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.file = self.out_dir / f"run_{run:06d}.dat"
        self.run, self.events, self.state = run, 0, "RUNNING"
        header = {"run": run, "trigger_mV": self.trigger, "started": time.time(), **metadata}
        with self.file.open("wb") as f:
            f.write((json.dumps(header) + "\n").encode())  # conditions next to the data
            while self.state == "RUNNING":
                batch = int(self.rate / 20)
                for _ in range(batch):  # timestamp, amplitude: the bulk data path
                    f.write(struct.pack("<df", time.time(), random.gauss(self.trigger, 5)))
                self.events += batch
                await asyncio.sleep(0.05)
        self.state = "STOPPING"
        await asyncio.sleep(0.3)  # flushing buffers
        self.state = "READY"

    async def handle(self, request: dict[str, object]) -> dict[str, object]:
        cmd = request.get("cmd")
        if cmd == "status":
            return self.status()
        if cmd == "configure" and self.state in ("IDLE", "READY"):
            self._spawn(self.configure(float(request.get("trigger", 25.0))))  # type: ignore[arg-type]
            return {"ok": True}
        if cmd == "start" and self.state == "READY":
            meta = request.get("metadata") or {}
            self._spawn(self.acquire(int(request["run"]), dict(meta)))  # type: ignore[arg-type, call-overload]
            return {"ok": True}
        if cmd == "stop" and self.state == "RUNNING":
            self.state = "STOPPING"
            return {"ok": True}
        return {"ok": False, "error": f"cannot {cmd} while {self.state}"}


async def serve(port: int, out_dir: Path) -> None:
    daq = Daq(out_dir)

    async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                reply = await daq.handle(json.loads(line))
                writer.write((json.dumps(reply) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(client, "127.0.0.1", port)
    print(f"daq_server: listening on 127.0.0.1:{port}, writing to {out_dir}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=7531)
    parser.add_argument("--out", type=Path, default=Path("runs"))
    args = parser.parse_args()
    asyncio.run(serve(args.port, args.out))
