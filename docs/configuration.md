# Configuration

The server is configured by one TOML file, command-line flags that override
it, or Python code when it is embedded. Adapters are chosen here and nowhere
else, so switching from the in-memory store to SQLite changes no code.

- [Command line](#command-line)
- [The config file](#the-config-file)
- [Stores](#stores)
- [Runtime settings](#runtime)
- [Effect adapters](#effect-adapters)
- [Observability](#observability)
- [Machines from installed packages](#machines-from-installed-packages)
- [Embedding in Python](#embedding-in-python)

## Command line

```console
$ fsm-server --config fsm.toml
$ fsm-server --machines machines --machines examples/machines --store sqlite --database fsm.db --port 8080
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--config PATH` | none | the TOML config file |
| `--machines DIR` | `machines` | a machines directory, module folder or spec file; repeat for several |
| `--store memory\|sqlite` | `memory` | the event store |
| `--database PATH` | `fsm.db` | the SQLite file |
| `--host` | `127.0.0.1` | address to listen on |
| `--port` | `8000` | port to listen on |
| `--log-level` | `info` | `debug`, `info`, `warning` or `error` |
| `--log-format` | `text` | `text`, or `json` for one JSON object per line |

Flags override the file. `python -m fsm` is the same as `fsm-server`.

## The config file

```toml
# fsm.toml
machines = ["machines", "examples/machines"]   # where to load modules from
store = "sqlite"                               # "memory" or "sqlite"
database = "/var/lib/fsm/fsm.db"               # the SQLite file

[runtime]
mailbox_size = 1000
idle_timeout = 300.0
snapshot_every = 100

[observability]
metrics = true
tracing = "none"

[adapters.relay]
factory = "examples.devices.real_hardware:SerialRelayBoard"
port = "/dev/ttyUSB0"
instance_id = "living-room"
channels = { heater = 1 }
```

Unknown keys are errors, so a typo is caught at startup rather than ignored.
Relative paths are relative to the directory the server starts in.

## Stores

| `store` | Keeps | Use it for |
| --- | --- | --- |
| `memory` | everything in memory; gone when the process exits | development, tests, demos |
| `sqlite` | the log, snapshots, idempotency keys, outbox and timers in one SQLite file, in WAL mode | single-node production |

Both behave the same: they check revisions, deduplicate keys, commit the log
and outbox together, and store values as JSON (so a context value that is not
JSON fails in both). The SQLite file records a schema version and the server
refuses a file with another one.

## Runtime

`[runtime]` settings, all optional:

| Setting | Default | Meaning |
| --- | --- | --- |
| `mailbox_size` | 1000 | queued events per instance before `send` answers 429 |
| `idle_timeout` | 300.0 | seconds without events before an instance is unloaded (and snapshotted) |
| `max_actors` | 10000 | instances kept loaded; the least recently used idle one is unloaded beyond this |
| `snapshot_every` | 100 | write a snapshot every N log records |
| `max_microsteps` | 100 | microsteps one event may cause before it is refused (`too_many_microsteps`) |
| `outbox_batch` | 100 | outbox items read per dispatcher pass |
| `outbox_poll_interval` | 1.0 | seconds between outbox checks when nothing woke the dispatcher |
| `retry_initial` | 1.0 | first retry delay for a failed effect, in seconds |
| `retry_max` | 300.0 | the longest retry delay; delays double up to this |
| `timer_retry` | 1.0 | delay before re-firing a timer whose event could not be queued |
| `tracked_events` | 100000 | event statuses kept in memory for `GET /events/{id}` |

## Effect adapters

Each `[adapters.<name>]` section builds the adapter that `Effect.call("<name>",
…)` reaches. `factory` is `module:callable`; every other key is passed to it as
a keyword argument.

```toml
[adapters.email]
factory = "myapp.adapters:SmtpAdapter"
host = "smtp.example.com"
port = 587

[adapters.gpio]
factory = "examples.devices.real_hardware:GpioZeroTrafficLight"
instance_id = "crossing-1"
pins = { red = 17, yellow = 27, green = 22, walk = 23, wait = 24 }
button_pin = 25
```

The module must be importable from where the server runs (installed, or on
`PYTHONPATH`). See [effects and adapters](effects-and-adapters.md) for writing
one. [`examples/fsm.toml`](../examples/fsm.toml) wires every example to its
simulated hardware.

## Observability

```toml
[observability]
metrics = true        # Prometheus metrics on /metrics
tracing = "none"      # or "console": print OpenTelemetry spans to stdout
```

To send spans elsewhere, embed the server and call
`fsm.observability.configure_tracing(exporter)` with any OpenTelemetry
`SpanExporter`, such as `OTLPSpanExporter` from `opentelemetry-exporter-otlp`.
See [operations](operations.md).

## Machines from installed packages

A Python package can ship machine modules. Declare an entry point in the
`fsm.machines` group that names a package whose folder is a module folder (or a
folder of module folders), or a callable that returns such a path:

```toml
# the package's pyproject.toml
[project.entry-points."fsm.machines"]
lighting = "acme_lighting.machines"
```

Every server with the package installed loads those modules at startup and on
`POST /admin/reload`, next to the configured `machines` directories.

## Embedding in Python

Build a runtime from a config:

```python
from fsm.config import Config, build_runtime

runtime = build_runtime(Config.from_toml("fsm.toml"))
async with runtime:
    view = await runtime.create("smart_lock", instance_id="front-door")
```

Or wire the parts yourself:

```python
from fsm.adapters import SqliteEventStore, SqliteTimerStore
from fsm.config import RuntimeConfig
from fsm.modules import Registry
from fsm.runtime import Runtime

registry = Registry(["machines"])
registry.reload()
store = SqliteEventStore("fsm.db")

runtime = Runtime(
    registry,
    store=store,
    timer_store=SqliteTimerStore(store),        # same file, same connection
    adapters={"lock": MyLockAdapter()},
    config=RuntimeConfig(snapshot_every=50),
    on_close=[store.aclose],
)
```

To serve the API from your own process, `fsm.api.http.create_app(runtime)`
returns an ASGI app whose lifespan starts and stops the runtime; run it with
uvicorn or any ASGI server. The [Python API](python-api.md) lists everything.
