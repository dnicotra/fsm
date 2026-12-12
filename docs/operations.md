# Operations

Running the server for real: deployment, security, monitoring, backups,
upgrades and troubleshooting.

- [Deploying](#deploying)
- [Security](#security)
- [Metrics](#metrics)
- [Tracing](#tracing)
- [Logs](#logs)
- [Replay check](#replay-check)
- [Backups](#backups)
- [Upgrading machines](#upgrading-machines)
- [Capacity](#capacity)
- [Troubleshooting](#troubleshooting)

## Deploying

One process, one SQLite file. A minimal config:

```toml
# /etc/fsm/fsm.toml
machines = ["/srv/fsm/machines"]
store = "sqlite"
database = "/var/lib/fsm/fsm.db"

[observability]
metrics = true
```

A systemd unit:

```ini
# /etc/systemd/system/fsm.service
[Unit]
Description=FSM server
After=network.target

[Service]
User=fsm
WorkingDirectory=/srv/fsm
ExecStart=/srv/fsm/.venv/bin/fsm-server --config /etc/fsm/fsm.toml --host 127.0.0.1 --port 8000 --log-format json
Restart=on-failure
# Give actors time to drain their mailboxes and write snapshots.
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
```

On `SIGTERM` the server stops accepting events, stops the adapters, timers and
dispatcher, lets every instance finish its queued events, writes snapshots and
exits. Undelivered effects and pending timers stay in the database for the
next start.

Run exactly one server per database file. Two servers on one file would not
corrupt it (every append checks the revision) but would fight over instances
and both run the timers. Several nodes are the next step in the
[design](../DESIGN.md#what-changed-from-the-first-design), not this version.

On a device such as a Raspberry Pi, the same unit works; give the `fsm` user
access to the hardware (the `gpio` or `dialout` group), and keep the database
on storage that survives power loss.

## Security

The server has **no authentication or authorisation**. Anyone who can reach
the port can create instances, send any event, read every context and
`POST /admin/reload`. So:

- listen on `127.0.0.1` (the default) or a private network;
- put a reverse proxy in front for anything else, with TLS, authentication,
  and `/admin/*` restricted to operators;
- treat contexts and event payloads as visible to every API client.

Hooks modules are Python code run in the server process: loading a module is
running its code. Only load modules from people you trust, and protect the
machines directories like the server's own code.

## Metrics

With `metrics = true`, `GET /metrics` serves Prometheus text format.

| Metric | Type | Meaning |
| --- | --- | --- |
| `fsm_events_total{machine,status}` | counter | events by final status: committed, ignored, rejected, failed |
| `fsm_events_rejected_total{machine,reason}` | counter | refused events by reason |
| `fsm_event_latency_seconds{machine}` | histogram | from queued to committed or refused |
| `fsm_step_seconds{machine}` | histogram | time in the pure step (your hooks) |
| `fsm_commit_seconds` | histogram | time in the store append |
| `fsm_effects_total{kind,result}` | counter | dispatched effects: `ok`, `retry`, `dropped` |
| `fsm_active_actors` | gauge | instances loaded in memory |
| `fsm_mailbox_depth{stat}` | gauge | queued events: `total`, and `max` for the deepest mailbox |
| `fsm_outbox_pending` | gauge | effects not yet delivered |
| `fsm_outbox_lag_seconds` | gauge | age of the oldest undelivered effect |
| `fsm_timers_pending` | gauge | timers waiting to fire |
| `fsm_timer_lag_seconds` | gauge | how overdue the most overdue timer is |
| `fsm_machines_loaded` | gauge | loaded machine versions |

Alerts worth having:

| Alert on | Usually means |
| --- | --- |
| `fsm_outbox_lag_seconds` growing | an adapter is failing or slow; look for `retry` in `fsm_effects_total` and warnings in the logs |
| `fsm_effects_total{result="dropped"}` increasing | events sent to instances that don't exist |
| `fsm_timer_lag_seconds` above a few seconds | the timer service can't queue timer events: full mailboxes or an overloaded loop |
| `fsm_mailbox_depth{stat="max"}` near `mailbox_size` | an instance is flooded; clients will get 429 |
| `fsm_events_total{status="failed"}` increasing | the store is failing |
| `fsm_step_seconds` p99 high | a slow hook is blocking the event loop |

## Tracing

The runtime emits OpenTelemetry spans through the API; they are recorded once
an SDK is installed: `tracing = "console"` in the config, or in Python:

```python
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from fsm.observability import configure_tracing

configure_tracing(OTLPSpanExporter(endpoint="http://collector:4317"))
```

| Span | Covers | Attributes |
| --- | --- | --- |
| `fsm.event <name>` | from queued to committed or refused | `fsm.instance_id`, `fsm.event`, `fsm.event_id`, `fsm.machine`, `fsm.status`, `fsm.revision`, `fsm.reason` |
| `fsm.step` (child) | the pure step | |
| `fsm.commit` (child) | the store append | `fsm.revision` |
| `fsm.effect <kind>` | one delivery attempt of an effect, linked to the event's span | `fsm.instance_id`, `fsm.revision`, `fsm.effect`, `fsm.attempt`, `fsm.result` |

## Logs

`--log-format json` writes one JSON object per line. Lines about an instance
carry its tags:

```json
{"ts": "2026-12-12T01:25:19.794Z", "level": "info", "logger": "fsm.runtime.actor",
 "message": "event paid rejected: no_transition", "instance_id": "o-1", "machine_type": "order",
 "event": "paid", "status": "rejected", "reason": "no_transition", "detail": "no active state handles 'paid'"}
```

| Logger | Level | Logs |
| --- | --- | --- |
| `fsm.runtime.actor` | debug | every committed event |
| `fsm.runtime.actor` | info | every refused event, with reason and detail |
| `fsm.runtime.actor` | error | an instance that failed to process a message (with traceback) |
| `fsm.runtime.dispatcher` | warning | an effect that failed and will be retried |
| `fsm.runtime.dispatcher` | error | an effect dropped for good |
| `fsm.runtime` | error | a module refused at startup |

## Replay check

```console
$ fsm-check --config /etc/fsm/fsm.toml
checked 1342 instances, 0 problems
```

Replays every instance's log and compares it with its snapshot. Run it on a
copy of the database before deploying changed hooks, and from time to time. It
exits 1 if there are problems:

```text
FAIL o-17: snapshot at revision 200 differs from replay in: context
FAIL o-90: log does not replay: o-90: replaying revision 12 ('paid') gave rejected hook_error, not the committed transitions
```

## Backups

The database is in WAL mode, so copy it with SQLite's backup command, which is
safe while the server runs:

```console
$ sqlite3 /var/lib/fsm/fsm.db ".backup '/backup/fsm-$(date +%F).db'"
```

Copying the file alone while the server runs can miss the `-wal` file's
contents. A backup holds everything: logs, snapshots, keys, outbox and timers.
After restoring one, timers that came due in between fire at once, and effects
in the restored outbox run again (adapters see their idempotency keys again).

## Upgrading machines

1. Keep the current version loadable (see [versions](runtime.md#versions-and-migrations)):
   copy its spec and hooks to versioned names.
2. Write the new version, with `migrate_from_<old>` if instances should move.
3. `fsm-lint`, and `fsm-check` against a copy of production data.
4. `POST /admin/reload`: new instances use the new version; nothing else
   changes.
5. Migrate instances that should move: `POST /instances/{id}/migrate`.
6. Remove an old version only when no instance's log mentions it.

Upgrading the server itself: stop it, install, start it. Instances, timers and
effects carry over.

## Capacity

Everything runs in one asyncio process. The work per event is your hooks (the
step), one SQLite transaction (the commit) and the effects. Some guidance:

- Hooks run on the event loop; a slow hook delays everything. Keep them in
  microseconds and move slow work to adapters. `fsm_step_seconds` shows them.
- Every commit is a SQLite transaction with `synchronous=NORMAL`, and writes
  are serialised. As a reference point, a small counter machine sustained about
  1 700 events per second on SQLite and 4 000 to 8 000 in memory, end to end
  (commit plus delivering each event's transition notice), on one core of a
  cloud container, whether the events went to 1 instance or were spread over
  50. Measure your own machines: hooks and adapters usually dominate.
- Memory grows with live instances (`max_actors`, `idle_timeout`) and their
  contexts. Keep contexts small; put large data elsewhere and keep a reference.
- The log, the idempotency keys and the event statuses grow with traffic.
  The log is kept forever: it is the history.

## Troubleshooting

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| an event answers `409 no_transition` | the instance is not in a state that handles it | check `allowed_events` in `GET /instances/{id}` |
| `422 guards_failed` | every guard on the event returned false | check the payload and context against the guards |
| `422 hook_error` | a guard or action raised | the `detail` names the hook and the exception |
| `422 context_invalid` | the step would break the schema | the `detail` has the JSON path |
| `429 mailbox_full` | the instance has `mailbox_size` events queued | slow down, or find why it is slow (`fsm_step_seconds`) |
| `500` with status `failed` | the store failed | check disk space and permissions; resend with the same idempotency key |
| effects not happening | the adapter is failing, or missing | `fsm_effects_total{result="retry"}`, dispatcher warnings; is the adapter configured under that name? |
| a timer did not fire | its state was left (`stale_timer` in the logs), or the server was down | timers fire on the next start; check `fsm_timer_lag_seconds` |
| startup logs `module refused` | a spec failed validation | run `fsm-lint` on it; the other modules still serve |
| `bump the version instead of changing it` | a loaded version's spec, hooks or schema changed | restore the old content and save the change as a new version |
| `ReplayError` loading an instance | its log no longer replays: hooks changed in place, or a version is missing | restore the old hooks as their own version; `fsm-check` lists affected instances |
| `RuntimeError: ... has schema version` | the database was made by another server version | use the matching server version |
