# Serial instrument

A SCPI bench power supply on a serial port — the pattern to copy for real hardware. It runs
against a built-in simulator by default.
[`examples/instrument/bench_psu.py`](https://github.com/dnicotra/labfsm/blob/main/examples/instrument/bench_psu.py)

**Shows:** blocking driver calls in the machine's worker thread, a lock around each
transaction, a reader that raises (quality `error`) versus a `link` parameter for rules,
an `offline` state, an `async` multi-step callback with `run_blocking`, a `reconnect()`
hook, constructor arguments from `deploy.yaml`, and the
[lifecycle hooks](../guides/instruments.md#restarts-and-shutdown): `fsm_resume()` asking
the supply whether its output is on after a crash, `fsm_shutdown()` switching it off on a
normal stop.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> off
    off --> on : switch_on
    on --> off : switch_off
    off --> offline : link_lost
    on --> offline : link_lost
    offline --> off : link_back
```

## Run it

```console
$ python examples/instrument/bench_psu.py
connected to SIMCO,PSU-3005,0001,1.2
output on: 12.0 V, 1.5 A
unplugging the cable...
state offline | voltage: error - OSError: write failed: device disconnected
link back -> state off
after a crash and a restart -> state on (resumed from OUTP?)
stopped normally -> output off
```

On real hardware (`pip install "labfsm[visa]"`):

```yaml title="examples/instrument/deploy.yaml"
--8<-- "examples/instrument/deploy.yaml"
```

```console
$ labfsm run examples/instrument/bench_psu.py --config examples/instrument/deploy.yaml --ui
```

## The driver

```python
--8<-- "examples/instrument/bench_psu.py:scpi"
```

## The machine

```python
--8<-- "examples/instrument/bench_psu.py:machine"
```

The [Wrapping instruments](../guides/instruments.md) guide discusses each pattern.
