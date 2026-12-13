# Deployment

## The bus

Use one [nats-server](https://docs.nats.io/running-a-nats-service/introduction) with
JetStream enabled (`nats-server -js`, or `jetstream {}` in its config). JetStream holds the
`smd_owners` key-value bucket used for ownership leases; everything else is core NATS.

## Splitting the tree

Any split of domains over processes works, and user code does not change. Typically one
process per instrument PC hosts the domains of the instruments plugged into it, and the
coordinators run wherever is convenient:

```console
pc-a$ statemachine-dist run lab.py -d PSU -d TEMP --bus nats://pc-a:4222 --ui
pc-b$ statemachine-dist run lab.py -d DAQ -d LAB  --bus nats://pc-a:4222 --ui
```

## deploy.yaml

```yaml
bus: nats://pc-a:4222
hb_interval: 1.0
domains:              # domain -> host name: `run` without --domain hosts the domains
  PSU: pc-a           # mapped to the machine it runs on
  TEMP: pc-a
  DAQ: pc-b
  LAB: pc-b
machines:             # constructor kwargs per instance, by full name
  PSU::PowerSupply:
    resource: TCPIP0::192.168.0.5::INSTR
  HV::ch07:           # a new instance: give its class
    class: HVChannel
    channel: 7
```

```console
$ statemachine-dist run lab.py --config deploy.yaml --ui
```

## What happens when things fail

| event | effect |
|---|---|
| a process crashes | its machines are `DEAD` everywhere after `3 × hb_interval`; rules such as `chiller.is_dead()` fire; its ownership leases (held by UIs/clients in it) expire |
| it restarts | machines start in their initial state; proxies see the new incarnation, resync from snapshots, rules re-evaluate |
| a network cut | the cut-off side sees the others `DEAD` and vice versa; on reconnection the runtime re-announces itself and everyone resynchronises |
| a driver call hangs | only that machine's worker thread is blocked; commands to it time out (`CommandTimeout`), everything else keeps running |
| a reader raises | the parameter's quality becomes `error`; rules depending on it see *unknown* |

Ownership leases assume the PCs' clocks agree to well under the lease TTL (10 s); use NTP.

## The UI

`--ui` serves the overview on all interfaces (`--ui-host`, `--ui-port`) and the local
expert view on `127.0.0.1` only. There is no authentication: put the overview behind your
lab network's access controls.
