# python-statemachine API notes

Investigated against **python-statemachine 3.2.2** (the current release; the spec was
written against 2.x, see `decisions.md` D1). These notes record what `labfsm`
relies on and how each piece is integrated.

## Classes and the metaclass

- `StateMachine` is a subclass of `StateChart` with stricter defaults:
  `allow_event_without_transition=False` (unknown/disallowed events raise
  `TransitionNotAllowed`), `catch_errors_as_events=False` (callback exceptions propagate),
  `atomic_configuration_update=True`.
- `StateMachineMetaclass.__init__(cls, name, bases, attrs)` builds the class: it registers
  states, turns every class attribute that is a `Transition`/`TransitionList` into an
  `Event` whose id is the attribute name, validates the graph and resolves nothing yet.
  It does **not** accept class keywords, so a subclass metaclass must strip them
  (`domain=`, `name=`) before calling it; `__init_subclass__` receives them.
- After class creation `cls.name` is the class name and `cls.id` its lower-case form,
  so a machine's distributed name cannot live in `cls.name`: we use `cls.fsm_name`.
- `cls.states`, `cls.states_map`, `cls.initial_state`, `cls.final_states` and
  `cls.events`/`instance.events` are public.

## Transitions

- `State.to` / `State.from_` are properties returning builder objects; calling them
  returns a `TransitionList`. `TransitionList.__or__` always returns a plain
  `TransitionList`.
- `TransitionList` has decorator-style hooks (`cond`, `unless`, `before`, `on`, `after`,
  `validators`) but **no hook to attach metadata such as an automatic-fire predicate**.
- 3.x also supports *eventless* transitions (SCXML-style), but they are evaluated only
  inside a macrostep of the machine itself, so an external fact (a child changed state)
  would need a synthetic event to wake the machine, and they have no loop guard that can
  be tuned. They are not used for `.when()`.

### How `.when()` is integrated

There is no extension point that adds a method to the objects returned by `State.to`.
`labfsm._compat` therefore:

1. defines `DistState(State)` whose `to`/`from_` return `WhenTransitionList`, a
   `TransitionList` subclass with `.when(predicate, interrupt=...)` and `.interrupts()`,
   and an `__or__` that keeps the subclass *and its marks*: each `.when()` is stored as a
   part (its transitions, predicate and `interrupt` flag), and `|` concatenates the parts,
   so `a.to(x).when(p) | b.to(x).when(q)` becomes two rules. (The library's own `__or__`
   returns a fresh list: before this was handled, such a definition silently lost its
   rules);
2. gives the `DistributedStateMachine` metaclass a `__prepare__` returning a namespace
   that re-classes each plain `State` assigned in the class body to `DistState`
   (`state.__class__ = DistState`; `DistState` adds no fields, so the layout is identical).

Library code is untouched; only objects created in the user's own class body change type.
Nested states created inside `State.Compound` bodies are not seen by the namespace, so for
them use the function form `when(transition_list, predicate)`, which is always available.

## Callbacks, conditions and listeners

- Callbacks are resolved at **instance construction** (`_register_callbacks`) by name
  through `Listener.from_obj(obj)` which uses `dir(obj)` and `getattr`. Instance
  attributes therefore shadow class methods for resolution: this is how the runtime runs
  sync callbacks in a thread pool (it installs async wrappers as instance attributes before
  calling `StateMachine.__init__`).
- A `cond=` callable that is not a function must look like one: the library reads
  `__name__`, `__qualname__` and `__code__.co_varnames` (signature cache key) and uses
  `__signature__` if present. `_compat.FunctionLike` provides these for predicate objects.
  Arguments are injected by parameter name (`machine`, `event`, `source`, `target`,
  `model`, event kwargs...).
- Listeners (`listeners=[...]` or `sm.add_listener(obj)`) receive the same callbacks by
  name; `after_transition(event, source, target)` is called after every transition and is
  how the runtime learns about local transitions.

## Engines

