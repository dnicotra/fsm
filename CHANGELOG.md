# Changelog

## Unreleased

### Phase 0 — groundwork
- Project replaced: the repository now hosts `statemachine-dist` (the earlier `fsm-server`
  code remains in git history).
- Notes on python-statemachine 3.x (`docs/notes/statemachine-api.md`) and design decisions
  (`docs/notes/decisions.md`).
- Transport protocol, in-memory transport and a transport conformance suite.
- `DistributedStateMachine` behaves exactly like `StateMachine` when not hosted (parity tests
  ported from the library's examples).
- CI: ruff, mypy `--strict`, pytest.

### Phase 1 — core in-process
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
