# DAQ integration

A separate data-acquisition process writes its data straight to disk; labfsm controls it
through a small control socket, follows its health, numbers the runs and records the
conditions in every file.
[`examples/daq/`](https://github.com/dnicotra/labfsm/tree/main/examples/daq)

**Shows:** a wrapper machine around an external control API, transitional states
(`configuring`, `stopping`) ended by rules on a polled status, one status call that feeds
four parameters ([`@reads`](../guides/parameters.md#reading-several-parameters-at-once)), a
rule that fails safe when that call fails (`unreliable()`),
[event arguments](../guides/arguments.md) (`send("start", run=..., conditions=...)`, and an
optional `comment` that the UI asks for), a run controller with two children.

```mermaid
flowchart LR
    RC["RUN::control"] -- "configure / start(run, conditions) / stop" --> D["DAQ::digitizer"]
    RC -- "switch_on" --> B["BIAS::supply"]
    D -- "JSON over TCP" --> S["daq_server.py<br/>(separate process, no labfsm)"]
    S == "events" ==> F[("run_000001.dat<br/>header + data")]
```

```mermaid
stateDiagram-v2
    direction LR
    state "DAQ::digitizer" as D {
        [*] --> idle
        idle --> configuring : configure
        configuring --> ready : configured (DAQ says READY)
        ready --> running : start
        running --> stopping : stop
        stopping --> ready : stopped (DAQ says READY)
        configuring --> error : failed (ERROR, or no answer)
        running --> error : failed
        stopping --> error : failed
        error --> idle : reset
    }
```

## Run it

The script starts the DAQ process itself:

```console
$ python examples/daq/daq_machine.py
configuring... DAQ is configuring
ready
run 1: 2400 events at 2000 Hz -> /tmp/tmpu3r21rn5/run_000001.dat
run 2: 2400 events at 2000 Hz -> /tmp/tmpu3r21rn5/run_000002.dat
header of run 1: {'bias_V': 80.0, 'bias_state': 'on', 'comment': '', 'taken': '2026-12-14 10:10:58'}
```

By hand, with the UI:

```console
$ python examples/daq/daq_server.py --port 7531 --out /tmp/runs &
$ labfsm run examples/daq/daq_machine.py --ui
```

## The wrapper

```python
--8<-- "examples/daq/daq_machine.py:digitizer"
```

## The run controller

```python
--8<-- "examples/daq/daq_machine.py:runcontrol"
```

## The DAQ process

It knows nothing about labfsm — in real life this is your vendor's software or your own
acquisition program.

??? example "examples/daq/daq_server.py"

    ```python
    --8<-- "examples/daq/daq_server.py"
    ```

The [Integrating a DAQ](../guides/daq.md) guide explains the design.
