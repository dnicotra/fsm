# Design decisions

labfsm was built from a design specification (working title `statemachine-dist`) that is
not part of these docs; "the spec" below means that document. These notes record the
decisions taken where the spec was ambiguous, where python-statemachine's behaviour differs
from the spec's assumptions, and where later work changed the design. The rule applied
throughout: keep user code identical between local and distributed runs; when the library
contradicts the spec, the library wins.

Each decision is numbered (D1, D2...) so that the guides, the changelog and the code can
refer to it.

## D1 — python-statemachine 3.x, not 2.x

The spec asks for "latest 2.x". The current release is 3.2 and the spec also says to check
the *installed* version's API. 3.x keeps every API the spec relies on (`StateMachine`,
`State.to`, `cond=`, listeners, the async engine, `allowed_events`,
`TransitionNotAllowed`, diagrams) and adds statecharts. We depend on
`python-statemachine>=3.0,<4`. Notable 3.x differences: `current_state` is deprecated in
favour of `configuration`; the async engine needs `await activate_initial_state()`.

## D2 — `.when()` keeps the method form

No public hook can add a method to the `TransitionList` returned by `State.to`, so the
metaclass namespace re-classes plain `State` objects to a subclass whose builders return
a `TransitionList` subclass with `.when()` (see `_compat.py` and
`notes/statemachine-api.md`). The function form `when(transitions, predicate)` exists too
and is required inside nested `State.Compound` bodies.

## D3 — automatic transitions are level-triggered and also manually sendable

A rule fires whenever its predicate *holds* while the machine is in a source state
(checked after every relevant change), not only on a false→true edge. This is what makes
"after quiescence no rule is enabled" a meaningful invariant. The event stays an ordinary
event: it can also be sent by hand (no hidden guard is added). If a guard (`cond=`) on the
transition rejects it, the rule is skipped for that cycle.

## D4 — rule cascades and command replies

A command's reply carries the state right after the commanded transition; automatic
transitions triggered by it run afterwards, before the next command starts. (Since D17 a
rule can also cut a command's callbacks short; the ordering below still holds once the
command has ended.) A `RuleLoopError` (more than 32 automatic transitions for one trigger) is logged,
kept in the host's `rule_errors` (shown in the local UI) and stops the cascade; there is no
caller to raise it to. The machine then stays in its last state with automatic
transitions *halted* until the next command arrives: otherwise every following trigger
would replay the same 32-step loop.

## D5 — published state of statecharts

`StateMsg.state` is the comma-joined list of active state ids (for flat machines, simply
the state id). `proxy.is_("x")` tests membership.

## D6 — one worker thread per machine

Synchronous callbacks, readers and writers of a machine run in a single worker thread
owned by that machine. A slow instrument therefore never stalls the event loop or another
machine, and calls to one instrument never run concurrently (most VISA/serial drivers are
not thread-safe).

## D7 — sync callbacks are offloaded only when hosted

Outside a runtime a `DistributedStateMachine` is byte-for-byte a `StateMachine` (sync
engine, callbacks run inline). When hosted, synchronous action callbacks found by name are
replaced, on the instance, by async wrappers that run them in the worker thread; this
switches the machine to the library's async engine. Guards stay synchronous and inline:
they must be quick. Callbacks registered by decorator (`@event.on`) are not offloaded; use
`async def` plus `await self.run_blocking(...)` there.

## D8 — DEAD only on liveness failures, not on slow commands

A command *timeout* raises `CommandTimeout` but does not mark the target DEAD (a slow
`on_switch_on` is not a dead machine). No responders / a closed connection and failed
snapshot requests do mark it DEAD. Heartbeat silence for `3 × interval` marks DEAD.

## D9 — epochs

Messages carry the publishing runtime's *epoch* (a random id chosen at start). A proxy that
sees a new epoch (in a heartbeat or a message) resynchronises from a snapshot. Without it,
a restarted runtime's sequence numbers would restart at 1 and be dropped as duplicates.

## D10 — parent commands to excluded or manual children are dropped, not errors

`Child.send()` to an excluded child returns `None` without sending; a child in manual mode
answers its parent's commands with an "ignored" reply. Both are logged. This keeps a
parent's `on_prepare` working when an operator has partitioned the tree.

