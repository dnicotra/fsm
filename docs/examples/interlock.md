# Vacuum interlock

A pumping station and a high-voltage supply in two domains. The HV may only ramp up while
the vacuum is good and trips by itself when it is lost — or when the gauge's process dies.
[`examples/interlock/vacuum_hv.py`](https://github.com/dnicotra/labfsm/blob/main/examples/interlock/vacuum_hv.py)

**Shows:** `Peer`, a predicate used both as a guard (`cond=`) and as a rule (`.when()`),
`~` on a stale-aware predicate, hysteresis with two thresholds, `name=`, `tree.kill()`,
an interrupting `ramp_down`.

```mermaid
stateDiagram-v2
    direction LR
    state "VAC::gauge" as G {
        [*] --> vented
        vented --> pumping : pump
        pumping --> good : reached (p < 1e-5)
        good --> pumping : lost (p > 1e-4)
        pumping --> vented : vent
        good --> vented : vent
    }
    state "HV::supply" as H {
        [*] --> off
        off --> ramping : ramp_up [vacuum good]
        ramping --> on : ramped (V > 990)
        ramping --> tripped : trip (vacuum not good)
        on --> tripped : trip (vacuum not good)
        on --> off : ramp_down
        ramping --> off : ramp_down
        tripped --> off : reset
    }
```

## Run it

```console
$ python examples/interlock/vacuum_hv.py
ramp_up refused while vented: Can't Ramp up when in Off.
vacuum good: 9.0e-06 mbar
HV on at 1000 V
vacuum lost -> HV tripped
killing the gauge's process...
gauge DEAD -> HV tripped
```

In two processes (start `nats-server -js` first):

```console
$ labfsm run examples/interlock/vacuum_hv.py --bus nats://127.0.0.1:4222 --domain VAC
$ labfsm run examples/interlock/vacuum_hv.py --bus nats://127.0.0.1:4222 --domain HV --ui
```

[Going distributed](../getting-started/distributed.md) walks through this split.

## The gauge

```python
--8<-- "examples/interlock/vacuum_hv.py:gauge"
```

## The high voltage

```python
--8<-- "examples/interlock/vacuum_hv.py:hv"
```

## Why `~vacuum.is_("good")` is safe

While the gauge is `DEAD`, `is_("good")` is *false*, so `~` makes the trip fire. While the
gauge is `UNKNOWN` (being resynchronised), `is_("good")` is *unknown*, `~` keeps it
unknown, and nothing fires — the HV is not tripped by a hiccup. See
[stale information](../guides/rules.md#stale-information).
