# Concepts

## Machines and domains

```python
class PowerSupply(DistributedStateMachine, domain="PSU"):
    ...
```

`domain=` registers the machine in a domain. A domain is the unit of deployment: a
process hosts one or more domains, and each domain publishes a heartbeat. The full name of
a machine is `"DOMAIN::Name"`, by default `"PSU::PowerSupply"`. Use `name=` for another
default, and `instance(cls, name=..., **kwargs)` to host several instances of a class:

```python
MACHINES = [Measurement, PowerSupply,
            *[instance(HVChannel, name=f"ch{i:02d}", channel=i) for i in range(16)]]
```

Without a runtime, a `DistributedStateMachine` is exactly a python-statemachine
`StateMachine`. Hosted by a runtime it also publishes its state and parameters, serves
commands from other processes, polls its readers and evaluates its rules.

!!! note
    python-statemachine 3.x reserves the name `prepare`; an event cannot be called that.

## Relationships

```python
class Measurement(DistributedStateMachine, domain="LAB"):
    psu     = Child("PSU::PowerSupply")
    chans   = Children("HV::ch{00..15}")       # brace expansion, also {a,b,c}
    chiller = Peer("TEMP::Chiller")            # read-only view
```

On an instance these are proxies:

| | `Child` | `Children` | `Peer` |
|---|---|---|---|
| `.state`, `.is_(*states)`, `.is_dead()` | ✓ | per member | ✓ |
| `.params.x.value / .quality` | ✓ | per member | ✓ |
| `await .send(event, **kw, timeout=5)` | ✓ | concurrent, `ExceptionGroup` on failures | — |
| `await .params.x.set(v)` | ✓ | per member | — |
| `.any() .all() .none() .count()`, iteration, `["ch03"]`, `.excluded` | — | ✓ | — |

`.state` is the state name, or the pseudo-states `DEAD` (the domain stopped sending
heartbeats) and `UNKNOWN` (no trusted information yet). `send` raises the library's
`TransitionNotAllowed` when the owner side rejects the event, `MachineDead`,
`CommandTimeout` or `NotOwner`.

## Rules: `.when()`

```python
trip     = on.to(fault).when(current.above(2.0))
to_error = (ready.to(error) | running.to(error)).when(
    psu.is_("fault") | chiller.is_dead() | chans.any("tripped")
)
start    = ready.to(running, cond=chiller.is_("stable"))     # predicates are guards too
```

`.when(predicate)` makes a transition **automatic**: it fires whenever the predicate holds
while the machine is in one of the transition's source states. Rules are re-evaluated
after any change of a related machine's state or parameters, of the machine's own
parameters, and after every local transition. They are checked in declaration order, one
firing per cycle, then re-evaluated. More than 32 automatic transitions for one trigger is a
loop: it is logged, the machine stays where it is and automatic transitions pause until the
next command (`RuleLoopError`).

Predicates: `rel.is_(*states)`, `rel.is_dead()`, `children.any/all/none(*states)`,
`children.count(*states) >= n`, `param.above(x) / below(x) / between(a, b) / equals(x) /
outside_limits()` (own parameters by name, related ones as `rel.params.x`), and
`predicate(fn, label, uses=[...])` for anything else. Compose with `|`, `&`, `~`.

**No rule fires on stale information.** Predicates use three-valued logic: an `UNKNOWN`
machine, or a parameter whose quality is not `ok`, makes an atom *unknown*, and `~unknown`
is unknown too. A rule fires (and a guard passes) only on a definite *true*.

The function form `when(transitions, predicate)` is available where the method form is not
(transitions inside `State.Compound` bodies).

## Parameters

```python
voltage = Monitored(float, unit="V", every=1.0, deadband=0.01, limits=(0, 30))
v_set   = Setting(float, unit="V", range=(0, 30), allowed_in=["off", "on"], default=0.0)
mode    = Setting(Mode)                  # an Enum or Literal: the UI shows a select
```

- A `Monitored` named `x` is read by `read_x()` every `every` seconds and published when it
  changes (by more than `deadband`). If the reader raises, the quality becomes `error` and
  the message is kept for the local view. `every=None` means "computed": assign
  `self.x = value` in your code.
- A `Setting` named `x` is written through `write_x(value)` after owner-side validation
  (type, `range`, Enum/Literal choices, `allowed_in` states). `SettingRejected` otherwise.
- On an instance, `self.x` is the current value.

Synchronous readers, writers and action callbacks run in the machine's own worker thread;
`await self.run_blocking(fn, *args)` does the same from async code.

### Large values

Any type pydantic can validate works, including `list[list[float]]`, dicts and pydantic
models; a reader may return a numpy array for a `list[...]` type. But parameters are meant
for a machine's *key* values; bulk data (images, waveforms) should travel out of band, with
a small parameter pointing at it (a file name, a frame number). The limits:

- **Size**: a value must fit in one bus message — NATS's `max_payload`, 1 MiB by default.
  The in-memory bus applies the same limit (`Tree.local(..., max_payload=...)` to mirror a
  server configured otherwise), so the problem shows up in local tests. A value too large
  is not published: the parameter gets quality `error` with the reason, logged once, while
  the machine keeps the value locally and keeps working. Commands too large raise
  `PayloadTooLarge` at the caller.
- **Snapshots always fit**: values that do not fit in one snapshot are fetched separately,
  so a machine with large parameters never looks DEAD.
- **Event loop**: values above 64 KB are validated, encoded and compared in the machine's
  worker thread, in chunks, and are then kept encoded (`self.frame` decodes on each
  access). Returning a numpy array from the reader is cheapest. Rules should test summary
  parameters, not large values.

## Liveness and resynchronisation

Every runtime publishes a heartbeat per domain every `hb_interval` (1 s). A proxy marks a
machine `DEAD` after `3 × hb_interval` without one, or when a command or snapshot finds
nobody listening; its parameters become `stale`. Before trusting published deltas — at
start, after a reconnection, after a sequence gap or when the publishing process restarted
— a proxy fetches a snapshot; until it arrives the machine is `UNKNOWN`. After a resync the
rules of every machine that depends on it are re-evaluated.

Commands to one machine are processed strictly in order. A command's timeout does not mark
the machine dead (it may just be slow).

## Ownership and partitioning

```python
await tree.take("LAB::Measurement")      # lease in the KV store, renewed while you run
await tree.release("LAB::Measurement")
await tree.exclude("LAB::Measurement", "HV::ch07")
await tree.set_manual("PSU::PowerSupply", True)
```

- A lease expires by itself if its holder crashes.
- Ownership propagates down `Child` links: owning the coordinator means owning its
  children. Commands and Setting writes from anyone else get `NotOwner`; an unowned machine
  accepts anyone.
- An **excluded** child is ignored by its parent's rules and `Children` aggregates, receives
  no commands from it and leaves its ownership tree (someone else can take it).
- In **manual** mode a machine ignores its parent's commands but still publishes its state.
- The local UI can force-take ownership (logged).
