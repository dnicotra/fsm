# Spec reference

Everything a machine spec can contain, and every rule it is checked against.

- [Files and folders](#files-and-folders)
- [Top-level keys](#top-level-keys)
- [States](#states)
- [Transitions](#transitions)
- [Timers](#timers)
- [Actions on entry and exit](#actions-on-entry-and-exit)
- [Names](#names)
- [Reserved events](#reserved-events)
- [YAML details](#yaml-details)
- [A complete annotated spec](#a-complete-annotated-spec)
- [Validation](#validation)

## Files and folders

A **module** is a folder. Every `*.yaml` or `*.yml` file directly in it is one
spec, so a folder can keep older versions beside the current one, each naming
its own hooks file:

```text
machines/
  order/
    order.yaml            # version 4, hooks: hooks
    order.v3.yaml         # version 3, hooks: hooks_v3
    hooks.py
    hooks_v3.py
    order.schema.json
```

A machines directory is a folder of module folders. `fsm-server --machines
DIR` and `fsm-lint DIR` accept a spec file, a module folder, or a machines
directory. Folders starting with `.` or `_` are skipped. Installed Python
packages can also provide modules through the `fsm.machines` entry point
(see [Configuration](configuration.md#machines-from-installed-packages)).

## Top-level keys

```yaml
machine: order                      # required
version: 4                          # required
initial: open                       # required
states: { ... }                     # required, at least one state
hooks: hooks                        # optional
context_schema: order.schema.json   # optional
initial_context: { items: [] }      # optional, default {}
on_unhandled: reject                # optional, default reject
```

| Key | Type | Meaning |
| --- | --- | --- |
| `machine` | name | the machine type, used in URLs (`/machines/order/...`) |
| `version` | integer ≥ 1 | bump it whenever the spec, hooks or schema change |
| `initial` | state name | the top-level state a new instance starts in |
| `states` | mapping | the top-level states, in document order |
| `hooks` | Python identifier | module `<hooks>.py` next to the spec, holding the guards and actions |
| `context_schema` | relative path | a JSON Schema file inside the module folder; the context must match it after every step |
| `initial_context` | JSON object | the context of a new instance; keys given at creation override it |
| `on_unhandled` | `reject` or `ignore` | what to do with an event no transition takes (see below) |

### `on_unhandled`

When no active state handles an event, or every matching guard returns false:

- `reject` (default): the event's status is `rejected`, with reason
  `no_transition` (HTTP 409) or `guards_failed` (HTTP 422).
- `ignore`: the status is `ignored`, with the same reasons; the API answers
  200. Use it for machines fed by noisy sources, such as sensors that report
  whether or not anyone is listening.

Either way the event is not stored and changes nothing.

## States

`states` maps names to state definitions. The keys a state can have:

| Key | Type | Meaning |
| --- | --- | --- |
| `states` | mapping | child states; makes this a compound (or parallel) state |
| `initial` | child name | the child entered by default; required for compound states |
| `type` | `parallel` | every child is a region, all active at once |
| `final` | boolean | a final state |
| `on` | mapping | transitions, by event name |
| `after` | mapping | timers: delay → event name |
| `entry` | action name or list | actions run on entering the state |
| `exit` | action name or list | actions run on leaving the state |

The kind follows from the keys:

```yaml
states:
  idle: {}                         # atomic: no children

  running:                         # compound: children, and an initial child
    initial: warming_up
    states:
      warming_up: { ... }
      steady: { ... }

  busy:                            # parallel: every child is a region
    type: parallel
    states:
      motor:                       # each region is itself compound
        initial: stopped
        states: { stopped: { ... }, turning: { ... } }
      lamp:
        initial: dark
        states: { dark: { ... }, lit: { ... } }

  done:                            # final
    final: true
```

Rules: a compound state names an `initial` child that is one of its own
children; a parallel state has at least one region, names no `initial`, and
each region is a compound state; a final state has no children, transitions,
timers or `initial` (it may have `entry` and `exit` actions).

## Transitions

`on` maps an event name to one transition or a list of them. A transition has
three optional keys:

| Key | Type | Meaning |
| --- | --- | --- |
| `to` | state name | the target; omit it for a targetless transition |
| `guard` | guard name | taken only if this guard returns true |
| `actions` | action name or list | run when the transition is taken |

All of these are the same:

```yaml
on:
  approve: fulfilment
  approve: { to: fulfilment }
  approve: [{ to: fulfilment }]
```

The forms, from short to long:

```yaml
on:
  # a target only
  lock: locked

  # target, guard and actions
  submit: { to: submitted, guard: has_items, actions: [stamp_submitted] }

  # a single action needs no list
  paid: { to: settled, actions: record_payment }

  # targetless: run actions, stay in the same states, start or stop no timers
  set_setpoint: { actions: [store_setpoint] }

  # several candidates, tried in order; the first whose guard passes is taken
  code_entered:
    - { to: unlocked, guard: code_matches, actions: [reset_failures] }
    - { to: lockout, guard: last_attempt, actions: [count_failure] }
    - { actions: [count_failure, beep_error] }     # no guard: the fallback
```

A transition on a state applies to all its descendants. When several states
could handle an event, the deepest wins; see
[statechart semantics](statecharts.md#how-a-transition-is-chosen).

Targets are bare state names, which are unique in a machine, so a transition
can target any state, at any depth. A transition to a compound state enters
its `initial` child; to a parallel state, all its regions; to a state inside a
parallel region, that state plus the default state of every other region.

## Timers

```yaml
submitted:
  after: { 48h: expire }
  on:
    expire: expired
```

`after` maps a **delay** to the **event** the timer sends. A state may have
several:

```yaml
green:
  after: { 7s: min_green, 30s: next }
```

Delays are a number of seconds or a string of number-and-unit parts:

| Example | Seconds |
| --- | --- |
| `30`, `2.5` | 30, 2.5 |
| `500ms` | 0.5 |
| `10s`, `1.5s` | 10, 1.5 |
| `5m` | 300 |
| `48h` | 172 800 |
| `2d` | 172 800 |
| `1h30m`, `1m30s` | 5 400, 90 |

A delay must be positive; spaces inside it (`1h 30m`) are not allowed.

A timer starts each time its state is entered and is cancelled when the state
or any ancestor is exited, so re-entering a state (with a self-transition,
`reading: fresh`) restarts it. Its due time is the entering event's timestamp
plus the delay. The event it sends must be handled by the state or one of its
ancestors. Timer events are ordinary events: they can have guards, and a
timer event no transition accepts is dropped (`rejected` or `ignored`).

## Actions on entry and exit

```yaml
heating:
  entry: [heater_on]
  exit: [heater_off]      # runs on every way out: reading, timeout, turn_off...
```

`entry` and `exit` take one action name or a list. Exit actions are the place
for cleanup that must happen however a state is left: stop a motor, switch
off a heater.

## Names

| What | Pattern | Examples |
| --- | --- | --- |
| machine and state names | `^[A-Za-z_][A-Za-z0-9_-]*$` | `order`, `in_transit`, `garage-door` |
| hook names (guards, actions, the `hooks` module) | Python identifiers | `has_items`, `hooks_v3` |
| event names | any non-empty string | `submit`, `door.opened`, `done.state.fulfilment` |

State names have no dots, so `done.state.<name>` is never ambiguous, and are
unique across the whole machine, not just among siblings.

## Reserved events

| Event | Raised by | Meaning |
| --- | --- | --- |
| `done.state.<name>` | the engine | the compound or parallel state `<name>` completed ([details](statecharts.md#final-states-and-done-events)) |
| `fsm.start` | the runtime | the record that created an instance; entry actions of initial states see it |
| `fsm.migrate` | the runtime | the record that moved an instance to a new version |

Handle `done.state.<name>` like any event. Do not define transitions on
`fsm.start` or `fsm.migrate`.

## YAML details

- **YAML 1.2 booleans.** Only `true`, `True`, `TRUE`, `false`, `False` and `FALSE` are booleans.
  In YAML 1.1, and so in plain PyYAML, `on`, `off`, `yes` and `no` are
  booleans too, which would turn every `on:` key into `True`. Specs may use
  `on`, `off`, `yes` and `no` as keys and state names. Other YAML tools may
  still read them as booleans, so quote them if you share specs with such tools.
- **No duplicate keys.** Two `submit:` keys under one `on:` are an error, not
  a silent overwrite.
- **Order matters.** Document order decides which of two conflicting parallel
  transitions wins and the order transition actions run in.

## A complete annotated spec

```yaml
machine: order
version: 4
initial: open
context_schema: order.schema.json
hooks: hooks
on_unhandled: reject

states:
  open:                           # compound
    initial: draft
    on:
      cancel: { to: cancelled }   # applies to draft and submitted
    states:
      draft:
        on:
          submit: { to: submitted, guard: has_items, actions: [stamp_submitted] }
      submitted:
        after: { 48h: expire }    # durable timer, fires event 'expire'
        on:
          approve: { to: fulfilment }
          reject:  { to: rejected }
          expire:  { to: expired }

  fulfilment:                     # parallel: both regions run at once
    type: parallel
    on:
      done.state.fulfilment: { to: completed, actions: [notify_customer] }
    states:
      payment:
        initial: pending
        states:
          pending: { on: { paid: { to: settled } } }
          settled: { final: true }
      shipping:
        initial: packing
        states:
          packing:    { on: { shipped: { to: in_transit } } }
          in_transit: { on: { delivered: { to: delivered } } }
          delivered:  { final: true }

  completed: { final: true }
  rejected:  { final: true }
  cancelled: { final: true }
  expired:   { final: true }
```

## Validation

A module is checked when it is loaded (at startup, on `POST /admin/reload`, and
by `fsm-lint`). A module that fails is refused; versions already loaded keep
serving. Every problem is reported at once:

```console
$ fsm-lint machines/broken
error machines/broken/broken.yaml:
  - states.idle.inital: Extra inputs are not permitted
  - state 'running', event 'tick': guard 'is_ready' is not defined in the hooks module
  - state 'parked' is unreachable from the initial state
```

### Shape of the spec

| Rule | Message |
| --- | --- |
| only known keys | `states.a.inital: Extra inputs are not permitted` |
| required keys present | `initial: Field required` |
| version ≥ 1 | `version: Input should be greater than or equal to 1` |
| at least one state | `states: Dictionary should have at least 1 item` |
| valid names | `states.a.b.[key]: String should match pattern '^[A-Za-z_][A-Za-z0-9_-]*$'` |
| `type` is `parallel` | `states.a.type: Input should be 'parallel'` |
| `on_unhandled` | `on_unhandled: Input should be 'reject' or 'ignore'` |
| valid YAML, no duplicate keys | `invalid YAML: ... found duplicate key 'go'` |

### Files and hooks

| Rule | Message |
| --- | --- |
| hooks file exists | `hooks module hooks.py not found next to the spec` |
| hooks import cleanly | `hooks module hooks.py failed to import: SyntaxError: ...` |
| a named hook exists | `state 'draft', event 'submit': guard 'has_items' is not defined in the hooks module` |
| a spec without `hooks` names no hooks | `... guard 'has_items' needs a hooks module, and the spec names none` |
| the decorator matches the use | `... 'has_items' is decorated with @action; a guard needs @guard` |
| hooks are decorated | `... 'has_items' is not decorated; a guard needs @guard` |
| guards and actions take `(ctx, event)` | `... guard 'has_items' must accept (ctx, event)` |
| migrations take `(configuration, ctx)` | `migrate_from_3 must be a function accepting (configuration, ctx)` |
| the schema is inside the module folder | `context_schema '../x.json' must be inside the module folder` |
| the schema is JSON and a JSON Schema | `context_schema order.schema.json is not a valid JSON Schema: ...` |

### Structure

| Rule | Message |
| --- | --- |
| state names are unique | `state name 'x' is used more than once` |
| `initial` is a top-level state | `initial state 'x' is not a top-level state` |
| targets exist | `transition 'a' --go--> targets unknown state 'nowhere'` |
| compound states name an initial child | `compound state 'b' must name its initial child` |
| ...that is one of their children | `initial child 'c' of 'b' is not one of its children` |
| atomic states name no initial child | `atomic state 'a' cannot name an initial child` |
| parallel regions are compound | `region 'r1' of parallel state 'p' must be a compound state` |
| final states are leaves without transitions or timers | `final state 'f' cannot have outgoing transitions` |
| delays are valid and positive | `state 'a' timer: invalid duration 'soon'` |

### The machine as a whole

| Rule | Message |
| --- | --- |
| every state is reachable from the initial state (ignoring guards) | `state 'island' is unreachable from the initial state` |
| no dead ends: a non-final leaf always has some way out, on itself or an ancestor | `state 'b' is a dead end: it is not final, and no event leaves it` |
| every timer's event is handled by its state or an ancestor | `state 'a': timer 1s sends 'tock', which neither the state nor its ancestors handle` |
| `done.state.<name>` names a compound or parallel state | `state 'p' handles 'done.state.pp', but 'pp' is not a compound or parallel state` |
| migrations come from older versions | `migrate_from_3: migrations must start from an older version than 3` |
| the initial context matches the schema | `initial_context does not match context_schema: $: 'id' is a required property` |

### Loading into a running server

| Rule | Message |
| --- | --- |
| a loaded version never changes | `order v4 is already loaded from ... with different content; bump the version instead of changing it` |
| a version is defined once (`fsm-lint`) | `order v4 is also defined in machines/order/copy.yaml` |

The first rule exists because instances on a version replay its log with its
definition; changing the definition under them would change history. Change
the version number, then [migrate](runtime.md#versions-and-migrations) the
instances that should move.
