# Troubleshooting

## `labfsm run` says "nothing to host"

`labfsm run FILE` found no machine to host:

- `FILE` has no `MACHINES` list and defines no `DistributedStateMachine` subclass with a
  `domain` (classes imported from another file don't count: list them in `MACHINES`);
- or, with a `deploy.yaml` and no `--domain`, its `domains` section maps no domain to this
  PC. The names are compared with the output of `hostname`, the fully qualified name, and
  `localhost`. Fix the mapping, or pass `--domain`.

A `--domain` that no machine of the file belongs to is a usage error (exit status 2):
`Invalid value: no machine in domain(s) ['NOPE']`. The same error names a domain that
`deploy.yaml` maps to this PC but that no machine of the file belongs to.
A `FILE` or `--config` that does not exist is a usage error too: `Invalid value for
'file': file 'nope.py' does not exist.`

## A `labfsm` command hangs, or "cannot reach the NATS server"

Client commands (`tree`, `send`, `get`, `watch`...) need the NATS server at `--bus` /
`LABFSM_BUS` (default `nats://127.0.0.1:4222`). If none answers there within 5 seconds,
they give up with `error: cannot reach the NATS server at URL` and exit status 1: start
`nats-server -js`, or point `LABFSM_BUS` at the right one. Client commands do not see
machines hosted with `labfsm run` without `--bus`: those run on an in-memory bus, inside
that process only.

`labfsm run --bus URL` does not give up: until the server answers it prints nothing (not
even `labfsm: hosting ...`) and keeps trying, and once connected it reconnects by itself
after an outage. A script using `Tree.connect(url)` also waits for the server, unless it
passes `initial_connect_timeout=` (seconds; then `start()` raises
`labfsm.errors.BusUnreachable`).

## A machine shows `DEAD`

Its domain's heartbeats stopped reaching the process you are looking from.

- Is its `labfsm run` process running? (`journalctl -u labfsm`, or the terminal it runs in.)
- Is it connected to the **same NATS server**? Compare `--bus` / `LABFSM_BUS` on both sides.
- Is the name right? `labfsm tree` lists everything announced on the bus; a typo in
  `Child("PSU::PowerSuply")` gives a child that is DEAD forever.
- A network cut: the two sides see each other as DEAD until it heals.

`DEAD` is decided independently by each process, so two views can disagree for a fraction of
a second.

## A machine stays `UNKNOWN`

It is alive (heartbeats arrive) but its snapshot could not be fetched. Check the logs of the
process hosting it for errors; with `--log-level DEBUG` the requesting side logs why the
snapshot failed.

## `TransitionNotAllowed` but the button was enabled

The state changed between the moment the page showed the button and the moment the command
arrived (another user, a rule). Commands are always validated by the machine itself.

## A rule never fires

- Is the machine in one of the transition's **source states**?
- Is the predicate **true**, or *unknown*? Rules do not fire on stale information: a related
  machine `UNKNOWN`, a parameter whose quality is `error`, `inactive` or `stale`. Check
  `labfsm get MACHINE` for the qualities.
- Is the related child **excluded**? Excluded children are ignored by rules (`is_()` is
  false for them).
- Did a **guard** (`cond=`) on the same transition refuse it?
- After a `RuleLoopError`, automatic transitions are paused until the next command: see the
  local expert view (**RULES HALTED**).

## A rule fires in a loop

`RuleLoopError: more than 32 automatic transitions for one trigger`. Two rules undo each
other — `a.to(b).when(p)` and `b.to(a).when(p)`. Add hysteresis (two thresholds) or fix the
predicate (a missing `~`).

## `TypeError` when defining a class with predicates

- `TypeError: A predicate has no truth value at class level` — you used `or`, `and` or
  `not`. Use `|`, `&`, `~`.
- `TypeError: unsupported operand type(s) for &: 'int' and ...` — parenthesise comparisons:
  `(chans.count("on") >= 3) & ok`.

## `InvalidDefinition` when defining a class

- *"an event cannot be called 'prepare'"* — python-statemachine 3 uses that name
  internally. Rename the event (`configure`, `setup`).
- *"the name is used by python-statemachine; rename it"* — a parameter or relationship
  shadows a library attribute (`events`, `states`, `send`, `model`...).
- *"read by both read_ab() and read_b()"* — a parameter has two readers: a `read_x()` and an
  `@reads`, or two `@reads`, maybe inherited. Keep one; `read_b = None` in a subclass removes
  an inherited reader.
- *"every= belongs to its reader"* — the parameter is read by an `@reads` method: give the
  period to the decorator (`@reads(a, b, every=1.0)`), not to the parameter.
- *"the name says it reads 'x', but its @reads does not"* — an `@reads` method is called
  `read_x`, `x` is a parameter, and it is not in the decorator's list. Rename the method.

## A parameter is never read

- Is there a `read_x()` for it, or an `@reads` method that names it? Readers are looked up
  when the class is defined: one that is only assigned to the instance (`self.read_x = ...`
  in `__init__`) is not polled.
- Does its reader have an interval? A `Setting` is read back only with `every=` (or by an
  `@reads` method), and `every=None` means never.
- Is it read only in some states (`polled_in`)? In the others its quality is `inactive`.

"*has no reader: it is not polled*", in reply to a change of the poll interval, means the
first.

## Commands time out (`CommandTimeout`)

The machine did not answer within `timeout` (5 s by default). Usually a callback is slow —
a blocking driver call, a long `sleep` — or the command waited in line behind a slow one.
The command still runs to its end; `abort` stops it. Pass `timeout=` for the occasional
slow command, or model long operations as
[transitional states](rules.md#transitional-states).

## `CommandInterrupted`

The command started, but its callbacks were cut short: a rule became enabled before it
reached its target state, an event marked `.interrupts()` arrived (the message names it and
its sender), or somebody sent `abort` ("aborted by ... before it ran" if it was still
waiting). The machine is in the state the message names; what the callbacks had already
done is not undone. See [Long commands and interruption](commands.md).

## A command was cut short by a rule

Rules interrupt commands by default. A rule that *completes* the command's work (a "done"
or "all on" rule) can end its callback before it has finished: give that rule
`.when(..., interrupt=False)`.

## "a blocking callback is still running in the worker thread"

A command was interrupted, but its blocking callback did not stop: it uses `time.sleep()`
or a long driver call. Until it returns, the machine's other blocking calls wait — including
the new state's callbacks (the hardware does not follow the state) and the readings. Wait
with `self.fsm_sleep()`, or check `self.fsm_interrupted` between steps
([details](commands.md#blocking-callbacks)).

## "still running 1 s after being interrupted"

An `async` callback did not stop when it was interrupted: it catches `CancelledError`
(a bare `except:` or `except BaseException:`) and carries on. Let `CancelledError`
propagate; use `finally:` for cleanup.

## `stop` waits for the running command

Only events marked `.interrupts()` interrupt a running command:
`stop = (ramping.to(off) | on.to(off)).interrupts()`. An interrupting event that is not
allowed in the current state also waits (and then runs first). And nothing interrupts a
rule-fired transition, a setting write or a control action.

## `NotOwner`

Someone else owns the machine or one of its ancestors: `labfsm tree` shows owners. Ask them,
wait for the lease to expire, or (as an expert, locally) force-take it. A coordinator gets
`NotOwner` from a child that somebody else took directly.

## A parameter shows quality `error` with "value too large"

The value does not fit in one bus message (1 MiB by default). Publish a summary and send the
data out of band — see [Parameters](parameters.md#large-values) and
[Integrating a DAQ](daq.md).

## The UI shows the page but values never appear

The browser's WebSocket to the runtime failed — the dot in the top-right corner turns red.
Check that the page is served by a running `labfsm run --ui` and that nothing (a proxy) blocks
WebSockets.

## `403 forbidden: cross-site request`

The UI refused a WebSocket or a post whose `Origin` is not the address the UI is served
at. If it came from a page you trust, the page is reached through another name: a reverse
proxy that rewrites `Host`, typically. Allow the public origin with
`--ui-origin https://lab.example.org`, or keep the `Host` header in the proxy. See
[Deployment](deployment.md#security).

## `403 forbidden: the local view only answers to 127.0.0.1 / localhost`

The local view was opened through a host name other than `127.0.0.1`, `localhost` or
`[::1]` — a name in `/etc/hosts`, say. Use one of those three (through an SSH tunnel from
another PC: `ssh -L 8081:127.0.0.1:8081 daq-pc`, then `http://localhost:8081/local`).

## `403 forbidden: missing or wrong CSRF token`

A post to the local view did not carry the token of its page: a page cached from before
the process restarted (reload it), or a script posting to `/local/action` (use
`labfsm` commands or the Python API instead).

## "event loop lag" warnings

With `--debug`, labfsm warns when its event loop is blocked for more than 100 ms. Something
blocking runs on the loop: a blocking call inside an `async def` callback (wrap it in
`await self.run_blocking(...)`), a slow guard, or very large parameter values.

## The local view is unreachable from another PC

By design: it listens on `127.0.0.1` only. Use an SSH tunnel:
`ssh -L 8081:127.0.0.1:8081 lab-pc`, then open <http://localhost:8081/local>.
