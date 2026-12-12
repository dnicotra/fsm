# fsm-server

A server that hosts many finite-state machines. You describe each machine as a
YAML statechart plus a few small Python functions; the server keeps thousands
of instances of it, processes their events one at a time, fires their timers,
remembers everything in an append-only log, and carries out their side effects
(calling hardware, sending notifications, messaging other instances) after
every change is safely stored.

```yaml
# machines/smart_lock/smart_lock.yaml
machine: smart_lock
version: 1
initial: locked
hooks: hooks

states:
  locked:
    entry: [bolt_out]
    on:
      code_entered: { to: unlocked, guard: code_matches }
  unlocked:
    entry: [bolt_in]
    after: { 30s: auto_lock }        # a durable timer
    on:
      auto_lock: locked
      lock: locked
```

```python
# machines/smart_lock/hooks.py
from fsm import Effect, action, guard

@guard
def code_matches(ctx, event):
    return event.payload.get("code") == ctx["code"]

@action
def bolt_out(ctx, event):
    return ctx, [Effect.call("lock", {"bolt": "out"})]   # runs after the commit

@action
def bolt_in(ctx, event):
    return ctx, [Effect.call("lock", {"bolt": "in"})]
```

```console
$ fsm-server --machines machines
$ curl -X POST localhost:8000/machines/smart_lock/instances -d '{"id": "front-door", "context": {"code": "1234"}}'
$ curl -X POST 'localhost:8000/instances/front-door/events?wait=true' -d '{"name": "code_entered", "payload": {"code": "1234"}}'
{"event_id": "…", "status": "committed", "revision": 2, "instance": {"configuration": ["unlocked"], …}}
```

## What you get

- **Statecharts**: nested states, parallel regions, final states and
  `done.state.*` events, guards, entry, exit and transition actions, with
  SCXML semantics. [Statechart semantics](docs/statecharts.md)
- **Durable timers**: `after: { 48h: expire }` survives restarts, and a timer
  that fires late, or twice, does no harm.
- **Event sourcing**: every instance is an append-only log, replayable to any
  revision. Snapshots are only a cache.
- **Side effects after commit, at least once**: effects go through a
  transactional outbox with retries and idempotency keys.
- **Pure, testable logic**: the engine is one pure function, so a machine can be
  unit-tested without a server. [Testing](docs/testing.md)
- **Hardware-friendly adapters**: effect adapters drive relays, motors and
  radios, and turn sensor input back into events. [Effects and adapters](docs/effects-and-adapters.md)
- **HTTP and WebSocket API**, versioned machines with live migration, SQLite or
  in-memory storage, Prometheus metrics, OpenTelemetry traces and JSON logs.

## Quick start

```console
$ python -m venv .venv && . .venv/bin/activate
$ pip install -e ".[test]"
$ python -m examples.demo smart_lock          # run an example story on a fake clock
$ fsm-server --config examples/fsm.toml       # all examples, against simulated hardware
```

Then follow [Getting started](docs/getting-started.md), which builds the smart
lock from nothing, tests it, and drives it over HTTP.

## Examples

All in [`examples/`](examples/README.md), each with simulated hardware, a
scripted story and tests:

| Example | Shows |
| --- | --- |
| [smart_lock](examples/machines/smart_lock/smart_lock.yaml) | guards tried in order, auto-lock timer, lockout |
| [traffic_light](examples/machines/traffic_light/traffic_light.yaml) | GPIO lamps, a push button, several timers in one state, fault mode |
| [thermostat](examples/machines/thermostat/thermostat.yaml) | sensor readings, hysteresis, a parallel watchdog region |
| [garage_door](examples/machines/garage_door/garage_door.yaml) | motor and limit switches, safety reversal, travel timeouts |
| [vending_machine](examples/machines/vending_machine/vending_machine.yaml) | money in the context, hardware acknowledgements, refunds |
| [ota_device](examples/machines/ota_device/ota_device.yaml) + [ota_campaign](examples/machines/ota_campaign/ota_campaign.yaml) | retries with backoff, rollback, instances messaging each other |
| [order](machines/order/order.yaml) | the business-process example from the design |

## Documentation

| | |
| --- | --- |
| [Getting started](docs/getting-started.md) | build, test and run a machine, step by step |
| [Concepts](docs/concepts.md) | machines, instances, configurations, events, effects, revisions |
| [Spec reference](docs/spec-reference.md) | every YAML key, shorthand and validation rule |
| [Statechart semantics](docs/statecharts.md) | exactly what happens when an event arrives, with traces |
| [Hooks](docs/hooks.md) | guards, actions, effects, purity, migrations |
| [Effects and adapters](docs/effects-and-adapters.md) | the outbox, delivery guarantees, writing adapters for hardware |
| [Runtime](docs/runtime.md) | actors, mailboxes, timers, snapshots, failures and recovery |
| [HTTP and WebSocket API](docs/api.md) | every endpoint with requests and responses |
| [Configuration](docs/configuration.md) | the config file, command line, stores and adapters |
| [Python API](docs/python-api.md) | embedding the runtime and the engine in your own code |
| [Testing](docs/testing.md) | unit, integration and property tests; the linter and replay check |
| [Operations](docs/operations.md) | metrics, tracing, logs, deployment, upgrades, troubleshooting |
| [Examples walkthrough](docs/examples.md) | every example with its diagram and story |
| [Design notes](docs/design-notes.md) | decisions made while implementing [DESIGN.md](DESIGN.md) |

## Development

```console
$ pytest                                   # unit, integration, API and property tests
$ fsm-lint machines examples/machines      # validate every machine module
$ python -m examples.demo                  # run every example story
```

Layout:

```text
fsm/
  core/          definition, pure step engine, effects, Mermaid diagrams
  modules/       YAML spec models, loader, validation, registry, fsm-lint
  runtime/       actors, router, timers, dispatcher, migrations, replay check
  ports/         the interfaces: store, bus, timers, placement, clock, adapters
  adapters/      SQLite and in-memory stores, in-process bus, clocks
  api/           HTTP and WebSocket API (Starlette)
  observability/ Prometheus metrics, OpenTelemetry tracing, JSON logs
  config.py      main.py
machines/        the order machine from the design
examples/        hardware examples: machines, simulated devices, stories
docs/            the documentation
tests/           core, modules, adapters, runtime, api, property, examples
```

Python 3.12 or later.
