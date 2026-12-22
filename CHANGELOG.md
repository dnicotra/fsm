# Changelog

## Unreleased

- **Event arguments** (decision D25, [guide](https://dnicotra.github.io/labfsm/guides/arguments/)):
  the parameters of an event's callbacks (`on_start(self, run: int, comment: str = "")`) are
  published with the machine. The web UI asks for them in a form, `<sm-button args='{...}'>` gives
  fixed ones, and `labfsm get` lists them. `Annotated[int, Arg(range=..., unit=...,
  description=...)]` adds details.
- **Breaking**: the arguments of an event are checked before it starts, and converted to their
  annotated types. A missing, unknown or invalid one is refused with the new
  `ArgumentRejected`; a missing one used to fail half-way through the callbacks, and the others
  passed unnoticed.
- **Breaking**: refused when the class is defined: a `.when()` rule on an event with a required
  argument, and an event argument called `timeout`, `delay`, `send_id` or `internal`, which
  `send()` keeps for itself.
- `labfsm send` passes an argument that the event declares as `str` as text (`comment=42`).
- **`@reads(...)`** (decision D23): one method reads several parameters, for hardware calls
  that yield several values. If it raises, all of them get quality `error`; a value that does
  not convert affects only its own parameter; all are updated together, also for the machines that watch this one
  (new field `ParamMsg.more`; older versions ignore it). Class definitions
  with a parameter that has two readers, or `every` on a parameter read by `@reads`, are
  refused. The DAQ example uses it for its status call, and fails safe with `unreliable()`
  instead of a made-up `UNREACHABLE` state.
- **`polled_in=[...]`** (decision D24) on `Monitored`, `Setting` and `@reads`: poll only in
  these states, at once on entering them. In the others a monitored value keeps its last
  value with the new quality `inactive`, so rules do not act on it, and `unreliable()` is
  false. **Breaking on the bus**: a process running an older version shows a machine that
  publishes this quality as DEAD; upgrade every process before using `polled_in`.
- **Breaking**: `Setting(allowed_in=...)` with a state the class does not have is refused when
  the class is defined, and so is an empty list. A typo used to make the setting read-only in
  the state meant.
- When a command fails because of an event queued by a callback, the caller's
  `TransitionNotAllowed.event` is that event (new field `CommandReply.failed_event`).
- Fixed: two rules undoing each other, each failing after its transition (in an `after_`
  callback or a queued event), looped for ever: such transitions did not count for the loop
  limit. They are now halted like any others.
- An automatic transition that fails because another machine refused a command of its callback
  is logged as an error. It used to be silent.
- Polling is per reader: the poll statistics and the current interval moved from
  `ParamState` to `ReaderState` (`labfsm.readers.reader_state(machine, "read_x")`), and
  `ParamMeta.reader` names the method that feeds a parameter. `read_<name>` methods are
  found when the class is defined; one that exists only on the instance is no longer polled.
- Changing the poll interval of a parameter that has no reader is refused
  (`CommandRejected`); it used to be accepted without effect.
- Every public function, method and constructor of the Python API now has a docstring
  that documents each of its arguments, so the Python API reference
  lists them all. `labfsm run --log-level` gained its help text.
- Fixed in the web UI: a button stayed greyed out after triggering a transition of a state
  to itself (`<sm-buttons>`), or after an event that failed (`<sm-button>`).
- Fixed: when an event queued by a callback (`self.send("next")` in an `after_` hook) fails,
  the log and the command's reply name that event instead of the one that was sent, which
  completed. After an automatic transition the state is now published at once in this case
  too, before any other rule fires.

## 1.0.0 — 2026-12-21

The first release. Everything below is in it. The changes listed before the development
history were made after the core was complete; the notes under
[Upgrading from a development checkout](#upgrading-from-a-development-checkout) are for code
written against an earlier commit.

### Renamed to `labfsm`

- **Renamed to `labfsm`** (decision D15), because `fsm` is taken on PyPI: install
  `labfsm`, `import labfsm`, run `labfsm run ...`. The environment variables are now
  `LABFSM_BUS` and `LABFSM_USER`, and the loggers `labfsm.*`. Bus subjects, the `fsm_*`
  hooks and other wire-level names are unchanged.
  The repository is now `dnicotra/labfsm` and the documentation
  <https://dnicotra.github.io/labfsm/>.

### Added

- **License**: labfsm is released under the MIT License (`LICENSE`).
- `labfsm --version`.
- **Interruptible commands** (decision D17). A long command no longer freezes its machine:
  state publication stays current, rules are evaluated while its callbacks run, and an
  automatic transition that becomes enabled interrupts it (opt out with
  `.when(p, interrupt=False)`). Events marked `.interrupts()` (e.g. `stop`) interrupt the
  running command instead of waiting in line; `handle.abort()` / `labfsm abort` / the UI's
  abort button interrupt it and drop the waiting commands. Interrupted senders get the
  new `CommandInterrupted`. Rule-fired transitions, setting writes and control actions are
  never interrupted. Blocking callbacks cooperate through `self.fsm_sleep()` (which also
  lets the machine's readings through while it waits) and `self.fsm_interrupted`. New
  guide: *Long commands and interruption*; new example: `examples/ramp` (HV ramp). The
  crate's `power_off` and the interlock's `ramp_down` are now interrupting events.
- **Immediate settings** (decision D22): `Setting(..., immediate=True)` is written at once
  even while a command runs (a ramp rate, a setpoint during a cool-down), still validated
  against the current state and written through the worker thread; other settings keep
  waiting for the running command.
- **`param.unreliable()`** (decision D21): a predicate that is true when a reading cannot
  be trusted (its reader failed, its machine is DEAD), so that protective rules fail safe:
  `trip = on.to(fault).when(current.above(2.0) | current.unreliable())`. A comparison alone
  is unknown on such a reading and does not fire. The HV ramp example's trip uses it; the
  rules guide documents labfsm's role as the operating layer, with hazards protected in
  hardware.
- **Lifecycle hooks** (decision D19): `fsm_resume()` lets a machine start, after a crash or
  a restart, in the state its hardware is in (without re-running entry callbacks);
  `fsm_shutdown()` leaves the hardware safe on a normal stop (Ctrl+C, `SIGTERM`,
  `Tree.close()`), after the running command was interrupted. The default is unchanged:
  the initial state. `DomainRuntime.stop(graceful=...)`, `shutdown_timeout=`. The serial
  instrument example shows both.
- **Guards against accidents** (decision D20): `labfsm run --ui-read-only` serves an
  overview that refuses commands, and each browser is its own user (see *Changed*).
  Deployment docs: the security model (isolate the network for real protection) and NATS
  URLs with TLS and credentials.
- **Large parameter values** (decision D16): transports expose `max_payload` and raise
  `PayloadTooLarge` (the in-memory bus now enforces NATS's 1 MiB default); a value too large
  becomes quality `error` instead of being silently dropped; snapshots are fitted under the
  limit and omitted values fetched separately, fixing machines with large parameters
  showing DEAD forever over NATS; large values are validated, encoded and compared in the
  worker thread in chunks and kept encoded; setting a parameter from a sync callback (worker
  thread) is now thread-safe; the UI and CLI abbreviate large values.
- **Documentation site** (mkdocs-material, published to GitHub Pages by `docs.yml`): a
  four-step tutorial, concepts, eleven guides, an examples gallery, reference pages (CLI,
  configuration, generated Python API, wire protocol), UI screenshots and diagrams.
- **Examples**: six new runnable examples, tested in CI (`tests/test_examples.py`,
  `examples/hello/test_heater.py`, `examples/ramp/test_hv_ramp.py`): heater, vacuum
  interlock, HV ramp, HV crate, serial instrument, DAQ integration.
- **Windows**: CI runs the in-process tests on Windows (Python 3.13).

### Changed

- Rules interrupt commands (see *Added*), and the published state is current while a
  command's callbacks run (it used to show the state before the command until the
  callbacks were done).
- Each browser is now its own user (`ui@<address>`; it used to be one shared
  `ui@<server>`, so ownership taken in one browser did not keep the others out).
- A machine's worker thread is now labfsm's own `WorkerThread` instead of a one-thread
  `ThreadPoolExecutor` (a daemon thread: a hung driver call no longer keeps the process
  alive). `MachineHost.executor` is gone.
- Predicate guards have readable names in diagrams. `labfsm get` lists automatic events
  separately. Command log lines say what was asked.
- Tests: the chaos test (marked `slow`) runs only with `--slow` or when its file is named,
  so a local run takes ~30 s instead of ~42 s. CI runs the in-process tests on Python 3.11
  and 3.12 (~20 s) and everything, with `--slow`, on 3.13; only that job installs
  nats-server and the browser. CI test jobs time out after 15 minutes.

### Fixed

- Transitions were often published without their sender: a rule-fired transition with an
  entry callback (any trip that drops an output), or a command whose callbacks were still
  running in its target state, was published by the scheduler before the action that
  caused it could say who it was. `labfsm watch` then printed no "by rule" or "by alice",
  the log no "(from ...)", and the chaos test's check that no rule fires on stale state
  counted no rule-fired transitions at all, so it could not fail. Each transition now
  records its sender when it happens; the chaos test also checks that its positive
  control is counted.
- On Python 3.11, stopping a machine while a command ran could hang forever
  (`asyncio.wait_for` there can turn a cancellation into a `TimeoutError`, which the
  scheduler's polling loop ignored); CI's 3.11 job hung since the scheduler was added. The
  library now uses `asyncio.timeout` throughout, and a test keeps `wait_for` out.
- A rule-fired transition's new state could be published before its entry callbacks had
  run (observers saw `tripped` before `on_enter_tripped()` had dropped the output); rule
  cascades now publish each transition once it is complete.
- On Windows, CLI output that is piped or redirected (`labfsm tree > tree.txt`) uses the
  ANSI code page and crashed with `UnicodeEncodeError` on the tree's box-drawing lines and
  on units such as `Ω`; such output now uses ASCII lines and spells those units out
  (`10 Ohm`).
- `a.to(x).when(p) | b.to(x).when(q)` silently registered no rule at all; each part now
  keeps its own rule.
- Callbacks attached with a decorator (`@go.on`) failed in hosted machines with "missing 1
  required positional argument: 'self'". They run again, as decision D7 says: not
  offloaded to the worker thread (sync ones run on the event loop).
- The `name=` class keyword never worked (it clashed with the metaclass's own parameter).
- Client commands (`labfsm tree`, `send`, `get`, `watch`...) hung forever, printing
  nothing, when no NATS server answered at `--bus` / `LABFSM_BUS`. They now give up after
  5 seconds with `error: cannot reach the NATS server at URL` and exit status 1. Behind
  this, `Tree.connect()`, `make_transport()` and `NatsTransport` take
  `initial_connect_timeout` (the first connection then raises the new
  `labfsm.errors.BusUnreachable`); runtimes keep waiting for their server, and a connected
  transport still reconnects forever.
- `labfsm run FILE -d NOPE` printed a traceback; a domain with no machine is now a usage
  error (exit status 2), like `nothing to host`. So is a `FILE` or `--config` file that
  does not exist (`labfsm run`, `labfsm diagram`), which also printed a traceback.

### Security

- Web pages from other sites, open in a browser on a lab PC, could drive the machines: a
  cross-site form post to the local expert view could force a state, and any site could
  open the UI's WebSocket and send commands (cross-site request forgery, WebSocket
  hijacking, DNS rebinding). Both UI apps now refuse cross-site WebSocket handshakes and
  posts; the local view also requires a per-process CSRF token and answers only to
  loopback names (decision D18). New `labfsm run --ui-origin` for reverse proxies.

### Upgrading from a development checkout

Machines written against an earlier commit keep working, with these differences:

- **Rules now interrupt commands.** A rule enabled while a command's callback runs no
  longer waits for the callback to finish. If a rule completes the command's work and the
  callback still has something to do after it is enabled, add `interrupt=False` to it.
- **Rules joined with `|` now all fire.** `a.to(x).when(p) | b.to(x).when(q)` used to
  register no rule at all, silently. Check your definitions: rules that never fired before
  will fire now.
- **The published state is current during a command.** Before, a machine was shown in its
  old state until a command's callbacks had all run.
- **Renamed package.** `import fsm` becomes `import labfsm`, the `fsm` command `labfsm`,
  `FSM_BUS`/`FSM_USER` become `LABFSM_BUS`/`LABFSM_USER`. Nothing changes on the bus.
- **Mixed versions on one bus.** A runtime from before interruptible commands answers
  `abort` with "unknown control action"; messages are otherwise compatible both ways. Still,
  upgrade every PC together.

### Development history

How the project was built, before the changes above.

- Renamed the project from `statemachine-dist` to `fsm` (package, import name, command,
  environment variables, internal prefixes); later to `labfsm` (above).

#### Phase 0 — groundwork
- Project replaced: the repository now hosts this project, then called `statemachine-dist`
  (the earlier `fsm-server` code remains in git history).
- Notes on python-statemachine 3.x (`docs/notes/statemachine-api.md`) and design decisions
  (`docs/notes/decisions.md`).
- Transport protocol, in-memory transport and a transport conformance suite.
- `DistributedStateMachine` behaves exactly like `StateMachine` when not hosted (parity tests
  ported from the library's examples).
- CI: ruff, mypy `--strict`, pytest.

#### Phase 1 — core in-process
- `DistributedStateMachine` with `domain=`/`name=` class keywords, `instance(...)` specs.
- `Child`, `Children` (brace expansion), `Peer` relationships and their proxies.
- Predicates (`is_`, `is_dead`, `any/all/none/count`, parameter comparisons) composable
  with `| & ~`, usable as `cond=` guards and in `.when()`.
- Rule engine: declaration order, one firing per cycle, loop guard (32) that halts
  automatic transitions until the next command.
- `Monitored` / `Setting` parameters with polling, deadband, error quality, owner-side
  validation (type, range, enum choices, `allowed_in`).
- Domain runtime: per-machine FIFO command queue, ordered outbox, one worker thread per
  machine for blocking drivers, heartbeats, snapshots, debug loop-lag watchdog.
- `Tree.local`, `testing.py` fixtures (`tree`, `tree_factory`, `FakeInstrument`,
  `kill`/`revive`/`disconnect`/`settle`), example lab, hypothesis property test.

#### Phase 2 — NATS transport
- `NatsTransport`: core NATS pub/sub and request/reply, JetStream KV with emulated per-key
  TTL; passes the transport conformance suite.
- `labfsm run FILE --domain D --bus URL` and `deploy.yaml` loading.
- Request subjects moved to `fsm.<domain>._rpc.<name>.*` (decision D14); the memory
  transport now mirrors NATS's "a plain subscriber swallows requests" semantics.
- The example-lab integration tests run in-process and split across three OS processes.

#### Phase 3 — robustness
- Predicates use three-valued (Kleene) logic: stale information (UNKNOWN machines, stale or
  failing parameters) makes a predicate *unknown*, and rules fire only on a definite True;
  `predicate(..., uses=[...])` for own-parameter lambdas. Property-tested for soundness.
- A runtime that reconnects announces itself and republishes its machines at once; a
  machine coming back from DEAD is UNKNOWN until its snapshot arrives.
- Chaos test: the lab across three processes with random crashes, restarts and network
  cuts (per-process TCP relays); checks the DEAD deadline, convergence within 2 s and that no
  rule fires on stale state (with a deterministic phase and a positive control).
- Example coordinator made idempotent across restarts.

#### Phase 4 — ownership and CLI
- Ownership leases in the `fsm_owners` KV bucket (renewed by the holder, expiring after
  a crash), propagation down `Child` links, `NotOwner` for commands and Setting writes,
  forced takes (logged), include/exclude (excluded children leave the parent's ownership
  tree, its rules and its commands), manual mode.
- `kv_watch` returns once the current entries are delivered; taking a lease checks the
  ancestor chain with fresh KV reads.
- CLI: `tree`, `send`, `get`, `set`, `watch`, `take`, `release`, `include`, `exclude`,
  `manual`, with smoke tests against the multi-process NATS lab.

#### Phase 5 — web UI
- `run --ui`: FastAPI overview app (all interfaces) and a local expert app on a separate
  listener bound to 127.0.0.1; the browser talks JSON over a WebSocket to a bridge that
  subscribes only to what the open page shows. htmx and all assets ship in the package.
- Generated panels (state, buttons for allowed non-automatic events, widgets by parameter
  type with limit colouring and range validation, in-browser trends, a built-in SVG diagram
  with the active state highlighted), per-machine `Panel` layouts, free HTML panels with
  `<sm-*>` custom elements, `<sm-include>` with `$var` substitution, overrides with
  `<sm-panel for="...">`, and hot reload.
- Overview: the lab's `overview.html` synoptic or a generated tree with faults pinned at the
  top and a live transition log. Local view: driver errors, poll timings, process log, rule
  errors; force state, force-take, poll interval, driver reconnect (all logged).
- Tests over HTTP/WebSocket and in a real browser (Playwright).

#### Phase 6 — polish
- `labfsm diagram FILE [-o out.svg|.dot|.md]`: per-machine diagrams via
  python-statemachine (Graphviz when installed, else the built-in SVG renderer or Mermaid)
  and the domain tree.
- Exporters: InfluxDB line protocol (batched, to the v2 HTTP API or any writer) and a
  Prometheus `/metrics` endpoint (`run --prometheus PORT`).
- Documentation site (mkdocs): quickstart, concepts, lab tutorial, UI, CLI, deployment,
  testing, exporters, "why not Tango or EPICS?"; README with the positioning statement.
- `FakeInstrument` moved to `labfsm.sim` so the example lab runs without pytest
  (re-exported from `labfsm.testing`); `examples/lab/drive.py`.
