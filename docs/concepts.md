# Concepts

This page explains the moving parts and how they fit together. The guides go into each one
in depth.

## The big picture

Physically, machines run in processes on different PCs, all connected to one bus:

```mermaid
flowchart LR
    subgraph PCA ["PC A: labfsm run lab.py -d PSU -d TEMP"]
        PSU["PSU::PowerSupply"]
        CH["TEMP::Chiller"]
    end
    subgraph PCB ["PC B: labfsm run lab.py -d LAB -d DAQ --ui"]
        M["LAB::Measurement"]
        DAQ["DAQ::Digitizer"]
        UI(["web UI"])
    end
    NATS(("NATS bus"))
    PCA <--> NATS
    PCB <--> NATS
    CLI(["labfsm CLI, scripts"]) <--> NATS
```

Logically, they form a tree, wherever each one runs — commands go down, states come up:

```mermaid
flowchart TB
    M["LAB::Measurement"] -- commands --> PSU["PSU::PowerSupply"] & CH["TEMP::Chiller"] & DAQ["DAQ::Digitizer"]
    DAQ -. "peer (read-only)" .-> CH
```

- A **machine** is a `DistributedStateMachine`: a python-statemachine class that also has a
  domain, parameters and relationships.
- A **runtime** (`labfsm run`, or `Tree.local` in a script) hosts the machines of one or more
  **domains**. It polls their parameters, serves the commands sent to them, evaluates their
  rules, and publishes their state.
- Runtimes talk over a **bus**: NATS between processes, or an in-memory bus inside one
  process. Your code never sees the bus.
- **Clients** — the CLI, the web UI, a script using `Tree.connect` — see every machine on
  the bus through **handles**.

## Names and domains

Every machine has a full name `DOMAIN::name`:

```python
class PowerSupply(DistributedStateMachine, domain="PSU"):           # PSU::PowerSupply
class Gauge(DistributedStateMachine, domain="VAC", name="gauge"):     # VAC::gauge
instance(Channel, name="ch03", number=3)                              # HV::ch03
```

The **domain** is the unit of deployment: `labfsm run lab.py --domain PSU` hosts every machine
of domain `PSU` found in `lab.py`. Put machines that must run on the same PC (because they
share an instrument bus, say) in the same domain. Each domain sends its own heartbeat.

## What a hosted machine gets

```mermaid
flowchart LR
    cmds(["commands, setting writes"]) --> Q["scheduler"] --> W["machine logic<br/>(event loop)"]
    W --> T["worker thread<br/>(your blocking calls)"]
    P["readers<br/>read_x(), @reads<br/>every N s"] --> T
    W --> O["outbox"] --> pub(["state and parameter<br/>publications"])
    rel(["changes of related machines"]) --> R["rule evaluation"] --> Q
```

- **One action at a time.** Commands are processed in arrival order, one at a time, and
  never overlap with rule firings. While a command's callbacks run, the machine keeps
  publishing its state and evaluating its rules: a rule that becomes enabled, an event
  marked `.interrupts()` (like `stop`) or an `abort` interrupts the command
  ([Long commands and interruption](guides/commands.md)).
- **One worker thread per machine.** Plain (non-`async`) callbacks, readers and
  `write_x()` run there, so a driver that blocks for a second holds up only its own machine.
  Calls to one instrument never run concurrently, which is what most drivers expect.
- **An ordered outbox.** State and parameter updates are published in order, each with a
  sequence number. The values of one [`@reads`](guides/parameters.md#reading-several-parameters-at-once)
  call are applied together by every machine that receives them.

## Relationships and proxies

On an instance, relationship attributes are **proxies** that always hold the latest known
state of the other machine:

```python
self.psu.state                       # "on", or "DEAD", or "UNKNOWN"
self.psu.is_("on", "ramping")        # True / False
self.psu.params.current.value        # 1.2
await self.psu.send("switch_off")    # returns the new state, or raises
await self.chans.send("switch_on")   # all children at once
```

`Child` and `Children` can be commanded; `Peer` is read-only. See
[Machines working together](getting-started/coordinating.md).

## Rules

`.when(predicate)` makes a transition fire by itself whenever the predicate holds while the
machine is in one of the transition's source states. Predicates are built from
relationships and parameters (`psu.is_("fault")`, `current.above(2.0)`,
`chans.count("tripped") >= 3`), combine with `| & ~`, and also work as `cond=` guards.

Rules use **three-valued logic**: information that is stale (a machine `UNKNOWN`, a
parameter whose reader is failing) is *unknown*, and a rule fires only on a definite *true*.
See [Rules and interlocks](guides/rules.md).

## Parameters

`Monitored` values are polled from `read_x()`, or several at once from a method decorated
with `@reads`; `Setting` values are validated, then written with `write_x(value)`. Both carry a unit, a quality (`ok`, `error`, `inactive`, `stale`) and a
timestamp, and are published when they change. See [Parameters](guides/parameters.md).

## Liveness: DEAD and UNKNOWN

```mermaid
stateDiagram-v2
    direction LR
    UNKNOWN --> alive : snapshot received
    alive --> UNKNOWN : new incarnation, sequence gap, reconnection
    alive --> DEAD : 3 heartbeats missed / no responders
    DEAD --> UNKNOWN : heartbeat again
    UNKNOWN --> DEAD : snapshot failed
    state "state name (alive)" as alive
```

Each proxy decides this on its own:

- **DEAD**: no heartbeat from the machine's domain for 3 heartbeat intervals, or a command
  found nobody listening. Its parameters become `stale`; `is_dead()` is true.
- **UNKNOWN**: before trusting the published updates — at start-up, after a reconnection,
  after a missed update, when the machine's process restarted — the proxy asks for a
  snapshot. Until it arrives (usually milliseconds), the state is `UNKNOWN`.

A slow command is **not** a dead machine: it raises `CommandTimeout`, nothing more (the
command runs on; `abort` stops it).

## Ownership

A user *takes* a machine; ownership flows down `Child` links; commands from anyone else are
refused with `NotOwner`; leases expire if their holder crashes. A parent can **exclude** a
child, and a machine can be put in **manual** mode. See
[Ownership and partitioning](guides/ownership.md).

## What labfsm deliberately does not do

- **Free-standing datapoints.** Every value belongs to a machine; ask "would this make
  sense without a state machine?" — if yes, it does not belong in labfsm.
- **History.** Trends in the UI live in the browser; for long-term storage, export to
  [InfluxDB or Prometheus](guides/exporters.md).
- **Alarms, authentication, high-rate data.** Use the tools made for them; for data, see
  [Integrating a DAQ](guides/daq.md).
