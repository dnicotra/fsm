# Documentation

New here? Start with **[Getting started](getting-started.md)**: it builds a
keypad lock from nothing, tests it, runs it, and connects it to (simulated)
hardware.

## Guides

| | |
| --- | --- |
| [Getting started](getting-started.md) | build, test and run a machine, step by step |
| [Concepts](concepts.md) | machines, instances, configurations, events, effects, revisions |
| [Examples walkthrough](examples.md) | seven machines, six aimed at hardware, with diagrams and stories |
| [Effects and adapters](effects-and-adapters.md) | the outbox, delivery guarantees, writing adapters for hardware |
| [Testing](testing.md) | unit, integration and property tests; the linter and replay check |
| [Operations](operations.md) | deployment, security, metrics, tracing, logs, backups, upgrades, troubleshooting |

## Reference

| | |
| --- | --- |
| [Spec reference](spec-reference.md) | every YAML key, shorthand and validation rule |
| [Statechart semantics](statecharts.md) | exactly what happens when an event arrives, with engine traces |
| [Hooks](hooks.md) | guards, actions, effects, purity rules, patterns, migrations |
| [Runtime](runtime.md) | actors, mailboxes, timers, snapshots, failures and recovery, versions |
| [HTTP and WebSocket API](api.md) | every endpoint, with recorded requests and responses |
| [Configuration](configuration.md) | the config file, command line, stores, adapters, embedding |
| [Python API](python-api.md) | the public Python interface, package by package |

## Background

| | |
| --- | --- |
| [DESIGN.md](../DESIGN.md) | the architecture this server implements |
| [Design notes](design-notes.md) | decisions made while implementing it, and what is not done |