## D11 — ownership tokens are user names

The spec puts authentication out of scope. A command's `owner_token` is the sender's user
name (for a machine, its effective owner). Exclusion resets when the parent restarts.

## D12 — KV TTL emulation on NATS

JetStream KV (server 2.10) has no per-key TTL on updates. The NATS transport stores
`{value, expires_at}` envelopes and treats expired entries as absent; watchers fire a
deletion when a watched entry's expiry passes without renewal. Clocks of the lab PCs are
assumed to agree to well under a lease TTL (default 10 s).

## D13 — `prepare` cannot be an event name

python-statemachine 3.x stores its `prepare_event` callback group in the class attribute
`prepare`; an event of that name replaces it and every transition then fails with an
`AttributeError` (in plain `StateMachine` too). `DistributedStateMachine` rejects such a
class at definition time with a clear `InvalidDefinition`. The spec's lab example uses
`configure` instead of `prepare`.

## D14 — request subjects live under `fsm.<domain>._rpc.<name>`

The spec lists `fsm.<domain>.<name>.cmd` and `.snapshot`. A proxy subscribes to
`fsm.<domain>.<name>.>` (one subscription, so state and parameter messages stay in order);
on NATS that subscription also matches the request subjects and therefore counts as a
responder, so a request to a dead machine would time out instead of failing fast with "no
responders". Commands and snapshots are therefore served on
`fsm.<domain>._rpc.<name>.cmd|snapshot`; machine and domain names may not start with `_`.
Publications keep the spec's subjects. The in-memory transport mirrors the NATS behaviour
(a plain matching subscriber swallows a request) and the conformance suite checks it.

## D15 — the project is called `labfsm`

The spec's working name was `statemachine-dist`; the project was first called `fsm`, and was
renamed `labfsm` before its first release because `fsm` is taken on PyPI (and a second `fsm`
package would clash on `import fsm`). `labfsm` names the distribution, the import package
(`import labfsm`), the command (`labfsm run ...`), the loggers (`labfsm.*`) and the
environment variables (`LABFSM_BUS`, `LABFSM_USER`). Names on the wire and in user code keep
the short `fsm` prefix, so the rename changed nothing on the bus: the subjects
(`fsm.<domain>...`), the `fsm_owners` KV bucket, the hook methods and attributes
(`fsm_resume()`, `fsm_shutdown()`, `fsm_sleep()`...), the UI's `X-FSM-Token` header and the
default InfluxDB measurement. The `<sm-*>` HTML elements keep the spec's names.

## D16 — large parameter values

A value must fit in one bus message (NATS `max_payload`, 1 MiB by default); the in-memory bus
enforces the same limit so that local runs fail like distributed ones. Owner side, a value
too large is published as quality `error` (once) instead of being dropped by the transport;
snapshots are fitted under the limit and omit the largest values, which proxies then fetch
one by one — a machine's *state* can always be synchronised, and size is never mistaken for
death. Command replies too large drop their `result`.

Moving O(size) work to a thread is not enough in CPython: `pydantic` validation, `msgpack`
encoding, list comparison, freeing a big list and full GC passes all hold the GIL. Above
64 KB the runtime therefore validates and encodes `list[...]` values in chunks (the
interpreter switches threads between chunks), compares encoded bytes, and keeps only the
encoded form (bytes are not tracked by the GC and free instantly). Measured worst event-loop
stall while polling a 1000 × 1000 matrix: 152 ms → 30 ms (reader returning lists),
235 ms → 15 ms (reader returning a numpy array).

## D17 — commands are interruptible

Before, a machine ran one job at a time and a command's callbacks ran to completion: while
`after_start` ramped for 30 s, the machine's rules were not evaluated (a `trip` on
overcurrent waited 30 s), `stop` waited in line, and the published state still showed the
state before the command. Now the host runs one **action** at a time (a command, or one
cascade of automatic transitions) as a separate task, and its scheduler keeps working while
the action runs:

- **State publication** follows the engine's configuration while a *command* runs: a long
  callback in the target state is published in the target state. A rule cascade publishes
  each transition once it is complete, protective entry callbacks included, so that
  `tripped` is never shown before `on_enter_tripped()` has made the hardware safe.
