# statemachine-dist

**A lightweight, pure-Python way to run hierarchical, distributed state machines with
their key parameters — for when Tango Controls or EPICS is too much.**

statemachine-dist extends [python-statemachine](https://github.com/fgmacedo/python-statemachine):
a `DistributedStateMachine` *is* a `StateMachine`. Give it a domain, relationships
(`Child`, `Children`, `Peer`), parameters (`Monitored`, `Setting`) and `.when()` rules, and
it can run in its own process on the PC its instrument is attached to, coordinated by
higher-level machines, in the style of CERN's SMI++: **commands go down, states go up**.

- [Quickstart](quickstart.md): run the simulated example lab, in one process and across
  processes.
- [Concepts](concepts.md): domains, children and peers, `.when()` rules, parameters,
  liveness, ownership.
- [Lab tutorial](lab-tutorial.md): build the example lab step by step.
- [Web UI](ui.md): generated panels, `Panel` layouts, HTML synoptics.
- [CLI](cli.md) · [Deployment](deployment.md) · [Testing](testing.md) ·
  [Exporters](exporters.md)
- [Why not Tango or EPICS?](why-not-tango-epics.md)
- Design notes: [python-statemachine API](notes/statemachine-api.md),
  [decisions](notes/decisions.md).

## Design principles

1. **It is python-statemachine.** States, transitions, guards, callbacks,
   `TransitionNotAllowed` and diagrams all keep working.
2. **Write locally, deploy distributed.** The same code runs in one process (in-memory
   bus) and across machines (NATS).
3. **The transport never leaks.** No subjects, heartbeats or sequence numbers in your code.
4. **Parameters belong to machines.** No free-standing datapoints, historian or alarm
   system.
5. **Blocking drivers are normal.** PyVISA and pyserial calls run in a worker thread per
   machine, never on the event loop.
