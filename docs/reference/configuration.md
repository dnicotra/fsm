# Configuration

## Machine files

`labfsm run FILE` imports `FILE` (its directory is put on `sys.path`, so it can import its
neighbours) and hosts:

- the `MACHINES` list if the file defines one — classes and `instance(...)` specs:

    ```python
    MACHINES = [Measurement, PowerSupply, *[instance(HVChannel, name=f"ch{i:02d}", channel=i)
                                            for i in range(16)]]
    ```

- otherwise, every `DistributedStateMachine` subclass with a `domain` defined in the file,
  once each.

`--domain` (or the `domains` section of `deploy.yaml`) keeps a subset.

## deploy.yaml

```yaml
bus: nats://pc-c:4222          # used when --bus is not given
hb_interval: 1.0               # used when --hb-interval is not given

domains:                       # domain -> host name
  PSU: pc-a
  LAB: pc-c

machines:                      # per machine instance, by full name
  PSU::PowerSupply:
    resource: TCPIP0::192.168.0.5::INSTR      # constructor keyword arguments
  HV::ch07:
    class: HVChannel                          # a new instance of a class of FILE
    channel: 7
```

| key | meaning |
|---|---|
| `bus` | bus URL, if `--bus` is not given |
| `hb_interval` | heartbeat period, if `--hb-interval` is not given |
| `domains` | `domain: hostname`. Without `--domain`, `labfsm run` hosts the domains mapped to the PC it runs on (matched against the host name, the fully qualified name, and `localhost`). |
| `machines` | keyword arguments for the constructors, by full machine name. They are merged into those of `MACHINES`. With a `class` key, a new instance of that class (from `FILE`) is created. |

Pass it with `labfsm run FILE --config deploy.yaml`. Command-line options win over the file.

## Environment variables

| variable | used by | |
|---|---|---|
| `LABFSM_BUS` | `labfsm run`, client commands | bus URL |
| `LABFSM_USER` | client commands | the user to act as |
| `NATS_SERVER_BIN` | the test suite | path of a `nats-server` binary |
| `FSM_CHAOS_SECONDS`, `FSM_CHAOS_SEED` | the chaos test | duration and random seed |

## Defaults worth knowing

| setting | default | where to change it |
|---|---|---|
| heartbeat period | 1 s (DEAD after 3 s) | `--hb-interval`, `Tree.local(hb_interval=)`, `DomainRuntime(hb_interval=)` |
| command timeout | 5 s | `send(..., timeout=)`, `labfsm send --timeout` |
| ownership lease | 10 s, renewed every ~3 s | `Tree(lease_ttl=)`; `labfsm take --ttl` (600 s, not renewed) |
| maximum message size | 1 MiB (NATS default) | the NATS server's `max_payload`; `Tree.local(max_payload=)` |
| rule loop guard | 32 automatic transitions per trigger | — |
| large-value threshold | 64 KB | — |
| UI ports | 8080 (overview), 8081 (local) | `--ui-port`, `--local-port` |
