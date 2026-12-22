# Command line

```console
$ labfsm --help
$ labfsm --version
labfsm 1.0.0
```

`labfsm run` hosts machines; every other command is a **client** of a running system.

All client commands find the bus in `--bus` or the `LABFSM_BUS` environment variable (default
`nats://127.0.0.1:4222`): they need a NATS server, and if none answers at that address
within 5 seconds they exit with status **1** and `error: cannot reach the NATS server at
URL` (`labfsm run`, instead, waits for its server). Commands that act on machines (`send`,
`abort`, `set`, `take`, `release`, `exclude`, `include`, `manual`) act as `--as USER` or
`LABFSM_USER` (default `user@hostname`), and obey [ownership](../guides/ownership.md) like
any other client. An operation the machine refuses exits with status **1** and prints the
reason (`TransitionNotAllowed`, `NotOwner`, `ArgumentRejected`, `SettingRejected`,
`MachineDead`, `CommandTimeout`...); a usage error exits with status **2**.

| command | does |
|---|---|
| [`run`](#labfsm-run) | host the machines of a file |
| [`tree`](#labfsm-tree), [`get`](#labfsm-get), [`watch`](#labfsm-watch) | look at the machines |
| [`send`](#labfsm-send), [`abort`](#labfsm-abort), [`set`](#labfsm-set) | command them |
| [`take`, `release`](#labfsm-take-labfsm-release), [`exclude`, `include`](#labfsm-exclude-labfsm-include), [`manual`](#labfsm-manual) | share and partition the tree |
| [`diagram`](#labfsm-diagram) | draw them |

## `labfsm run`

Host the machines of a file.

```console
$ labfsm run FILE [--domain D]... [--bus URL] [--ui] [--config deploy.yaml] [options]
```

| option | default | |
|---|---|---|
| `FILE` | | Python file defining the machines: its `MACHINES` list, or else every `DistributedStateMachine` subclass with a `domain` defined in it |
| `--domain`, `-d` | all | host only this domain (repeatable); one with no machine in FILE is a usage error |
| `--bus` | `memory://` | `nats://host:port`; without it everything runs in this process; env `LABFSM_BUS` |
| `--config` | | a [deploy.yaml](configuration.md#deployyaml) |
| `--hb-interval` | `1.0` | heartbeat period in seconds (a machine is DEAD after 3 missed) |
| `--ui` | off | serve the web UI |
| `--ui-port` | `8080` | overview port |
| `--ui-host` | `0.0.0.0` | overview bind address |
| `--ui-read-only` | off | the overview shows everything but refuses commands, setting writes and ownership changes (the local view is unaffected) |
| `--ui-origin` | | extra origin allowed to use the overview, e.g. a reverse proxy's `https://lab.example.org` (repeatable); pages from any other site are refused |
| `--local-port` | ui-port + 1 | local expert view port (always on 127.0.0.1) |
| `--panels` | `panels/` next to FILE, if it exists | directory of HTML panels |
| `--prometheus` | | serve Prometheus metrics on this port |
| `--log-level` | `INFO` | `DEBUG`, `INFO`, `WARNING`... |
| `--debug` | off | debug logs and a loop-lag watchdog (warns above 100 ms) |

The process runs until **Ctrl+C** or `SIGTERM`. Then it stops gracefully: running
commands are interrupted and each machine's `fsm_shutdown()` hook is called (up to 10 s in
all) before the process exits.

## `labfsm tree`

The live tree: every machine announced on the bus, with its children indented.

```console
$ labfsm tree [--json] [--wait 1.5]
LAB::Measurement  ready  owner=alice
├─ PSU::PowerSupply  on  owner=alice
├─ TEMP::Chiller  stable  owner=alice
├─ DAQ::Digitizer  idle  owner=alice
├─ HV::ch00  on  MANUAL
└─ HV::ch01  on  (excluded)
```

`--wait` is how long to listen for heartbeats before printing: a machine whose domain has
not sent a heartbeat by then is left out. `--json` prints
`{name: {state, owner, manual, excluded, children}}`.

## `labfsm get`

```console
$ labfsm get PSU::PowerSupply
PSU::PowerSupply  on
  events: switch_off
  automatic: trip
  voltage = 12 V
  current = 1.2 A
  v_set = 12 V
  sim_load = 10 Ω
$ labfsm get PSU::PowerSupply.current
1.2 A
$ labfsm get PSU::PowerSupply.current --json
{"value": 1.2, "quality": "ok"}
$ labfsm get PSU::PowerSupply --json
{"state": "on", "owner": null, "allowed_events": ["switch_off", "trip"], "event_args": {}, "params": {"voltage": {"value": 12.0, "quality": "ok"}, ...}}
```

`events` are the events allowed in the current state that you can send; `automatic` the
allowed ones that a rule fires (`--json` lists both in `allowed_events`). An event that takes
[arguments](../guides/arguments.md) is listed with them, `start(run: int, comment: str = '')`
(`--json` describes those of every event in `event_args`). A value whose quality is not `ok` is followed by `[error]`, `[inactive]` or `[stale]`. Large lists are
abbreviated (`<list 1000x1000>`). Events marked `.interrupts()` are listed as
`ramp_down (interrupts)`.

## `labfsm send`

```console
$ labfsm send MACHINE EVENT [KEY=VALUE]... [--timeout 5] [--as USER]
$ labfsm send LAB::Measurement configure
ready
$ labfsm send DAQ::digitizer start run=42 'conditions={"bias_V": 80}'
running
```

Prints the machine's new state. Values are parsed as JSON when possible (`42`, `1.5`,
`true`, `null`, `{...}`), otherwise taken as text; an argument that the event declares as `str`
is always taken as text (`comment=42`). Missing, unknown and invalid arguments are refused with
`ArgumentRejected`. See [Event arguments](../guides/arguments.md).

## `labfsm abort`

```console
$ labfsm abort MACHINE [--timeout 5] [--as USER]
$ labfsm abort HV::ch00
HV::ch00: interrupted
ramping
```

Interrupts the command the machine is running and drops the commands waiting behind it
(their senders get `CommandInterrupted`); the machine stays in its current state. Prints
`nothing to interrupt` when no command was running. Rule-fired transitions, setting writes
and control actions are never interrupted. See
[Long commands and interruption](../guides/commands.md#abort).

## `labfsm set`

```console
$ labfsm set MACHINE.PARAM VALUE [--timeout 5] [--as USER]
$ labfsm set PSU::PowerSupply.v_set 12
12.0
```

Prints the value the machine accepted (converted to the parameter's type). `VALUE` is
parsed like `send`'s arguments.

## `labfsm watch`

```console
$ labfsm watch [PATTERN] [--count N] [--duration S] [--wait 1.5]
$ labfsm watch 'HV::*'
10:17:48 HV::ch02 tripped (on -> trip) by rule
10:17:48 HV::ch02.imon = 20.5
```

Streams transitions (with the event and who sent it) and parameter changes of the machines
whose names match the glob `PATTERN` (default `*`), until Ctrl+C, `--count` lines or
`--duration` seconds. Machines are matched among those announced within `--wait`
seconds of starting.

## `labfsm take`, `labfsm release`

```console
$ labfsm take LAB::Measurement --as alice [--ttl 600] [--force]
LAB::Measurement owned by alice for 600 s
$ labfsm release LAB::Measurement --as alice [--force]
LAB::Measurement released
```

A lease from `take` is **not renewed**: it lasts `--ttl` seconds unless released. `--force`
takes (or releases) a machine somebody else owns; it is logged. See
[Ownership](../guides/ownership.md).

## `labfsm exclude`, `labfsm include`

```console
$ labfsm exclude PARENT CHILD [--as USER]
$ labfsm exclude LAB::Measurement HV::ch01 --as alice
HV::ch01 excluded from LAB::Measurement
$ labfsm include LAB::Measurement HV::ch01 --as alice
HV::ch01 included in LAB::Measurement
```

An excluded child is ignored by its parent's rules and aggregates, gets no commands from
it and leaves its ownership tree. Excluding needs the right to command the parent: if
somebody owns it, only they can. See
[Ownership and partitioning](../guides/ownership.md#excluding-a-child).

## `labfsm manual`

```console
$ labfsm manual MACHINE [on|off] [--as USER]
$ labfsm manual HV::ch00 on --as alice
HV::ch00 manual mode on
$ labfsm manual HV::ch00 off --as alice
HV::ch00 manual mode off
```

A machine in manual mode ignores its parent's commands but keeps publishing its state.
`on` is the default. Like `exclude`, it obeys ownership. See
[Manual mode](../guides/ownership.md#manual-mode).

## `labfsm diagram`

```console
$ labfsm diagram FILE                     # Markdown with Mermaid diagrams on stdout
$ labfsm diagram FILE -o lab.md
$ labfsm diagram FILE -o lab.svg          # lab.svg (the tree) + lab.<Class>.svg per class
$ labfsm diagram FILE -o lab.dot          # Graphviz sources (needs the [diagrams] extra)
wrote lab.dot, lab.Measurement.dot, lab.PowerSupply.dot, ...
```

Per-machine diagrams come from python-statemachine; SVG uses Graphviz when it is installed
and a built-in renderer otherwise. The tree diagram shows domains, children (solid) and
peers (dashed).
