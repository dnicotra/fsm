# Command line

Every client command takes `--bus URL` (or the `SMD_BUS` environment variable; default
`nats://127.0.0.1:4222`). Commands that act on machines take `--as USER` (or `SMD_USER`;
default `user@host`). Refused operations exit with status 1 and print the reason
(`TransitionNotAllowed`, `NotOwner`, `SettingRejected`, `MachineDead`...).

| command | |
|---|---|
| `run FILE [-d DOMAIN]... [--bus URL] [--ui] [--ui-port 8080] [--local-port] [--panels DIR] [--config deploy.yaml] [--hb-interval] [--prometheus PORT] [--debug]` | host machines (all, or some domains); without `--bus`, everything runs in-process |
| `tree [--json]` | live tree: state, owner, `DEAD`, `(excluded)`, `MANUAL` |
| `send MACHINE EVENT [k=v ...]` | send an event (values parsed as JSON when possible); prints the new state |
| `get MACHINE[.param] [--json]` | state, allowed events and parameters, or one value |
| `set MACHINE.param VALUE` | write a Setting; prints the accepted value |
| `watch [PATTERN] [--count N] [--duration S]` | stream transitions and parameter changes (glob on names) |
| `take MACHINE [--ttl 600] [--force]` / `release MACHINE [--force]` | ownership (CLI leases are not renewed; they last `--ttl`) |
| `exclude PARENT CHILD` / `include PARENT CHILD` | partition the tree |
| `manual MACHINE on/off` | the machine ignores its parent's commands |
| `diagram FILE [-o out.svg|out.dot|out.md]` | per-machine diagrams (python-statemachine) and the domain tree |

```console
$ statemachine-dist tree
LAB::Measurement  ready  owner=alice
├─ PSU::PowerSupply  on  owner=alice
├─ TEMP::Chiller  stable  owner=alice
├─ DAQ::Digitizer  idle  owner=alice
├─ HV::ch00  on  owner=alice
└─ HV::ch01  on  (excluded)
$ statemachine-dist send LAB::Measurement start --as bob
error: NotOwner: LAB::Measurement is owned by alice; bob may not send 'start'
```

`--debug` on `run` enables debug logs and a loop-lag watchdog that warns whenever the event
loop is blocked for more than 100 ms.
