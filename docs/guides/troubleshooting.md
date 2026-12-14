# Troubleshooting

## A machine shows `DEAD`

Its domain's heartbeats stopped reaching the process you are looking from.

- Is its `fsm run` process running? (`journalctl -u fsm`, or the terminal it runs in.)
- Is it connected to the **same NATS server**? Compare `--bus` / `FSM_BUS` on both sides.
- Is the name right? `fsm tree` lists everything announced on the bus; a typo in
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
  machine `UNKNOWN`, a parameter whose quality is `error` or `stale`. Check
  `fsm get MACHINE` for the qualities.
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

## Commands time out (`CommandTimeout`)

The machine did not answer within `timeout` (5 s by default). Usually a callback is slow —
a blocking driver call, a long `sleep`. The transition still completes. Pass `timeout=` for
the occasional slow command, or model long operations as
[transitional states](rules.md#transitional-states).

## `NotOwner`

Someone else owns the machine or one of its ancestors: `fsm tree` shows owners. Ask them,
wait for the lease to expire, or (as an expert, locally) force-take it. A coordinator gets
`NotOwner` from a child that somebody else took directly.

## A parameter shows quality `error` with "value too large"

The value does not fit in one bus message (1 MiB by default). Publish a summary and send the
data out of band — see [Parameters](parameters.md#large-values) and
[Integrating a DAQ](daq.md).

## The UI shows the page but values never appear

The browser's WebSocket to the runtime failed — the dot in the top-right corner turns red.
Check that the page is served by a running `fsm run --ui` and that nothing (a proxy) blocks
WebSockets.

## "event loop lag" warnings

With `--debug`, fsm warns when its event loop is blocked for more than 100 ms. Something
blocking runs on the loop: a blocking call inside an `async def` callback (wrap it in
`await self.run_blocking(...)`), a slow guard, or very large parameter values.

## The local view is unreachable from another PC

By design: it listens on `127.0.0.1` only. Use an SSH tunnel:
`ssh -L 8081:127.0.0.1:8081 lab-pc`, then open <http://localhost:8081/local>.
