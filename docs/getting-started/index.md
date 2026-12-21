# Getting started

This tutorial takes about an hour. Every step runs on a laptop: the instruments are
simulated, and you only need a NATS server for the third step.

1. **[Installation](installation.md)** — install labfsm and run the example lab.
2. **[Your first machine](first-machine.md)** — wrap one instrument: states, a reading, a
   setting, a rule. Run it, poke it from Python, from the command line and from the browser.
3. **[Machines working together](coordinating.md)** — a coordinator with children, a peer
   interlock, rules on other machines' states and parameters.
4. **[Going distributed](distributed.md)** — the same code over NATS in several processes;
   what happens when one of them dies.
5. **[Operating the lab](operating.md)** — the web UI, the command line, and sharing the lab
   with ownership.

After that, the [concepts](../concepts.md) page explains how it all works, the
[guides](../guides/index.md) go deeper into each topic, and the [examples](../examples/index.md)
are complete programs to copy from.

!!! tip "Already know python-statemachine?"

    Good: you know most of labfsm already. A `DistributedStateMachine` is a `StateMachine`
    with three additions — a **domain**, **parameters** and **relationships** — and one new
    method on transitions, **`.when()`**. Skim [Your first machine](first-machine.md), then
    jump to [Machines working together](coordinating.md).
