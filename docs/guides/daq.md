# Integrating a DAQ

labfsm controls instruments and coordinates them. It does not move your data. The rule of
thumb:

> **Bulk data goes straight from the DAQ to disk (or its own stream). labfsm controls the DAQ
> and watches it, and carries only small values: state, run number, rates, file names.**

```mermaid
flowchart LR
    subgraph DAQPC ["DAQ PC"]
        DAQ["DAQ process<br/>(vendor software, your C++/Rust/Python)"]
        W["labfsm runtime<br/>DAQ::digitizer"]
        W -- "control API: configure / start / stop / status" --> DAQ
    end
    DAQ == "data" ==> FILES[("files, object store,<br/>your own stream")]
    W <-- "states, rate, file name" --> BUS(("labfsm bus"))
    RC["RUN::control"] <--> BUS
```

## Why not inside labfsm

labfsm is built for control-plane timescales — commands, state changes and polls between tens
of milliseconds and seconds — in Python, on an event loop, over a message bus. Acquisition
needs the opposite: predictable latency, no garbage-collector pauses, zero-copy buffers,
backpressure, and surviving a restart of the control system without losing data. Messages
are also limited to 1 MiB.

| what you need | where to do it |
|---|---|
| triggering, coincidences, timing (ns–µs) | hardware or firmware (FPGA, the digitizer itself) |
| kHz–MHz event rates, MB/s–GB/s | the vendor's DAQ software, a DAQ framework (MIDAS, EUDAQ...), or your own C++/Rust process |
| up to ~kHz, modest volumes | your own Python process: a reader thread, a ring buffer, a file writer |
| online monitoring | a separate consumer that samples the stream and publishes summaries |

Even a Python DAQ belongs in its **own process**, not in the labfsm runtime: its CPU-bound work
would compete with the event loop for Python's global interpreter lock.

## The wrapper machine

The DAQ process offers some control interface — a REST endpoint, a socket, a library call.
Wrap it in a thin machine, running on the DAQ PC, that:

- turns **commands** into calls (`configure`, `start`, `stop`);
- **polls the DAQ's status** and publishes health as parameters: state, rate, event count,
  buffer fill, current file. One status call usually returns them all, so one
  [`@reads`](parameters.md#reading-several-parameters-at-once) method reads them;
- models **slow operations as states**, ended by rules on the polled status.

From [`examples/daq/daq_machine.py`](../examples/daq.md):

```python
--8<-- "examples/daq/daq_machine.py:digitizer"
```

Notice that `on_configure` returns immediately; the machine sits in `configuring` until the
`configured` rule sees the DAQ report `READY`. Nothing waits on a 30-second command, and
the DAQ's own decisions (a run ending by itself, an error) show up the same way.

`read_status` reads four parameters with one call. They always belong together: once
`current_file` names the new run, `event_count` counts that run's events and not the previous
one's, for the machine's rules and for the run controller's.

## Run numbers and conditions

The run controller assigns the run number and takes a **snapshot of the slow-control
values**, and passes both down with `start`. The DAQ writes them into the data file's
header, so every file says under which conditions it was taken — no historian needed:

```python
--8<-- "examples/daq/daq_machine.py:runcontrol"
```

```console
$ python examples/daq/daq_machine.py
configuring... DAQ is configuring
ready
run 1: 2400 events at 2000 Hz -> /tmp/tmpu3r21rn5/run_000001.dat
run 2: 2400 events at 2000 Hz -> /tmp/tmpu3r21rn5/run_000002.dat
header of run 1: {'bias_V': 80.0, 'bias_state': 'on', 'taken': '2026-12-14 10:10:58'}
```

For a continuous record of slow control alongside the data, add the
[InfluxDB exporter](exporters.md) and keep the PCs' clocks synchronised (NTP, or PTP for
tight alignment).

## Failure behaviour

- The DAQ process owns its run: if labfsm's process dies or loses the network, acquisition
  carries on (or stops safely by its own rules). When labfsm comes back, the wrapper polls the
  status and is in sync again.
- If the DAQ itself disappears, the wrapper's `read_status` raises: all four parameters get
  quality `error` and keep their last values, `daq_state.unreliable()` becomes true, and the
  `failed` rule moves the machine to `error` — which the run controller's `daq_lost` rule
  sees.
- If the wrapper's process dies, the run controller sees `DEAD` and reacts the same way.

## Summaries, not samples

To make data quality visible in rules, trends and the UI, publish a few numbers computed by
the DAQ or by an online-monitoring process — a mean amplitude, a count of noisy channels —
possibly as a small machine of their own (`DQM::monitor`). Never the samples themselves.
