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