- `StateChart._get_engine()` picks `AsyncEngine` if **any** resolved callback is a
  coroutine function, else `SyncEngine`.
- With the async engine, `sm.send(...)` returns a coroutine when a loop is running, and the
  initial state must be activated with `await sm.activate_initial_state()`.
- From sync code with no running loop, the async engine runs coroutines on a cached
  private loop (`run_async_from_sync`), so plain sync usage still works.

## Events queued by callbacks

- `self.send("next")` inside a callback only queues the event: the library processes it
  inside the outer `send()`, after the current transition is complete. If it fails, its
  exception comes out of the outer `send()`, although that event's transition happened.
- `prepare_event(event)` on a listener is called before the guards and callbacks of each
  event, queued ones included: this is how the runtime knows which one failed. It is not
  called for an event that no transition of the current state accepts; that one is
  named by `TransitionNotAllowed.event`, whose (private) `_sm` tells the machine's own
  refusal from that of another machine commanded by a callback (`_compat.refused_event`).

## Introspection used by the runtime and UI

- `sm.configuration` / `sm.configuration_values` (the `current_state` property is
  deprecated in 3.x).
- `sm.allowed_events` — events with a transition from the current configuration (guards
  not evaluated) — drives the UI buttons. `sm.enabled_events()` also evaluates guards, but
  with the async engine it runs the coroutine through `run_async_from_sync`, which cannot be
  used from a running loop; the runtime awaits `sm._engine.enabled_events()` instead
  (`_compat.enabled_event_ids`, a private API) to check a rule's guards before letting it
  interrupt a command.

## Cancelling a running event (interruptible commands)

The runtime interrupts a command by cancelling the asyncio task that awaits
`sm.send(...)` (decision D17). What the library does then, checked in 3.2:

- `AsyncEngine._run_processing_loop` catches `BaseException` (so `CancelledError`): it
  clears the internal queue, rejects the macrostep's caller, cancels the caller's future
  and re-raises. `processing_loop`'s `finally` releases the processing lock, so the next
  `send()` works normally.
- `microstep` restores the previous configuration on `Exception`, not on
  `CancelledError`: the configuration is whatever it was at the cancellation point.
- With `atomic_configuration_update = True` (the `StateMachine` default, so every
  `DistributedStateMachine`), the configuration switches from source to target in one
  assignment, after the transition's `on` callbacks and before the `enter` callbacks.
  `before_*`, `on_exit_*` and `on_*` callbacks therefore run in the source configuration,
  `on_enter_*` and `after_*` in the target one, and a cancelled transition is never half
  way. (With `atomic_configuration_update = False` states are removed and added one by one;
  the runtime restores the pre-command configuration if it finds it empty.)
- The transition's `after_transition` listener call is skipped when `after` callbacks are
  cut short; the runtime records the transition itself.
- `TransitionNotAllowed(event, configuration)` — rebuilt on the caller side from the remote
  reply with the event and a configuration containing the remote state.

## Event arguments

- The library passes a callback the event's `kwargs` that match its signature and silently
  drops the others; one that is missing is a `TypeError` from that callback, when the ones
  before it have already run. labfsm checks commands first (decision D25).
- `send()` keeps `delay`, `send_id` and `internal` for itself, and the names it injects
  overwrite an event argument of the same name.
- `_compat.event_callbacks` lists the callbacks of each event from the (private) `_specs` of
  transitions and states. `before_<event>`, `on_<event>` and `after_<event>` of a transition with
  several events are filtered by the event sent; `on_enter_`/`on_exit_` run for each state
  entered or left, so for the initial children of a compound target too.
- `prepare_event()` may return more arguments for the callbacks.

## Diagrams

- `format(machine_or_class, "mermaid" | "dot" | "md" | ...)` renders text diagrams;
  `"mermaid"` on an instance highlights the active state. SVG via `DotGraphMachine`
  requires Graphviz (`dot`) to be installed; the UI falls back to a small built-in SVG
  renderer when it is missing.
