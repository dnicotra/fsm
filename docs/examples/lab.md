# The example lab

Everything together: a power supply, a chiller, a digitizer and four HV channels, each its
own machine, coordinated by a `Measurement` machine, with a synoptic web page.
[`examples/lab/`](https://github.com/dnicotra/labfsm/tree/main/examples/lab)

![The lab's synoptic](../assets/screenshots/ui-synoptic.png){ .screenshot }

```mermaid
flowchart TB
    M["LAB::Measurement"] --> PSU["PSU::PowerSupply"]
    M --> CH["TEMP::Chiller"]
    M --> D["DAQ::Digitizer"]
    M --> HV["HV::ch00 … HV::ch03"]
    D -. "peer: start_acq only while stable" .-> CH
```

| file | contents |
|---|---|
| `lab.py` | the machines and `MACHINES`, the list `labfsm run` hosts |
| `lab_devices.py` | simulated instruments (`FakeInstrument` subclasses) and `open_instrument()` |
| `drive.py` | a script driving a measurement, locally or over NATS |
| `panels/overview.html` | the synoptic above, over `panels/setup.svg` |
| `panels/hv_row.html` | a reusable row for one HV channel (`<sm-include>`) |
| `panels/chiller.html` | a custom panel replacing the chiller's generated one |

## Run it

```console
$ labfsm run examples/lab/lab.py --ui            # http://localhost:8080
$ python examples/lab/drive.py                 # or drive it from a script
```

Across three processes (start `nats-server -js` first):

```console
$ labfsm run examples/lab/lab.py --bus nats://127.0.0.1:4222 -d PSU -d DAQ
$ labfsm run examples/lab/lab.py --bus nats://127.0.0.1:4222 -d TEMP
$ labfsm run examples/lab/lab.py --bus nats://127.0.0.1:4222 -d HV -d LAB --ui
$ python examples/lab/drive.py nats://127.0.0.1:4222
```

## The coordinator

```python
--8<-- "examples/lab/lab.py:measurement"
```

- `configure` drives the children (commands go down); every step checks the child's state
  first, so a restarted coordinator can configure again.
- `start` is guarded on the chiller being stable.
- `to_error` is one rule covering three faults (states come up): a PSU fault, a dead
  chiller, any tripped channel.

## An instrument with a panel layout

```python
--8<-- "examples/lab/lab.py:psu"
```

`trip` is a rule on the machine's own parameter. `Panel` arranges its generated page; the
`sim_load` setting, hidden there, lets tests and the UI provoke an over-current from any
process.

## Things to try

- In the UI, raise the PSU's `sim_load` to trip it: the measurement goes to `error`.
- Kill the `TEMP` process while configured: the chiller goes DEAD, the measurement to
  `error`; restart it and **Recover**.
- `labfsm take LAB::Measurement --as you`, then try to switch the PSU off `--as someone-else`.
- Exclude a channel (`labfsm exclude LAB::Measurement HV::ch02`), trip it with its `sim_leak`:
  the measurement no longer cares.
