# Python API

Generated from the source. Everything most programs need is importable from `fsm`:

```python
from fsm import (
    DistributedStateMachine, State, instance,          # machines
    Child, Children, Peer,                             # relationships
    Monitored, Setting,                                # parameters
    predicate, when, interrupts,                       # rules
    Tree, MachineHandle, DomainRuntime,                # running
    DEAD, UNKNOWN,                                     # pseudo-states
    TransitionNotAllowed, NotOwner, CommandInterrupted, # errors...
)
```

## Machines

::: fsm.DistributedStateMachine
    options:
      members: [fsm_name, active_state_ids, state_name, run_blocking, fsm_sleep, fsm_interrupted, fsm_resume, fsm_shutdown, fsm_default_name]

::: fsm.instance

::: fsm.MachineSpec
    options:
      members: [full_name, domain_name]

::: fsm.when

::: fsm.interrupts

::: fsm._compat.WhenTransitionList
    options:
      members: [when, interrupts]

## Relationships

::: fsm.Child

::: fsm.Children
    options:
      members: [any, all, none, count, any_dead]

::: fsm.Peer

::: fsm.proxies.Relationship
    options:
      members: [is_, is_dead, params]

## Parameters

::: fsm.Monitored

::: fsm.Setting
    options:
      members: [validate]

::: fsm.params.Param
    options:
      inherited_members: true
      members: [above, below, between, equals, outside_limits, unreliable]

## Rules

::: fsm.rules.Predicate
    options:
      members: [evaluate, describe]

::: fsm.predicate

## Running machines

::: fsm.Tree
    options:
      members: [local, connect, start, close, get, names, machine, host, take, release, exclude, include, set_manual, kill, revive, disconnect, reconnect, settle]

::: fsm.MachineHandle
    options:
      inherited_members: true
      members: [state, is_, is_dead, params, owner, allowed_events, meta, manual, excluded_children, send, abort, control, wait_for, wait_param]

::: fsm.proxies.ParamView
    options:
      members: [value, quality, error, ts, limits, set]

::: fsm.proxies.ChildProxy
    options:
      inherited_members: true
      members: [state, is_, is_dead, params, excluded, send, abort]

::: fsm.proxies.ChildrenProxy
    options:
      members: [active, excluded, any, all, none, count, states, send]

::: fsm.DomainRuntime
    options:
      members: [start, stop, on_parameter_change, on_state_change, machine, host, domains]

::: fsm.ParameterChange

## Errors

::: fsm.errors
    options:
      show_root_heading: false
      members: [DistError, MachineDead, CommandTimeout, CommandInterrupted, CommandRejected, NotOwner, SettingRejected, RuleLoopError, RemoteError, PayloadTooLarge, UnknownMachine]

## Testing

::: fsm.sim.FakeInstrument

::: fsm.testing
    options:
      show_root_heading: false
      members: [tree, tree_factory]

## Exporters

::: fsm.exporters.InfluxLineExporter

::: fsm.exporters.PrometheusExporter

::: fsm.exporters.influx_line

## UI layouts

::: fsm.ui.panels
    options:
      show_root_heading: false
      members: [Row, Col, Big, Value, Input, Toggle, Select, Buttons, Trend, StateBadge, Diagram, Html]
