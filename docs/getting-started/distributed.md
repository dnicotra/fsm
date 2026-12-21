# 3. Going distributed

So far everything ran in one process. Now we put the vacuum gauge and the high voltage in
**separate processes**, as if they were on two PCs — without changing a line of their code.

You need a [NATS server](installation.md#for-the-distributed-part-a-nats-server):

```console
$ nats-server -js
```

## Two processes, two domains

`labfsm run FILE --domain D` hosts only the machines of domain `D`:

```console
$ labfsm run examples/interlock/vacuum_hv.py --bus nats://127.0.0.1:4222 --domain VAC
labfsm: hosting VAC::gauge on nats://127.0.0.1:4222
```

```console
$ labfsm run examples/interlock/vacuum_hv.py --bus nats://127.0.0.1:4222 --domain HV --ui
labfsm: UI on http://0.0.0.0:8080/ (local view: http://127.0.0.1:8081/local)
labfsm: hosting HV::supply on nats://127.0.0.1:4222
```

Set the bus once for the client commands, and look at the tree:

```console
$ export LABFSM_BUS=nats://127.0.0.1:4222
$ labfsm tree
HV::supply  off
VAC::gauge  vented
$ labfsm send HV::supply ramp_up
error: TransitionNotAllowed: Can't Ramp up when in Off.
$ labfsm send VAC::gauge pump
pumping
```

Pumping down takes a few seconds in this simulation. Then:

```console
$ labfsm get VAC::gauge
VAC::gauge  good
  events: vent
  automatic: lost
  pressure = 1.04563e-06 mbar
$ labfsm send HV::supply ramp_up
ramping
$ labfsm tree
HV::supply  on
VAC::gauge  good
```

The HV supply evaluated `vacuum.is_("good")` against a gauge in another process. The UI on
port 8080 shows both machines, although its process hosts only one of them.

```mermaid
flowchart LR
    subgraph P1 ["process 1 (--domain VAC)"]
        G["VAC::gauge"]
    end
    subgraph P2 ["process 2 (--domain HV --ui)"]
        H["HV::supply"]
        UI(["web UI"])
    end
    CLI(["labfsm send / tree / watch"])
    N(("NATS"))
    G <--> N
    H <--> N
    UI --- H
    CLI <--> N
```

## What happens when a process dies

Leave `labfsm watch` running in a terminal, and press **Ctrl+C** in the gauge's terminal while
the HV is on:

```console
$ labfsm watch
10:17:48 HV::supply tripped (on -> trip) by rule
10:17:48 VAC::gauge DEAD
10:17:48 HV::supply.voltage = 0.0
```

Every runtime publishes a **heartbeat** per domain (every second by default). After three
missed heartbeats, everybody — the HV supply, the UI, `labfsm watch` — shows the gauge as
`DEAD`, and its parameters as `stale`. Each process decides this on its own: the HV supply
noticed first and tripped (a dead gauge is definitely not *good*), a moment before
`labfsm watch` printed the gauge as DEAD.

Start the gauge again: it comes back in its initial state (`vented`), the others notice its
new heartbeat, fetch a fresh snapshot of its state and carry on. The same happens after a
network cut: the cut-off side sees the others as DEAD, and on reconnection everybody
resynchronises.

| you see | it means |
|---|---|
| a state name | the machine is alive and this is its current state |
| `UNKNOWN` | alive (or just back), but its state has not been fetched yet — usually for a few milliseconds |
| `DEAD` | its process stopped sending heartbeats, or nobody answers its commands |

!!! tip "Write coordinators to survive restarts"

    Any process can restart at any time. A coordinator that comes back may find its
    children already on, so make its callbacks idempotent: check the child's state before
    commanding it (`if self.psu.is_("off"): await self.psu.send("switch_on")`).

## The same code, three ways

Nothing in the machines says where they run. The same `examples/interlock/vacuum_hv.py`
works:

=== "In one process"

    ```python
    async with Tree.local(VacuumGauge, HighVoltage) as tree:
        hv = await tree.get("HV::supply")
        await hv.send("ramp_up")
    ```

=== "As a client of a running system"

    ```python
    async with Tree.connect("nats://127.0.0.1:4222") as tree:
        hv = await tree.get("HV::supply")
        await hv.send("ramp_up")
    ```

=== "Hosted by labfsm run"

    ```console
    $ labfsm run vacuum_hv.py --bus nats://pc-a:4222 --domain VAC     # on pc-a
    $ labfsm run vacuum_hv.py --bus nats://pc-a:4222 --domain HV      # on pc-b
    ```

For real deployments — which PC hosts which domain, constructor arguments per machine,
running as a service — see the [deployment guide](../guides/deployment.md).

**Next:** [operating the lab →](operating.md)