- **Rules interrupt commands** (by default; `.when(p, interrupt=False)` opts out). While a
  command's user callback is running, an automatic transition that becomes enabled in the
  current configuration (guards included) cancels the command, then fires. If the commanded
  transition had already entered its target, the command **succeeds** (`ok`, with
  `interrupted` set in the reply): the rule merely took over sooner than D4 would have.
  Otherwise the caller gets `CommandInterrupted`. Rules only interrupt while a user
  callback runs, not in the library's bookkeeping between callbacks: a command that is
  ending is let to end.
- **Interrupting events** (`stop = (...).interrupts()`) jump the line: sent while a command
  runs, they interrupt it if they are allowed in the current state (after the usual owner
  and manual-mode checks), otherwise they wait and run first. The interrupted caller gets
  `CommandInterrupted`.
- **`abort`** (a control action; `handle.abort()`, `labfsm abort`, the UI's abort button)
  interrupts the running command and drops the commands waiting behind it.
- **Protective work is never interrupted**: rule cascades (an `on_trip` ramping down must
  finish), setting writes and control actions run to completion; interrupting events wait
  for them.

Rules interrupt only while a user callback runs, as tracked by the wrappers the runtime
installs on callbacks found by name. Callbacks attached as callables (`@event.on`
decorators) are left as the library calls them (D7), so rules do not interrupt them;
interrupting events and `abort` do.

Interruption is `Task.cancel()`: an `async` callback gets `CancelledError` at its next
`await`. With python-statemachine's atomic configuration updates (`StateMachine` default) a
cancelled transition leaves the machine either in its source state (cut in `before`/`exit`/
`on` callbacks) or in its target state (cut in `enter`/`after`); exit callbacks that already
ran are not undone. A *blocking* callback in the worker thread cannot be cancelled from
outside: it should wait with `self.fsm_sleep(s)` (raises `CommandInterrupted` at once) or
check `self.fsm_interrupted`. While a callback waits in `fsm_sleep()`, the calls queued for
the worker thread (the machine's own parameter reads above all) run in that thread
meanwhile, so rules on the machine's own readings keep working during a blocking ramp and
driver calls still never overlap (D6). A blocking callback that does neither holds the
thread until it returns: the interruption still takes effect at once on the state machine,
but the next blocking call waits, and a warning is logged.

The worker thread is labfsm's own `WorkerThread` (`labfsm/worker.py`) rather than a
`ThreadPoolExecutor`: an executor keeps its queue to itself, and a read queued while a
callback was between two sleeps would have waited for the whole callback, freezing that
parameter for the rest of the ramp. It is a daemon thread, so a driver call that never
returns does not keep the process alive.

## D18 — cross-site protection of the UI

There is no authentication (D11): the overview trusts everyone who can reach it, the local
expert view everyone on its PC. But a browser on that PC also runs pages from anywhere, and
three standard attacks let such a page drive the machines: a cross-site **form post** to
`/local/action` (browsers send those without asking), a cross-site **WebSocket** to `/ws`
of either app (WebSockets are not bound by the same-origin policy), and **DNS rebinding**
(a page re-points its own host name at `127.0.0.1`, so its requests count as same-origin).
All three worked: a form on another site could force a state through the local view.

Both apps now sit behind an ASGI middleware (`labfsm/ui/security.py`) that refuses with 403:

- WebSocket handshakes and state-changing requests whose `Origin` names another site than
  their `Host`, unless listed with `--ui-origin` (a reverse proxy's public origin). A
  request without `Origin` passes: browsers always send one on WebSocket handshakes and
  cross-site posts, so its absence means a program (the CLI, a script), which needs no
  protection from web pages;
- on the local app, requests whose `Host` is not `127.0.0.1`, `localhost` or `::1`
  (rebinding);
- on the local app, posts without its CSRF token. The token is random per process; the
  local pages carry it in `hx-headers` and htmx sends it with every request.

Not covered: anyone who can reach the overview over the network can still operate the lab
under any user name, and the overview does not check its `Host` (a rebinding page could
read it). That is the missing authentication, a separate decision.

## D19 — restarts and shutdown are the machine's choice

A restarted process used to put every machine in its initial state, running its entry
callbacks, whatever the hardware was doing: after a crash with the high voltage on, the
tree said `off`. What is right depends on the instrument (keep a cryostat cold, but drop a
supply to 0 V?), so each machine chooses, with a minimal default:

- `fsm_resume() -> str | None`, called during construction (from `super().__init__()`,
  once the driver is open), returns the state to start in. The machine is then built on a
  python-statemachine model that already holds that state, so the library skips the
  initial entry: **no entry callbacks run**, nothing is sent to the hardware. Only
  top-level atomic states can be resumed. It must be synchronous (it runs inside
  `__init__`). On an exception or an unknown state the default applies, and the error is
  logged.
- The **default** (`None`) is the old behaviour: the initial state, entered with its
  callbacks. For the usual machine whose initial state is `off`, that already drives the
  hardware to safe.
- `fsm_shutdown()` runs on a graceful stop (`DomainRuntime.stop()`, which `labfsm run` calls
  on Ctrl+C and `SIGTERM`, and `Tree.close()`), after the host stopped serving commands,
  interrupted the running command (`CommandInterrupted` "... by shutdown"), let a running
  rule cascade finish and stopped polling. It runs through `_call` (worker thread for a
  plain `def`), within `shutdown_timeout` (10 s) for all machines together; a hook still
  running then is abandoned and logged. The default does nothing. `stop(graceful=False)`
  (used by `Tree.kill` to simulate a crash) skips all of it.

`Tree.close()` now stops its runtimes before its own client side, so that commands it sent
get their replies during a graceful stop.

## D20 — guards against accidents; isolation against people

The lab is protected from people who mean harm by its network, not by labfsm (the owner's
choice): labfsm offers no authentication, and a lab that needs it puts its PCs, its NATS server
and its UI on a network of their own. Within that network labfsm guards against accidents:

- **each browser is its own user** (`ui@<browser address>`). Before, every browser of an
  overview was `ui@<server>`, the same user, so ownership taken in one browser let all the
  others operate. Typing someone else's name remains possible: deliberate, not an accident.
  Behind a reverse proxy every browser has the proxy's address.
- **`--ui-read-only`** makes the overview refuse `send`, `set`, `control`, `take` and
  `release` (server side; the page greys its controls out). The local view, on the PC
  itself, is not affected.
- Cross-site protection (D18) keeps web pages from other sites out.
- The bus: NATS URLs already carry TLS (`tls://`) and credentials (`nats://user:pass@`);
  documented rather than wrapped in options.

## D21 — labfsm is the operating layer; rules can fail safe

The owner chose: labfsm is the lab's operating layer, and hazards are protected in hardware
(an instrument's own limits, an interlock loop, a PLC, a watchdog relay). labfsm's rules are
operational interlocks and a second line of defence, never the only one. This is also the
promise labfsm can keep to other labs: a Python process on a PC can die, stall or hang on a
driver call, and a crash runs no code at all.

What follows from it:

- The three-valued logic stays: a rule never fires on unknown information, which keeps
  reconnections and start-ups from tripping things.
- But a lost reading must not be silent, so parameters get `unreliable()`: definitely true
  when the reader failed (quality `error`), the machine is DEAD, or the parameter does not
  exist; false while not read yet and for an excluded child; unknown only while a related
  machine is UNKNOWN. Protective rules join it: `current.above(2) | current.unreliable()`.
  It cannot detect a reading frozen by a hung driver call (stable values are not
  re-published), which the docs say.
- The docs state the role plainly (rules guide, "Interlocks and safety") with a test for
  each hazard: what happens if labfsm freezes for ten seconds at the worst moment?

## D22 — immediate settings

Setting writes are commands: they wait for the running command (D17), so a ramp rate or a
cool-down setpoint could not be adjusted while the ramp or the cool-down ran. Making every
write immediate would be wrong by default: callbacks often read a setting once, at the
start, so a change during the command would be half-applied or silently ignored, and
`allowed_in` would be checked mid-command. So it is opt-in, per setting:
`Setting(..., immediate=True)`.

An immediate write bypasses the scheduler: it runs as its own task, under a per-machine
lock that keeps immediate writes in arrival order, through the same `_run_command` as any
write (manual mode, ownership, `validate()` against the current configuration, `write_x`
through `_call`). `write_x` therefore goes through the worker thread like every driver
call: with an `async` callback it runs between the callback's awaits, with a blocking one
inside its next `fsm_sleep()` (D17's yield point), and with a blocking callback that does
not cooperate only when that returns. It interrupts nothing. `ParamMeta.immediate` tells
UIs and the CLI.

## D23 — the reader is the unit of polling

One hardware call often yields several values. Polling was per parameter, so the only way to
publish them all was to assign `self.other = ...` inside another parameter's reader: when
that reader raised, `other` kept quality `ok` (and `unreliable()` stayed false), a bad value
for `other` marked the wrong parameter, and `other` had no poll interval.

So the runtime polls *readers* (`labfsm/readers.py`): a method, its outputs, its interval. A
`read_<name>` method is a reader with one output; `@reads(a, b, every=...)` declares one with
several. Readers are collected, and conflicts refused, when the class is defined. There is
one poll loop, and the interval and statistics live in `ReaderState`.

The outputs are checked one by one in the worker thread (or on the loop, for an `async`
reader with small values), then published in one event-loop step: rules run in another task,
so they see all of them or none.

Related machines must see the same. On the bus each parameter keeps its own message, but the
messages of one read are marked `ParamMsg.more`, all but the last, and a proxy holds them
until the last arrives. Without it, a parent on NATS saw a half-updated group on about every
other rule evaluation when one output was a 450 kB array (hardly ever with small values,
which arrive back to back). One combined message was rejected: values that fit on the bus one
by one may not fit together, an older proxy would skip it and resynchronise after every read,
and tools subscribed to a parameter's subject would lose it. A lost message is a sequence gap
as before, and the snapshot replaces whatever was held. An older proxy ignores the field and
applies the messages one by one. Two exceptions remain: values too large for the snapshot are
fetched one by one, and reads of different machines are independent.

## D24 — polling only in some states

`polled_in` on a reader (`Monitored`, a `Setting` read back, or `@reads`) names the states in
which it is polled. Returning early from the reader left the old value with quality `ok`, so
rules acted on it; raising made `unreliable()` true, so protective rules tripped.

Outside those states the quality is `inactive`: unknown to comparisons, not `unreliable()`.
Reusing `stale` was tried and rejected: it means that contact with the machine is lost, and one
word for both would hide a real loss behind a normal condition, for people and for alerts. The
price is a break on the bus: an older version refuses a message with a quality it does not know
and shows the machine as DEAD, so every process must be upgraded first.

The machine's state decides, not the timer: `MachineHost.sync_polling` runs after every
transition, at every scheduler step, before every rule evaluation and before a parameter is
updated. It marks the parameters inactive in the same event-loop step, so no rule of the machine
can see the new state with an old value. A read that spans a change of its gate is discarded, not
cancelled: cancelling an `async` reader half-way could leave a reply unread on the
instrument's connection.

A setting's value is what was asked for, not only what was read, so it is not marked: a
guard on a setpoint must work before the state in which it is read back.

## D25 — event arguments are declared by the callbacks

`send("start", run=42)` always worked, but nobody could know that `start` takes a `run`: the UI
had only buttons without arguments, and a missing argument was a `TypeError` raised half-way,
after `before_` and `on_exit_` callbacks had touched the hardware. A misspelled optional argument
was dropped silently.

The signatures of the callbacks already say what an event takes, so they are the declaration
(`labfsm/arguments.py`), with `Annotated[..., Arg(...)]` for what a signature cannot say. A
separate declaration on the transition (`idle.to(running, args=...)`) was rejected: it would
repeat the signature and drift from it. The arguments are collected when the class is defined,
as readers and rules are; their types are resolved at first use, because an annotation may name
something defined later in the module. `MachineMeta.event_args` tells UIs and the CLI.

The owner side checks them in `_run_command`, after ownership and before the library sees the
event, and before an interrupting event interrupts anything. What is *required* depends on the
source state, since each transition runs other callbacks; the published description, which is
per event, marks what is required from any of them. A callback that runs only for some active
children makes an argument known, not required. When the class cannot tell all the callbacks
(listeners, a model, `**kwargs`, `prepare_event`), unknown arguments pass.

Checking is strict by default, although it refuses calls that used to pass: an unknown argument
is nearly always a typo, and the sender should hear of it. Rules send no arguments, so a rule on
an event that needs one could never fire: the class is refused.
