# Quickstart

## Install

Python 3.11 or later. From a clone of the repository:

```console
$ python -m venv .venv && . .venv/bin/activate
$ pip install -e ".[nats,ui]"
```

Extras: `nats` (the NATS transport), `ui` (the web UI), `visa` (PyVISA and pyserial for
real instruments), `diagrams` (Graphviz output via pydot), `all`.

## Run the example lab in one process

```console
$ statemachine-dist run examples/lab/lab.py --ui
```

Open <http://localhost:8080/>. The lab has a power supply, a chiller, a digitizer, four HV
channels and a `Measurement` coordinator, all simulated. Press **Configure**: the
coordinator commands its children; when the chiller reports *stable*, **Start** becomes
possible. Raise the PSU's load (`sim_load` in its panel, e.g. to 5 Ω) and watch the PSU
trip on over-current and the coordinator go to *error* through its `.when()` rule.

The local expert view, <http://127.0.0.1:8081/local>, is only served on the loopback
interface: driver errors, poll timings, logs, and expert actions.

## From Python

```console
$ python examples/lab/drive.py
configure -> ready
chiller stable at 15.27 °C
start -> running
...
```

## Across processes

Install [nats-server](https://github.com/nats-io/nats-server/releases) and start it with
JetStream (needed for ownership leases):

```console
$ nats-server -js
```

Then run each group of domains in its own process (or on its own PC — use the server's
address instead of 127.0.0.1):

```console
$ statemachine-dist run examples/lab/lab.py --bus nats://127.0.0.1:4222 -d PSU -d DAQ
$ statemachine-dist run examples/lab/lab.py --bus nats://127.0.0.1:4222 -d TEMP
$ statemachine-dist run examples/lab/lab.py --bus nats://127.0.0.1:4222 -d HV -d LAB --ui
```

Operate it:

```console
$ export SMD_BUS=nats://127.0.0.1:4222
$ statemachine-dist tree
$ statemachine-dist send LAB::Measurement configure
$ statemachine-dist get TEMP::Chiller.temp
$ python examples/lab/drive.py nats://127.0.0.1:4222
```

Stop the `TEMP` process: within three heartbeats every proxy shows the chiller as `DEAD`
and the coordinator's rule (`chiller.is_dead()`) fires. Start it again and everything
resynchronises from snapshots.
