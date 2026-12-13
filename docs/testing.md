# Testing

Enable the fixtures in your `conftest.py`:

```python
pytest_plugins = ["statemachine_dist.testing"]
```

```python
import pytest
from statemachine_dist.testing import FakeInstrument

@pytest.mark.machines(Measurement, PowerSupply, Chiller, hb_interval=0.1)
async def test_trip(tree):
    psu = await tree.get("PSU::PowerSupply")
    await psu.params.v_set.set(12)
    await psu.send("switch_on")
    tree.machine("PSU::PowerSupply").dev.set("LOAD", 5.0)   # local access to the object
    await psu.wait_for("fault")
    await (await tree.get("LAB::Measurement")).wait_for("error")
```

- `tree` — a started `Tree.local` of the machines named by `@pytest.mark.machines(...)`;
  `tree_factory(*machines, **kwargs)` builds more. Trees are closed after the test.
- `smd_registry` (automatic) — a fresh machine registry per test.
- `FakeInstrument` — a thread-safe SCPI-flavoured simulator with blocking latency and fault
  injection (`fail()`, `heal()`); subclass it and override `compute()` for physics.
- Fault injection on local trees: `await tree.kill("PSU")` (process crash),
  `tree.revive("PSU")`, `tree.disconnect("PSU")` / `tree.reconnect("PSU")` (network drop),
  `await tree.settle()` (wait until nothing is pending).
- Handles: `await handle.wait_for("state")`, `await handle.wait_param("x", lambda v: v > 1)`.

## This project's own tests

```console
$ pytest                     # everything; NATS tests are skipped without nats-server
$ pytest -m "not nats"       # in-process only
$ SMD_CHAOS_SECONDS=120 pytest tests/test_chaos.py
```

The example-lab integration tests run twice: in one process on the in-memory bus, and
split across three OS processes over a real nats-server. The chaos test kills, restarts and
cuts the network of those processes at random and checks the liveness, convergence and
"no rule fires on stale state" invariants.
