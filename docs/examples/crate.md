# HV crate

Sixteen high-voltage channels, each its own machine, powered and supervised as a group by a
crate machine.
[`examples/crate/crate.py`](https://github.com/dnicotra/labfsm/blob/main/examples/crate/crate.py)

**Shows:** `instance(...)` for many instances of one class, `Children("HV::ch{00..15}")`,
`all` / `any` / `count` predicates, commands to a whole group with `asyncio.gather`,
excluding a channel at run time, an interrupting `power_off`.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> off
    off --> ramping : power_on
    ramping --> on : all_on (all on)
    on --> partial : degraded (any off or tripped)
    partial --> on : recovered (all on)
    ramping --> fault : too_many_trips (3+ tripped)
    on --> fault : too_many_trips
    partial --> fault : too_many_trips
    ramping --> off : power_off
    on --> off : power_off
    partial --> off : power_off
    fault --> off : power_off
```

## Run it

```console
$ python examples/crate/crate.py
crate on | 16 on
ch03 tripped -> crate partial
ch03 excluded -> crate on | excluded: ['HV::ch03']
three more trips -> crate fault | 12 on, 4 tripped
power_off -> crate off | 15 off, 1 tripped
```

The last line shows the excluded `ch03` untouched: the crate no longer commands it.

## A channel

```python
--8<-- "examples/crate/crate.py:channel"
```

## The crate

```python
--8<-- "examples/crate/crate.py:crate"
```

## Declaring the instances

```python
MACHINES = [Crate, *[instance(Channel, name=f"ch{i:02d}", number=i) for i in range(16)]]
```

`labfsm run crate.py --domain HV` hosts the 16 channels, `--domain CRATE` the crate — on the
same PC or on two.

## Things to try

- `labfsm include CRATE::crate HV::ch03` after the run, and watch the crate become `partial`.
- `labfsm manual HV::ch00 on`, then `power_off`: `ch00` stays on, the crate sees it.
- Send `power_off` while `power_on` is still switching the channels on: it interrupts
  `power_on` instead of waiting ([interruptible commands](../guides/commands.md)).
- Replace the `asyncio.gather` with `await self.chans.send("switch_on")`, which raises an
  `ExceptionGroup` if a channel refuses.
