# Python API

Generated from the source. Everything most programs need is importable from `labfsm`:

```python
from labfsm import (
    DistributedStateMachine, State, instance,          # machines
    Child, Children, Peer,                             # relationships
    Monitored, Setting, reads,                         # parameters
    Arg,                                               # event arguments
    predicate, when, interrupts,                       # rules
    Tree, MachineHandle, DomainRuntime,                # running
    DEAD, UNKNOWN,                                     # pseudo-states
    TransitionNotAllowed, NotOwner, CommandInterrupted, # errors...
)
```

## Machines

::: labfsm.DistributedStateMachine
    options:
      members: [fsm_name, active_state_ids, state_name, run_blocking, fsm_sleep, fsm_interrupted, fsm_resume, fsm_shutdown, fsm_default_name]

::: labfsm.instance

::: labfsm.MachineSpec
    options:
      members: [full_name, domain_name]

::: labfsm.when

::: labfsm.interrupts

::: labfsm._compat.WhenTransitionList
    options:
      members: [when, interrupts]

## Relationships

::: labfsm.Child

::: labfsm.Children
    options:
      members: [any, all, none, count, any_dead]

::: labfsm.Peer

::: labfsm.proxies.Relationship
    options:
      members: [is_, is_dead, params]

## Parameters

::: labfsm.Monitored

::: labfsm.Setting
    options:
      members: [validate]

::: labfsm.reads

::: labfsm.params.Param
    options:
      inherited_members: true
      members: [above, below, between, equals, outside_limits, unreliable]

## Event arguments

::: labfsm.Arg

## Rules

::: labfsm.rules.Predicate
    options:
      members: [evaluate, describe]

::: labfsm.predicate

## Running machines

::: labfsm.Tree
    options:
      members: [local, connect, start, close, get, names, machine, host, take, release, exclude, include, set_manual, kill, revive, disconnect, reconnect, settle]

::: labfsm.MachineHandle
    options:
      inherited_members: true
      members: [state, is_, is_dead, params, owner, allowed_events, meta, manual, excluded_children, send, abort, control, wait_for, wait_param]

::: labfsm.proxies.ParamView
    options:
      members: [value, quality, error, ts, limits, set]

::: labfsm.proxies.ChildProxy
    options:
      inherited_members: true
      members: [state, is_, is_dead, params, excluded, send, abort]

::: labfsm.proxies.ChildrenProxy
    options:
      members: [active, excluded, any, all, none, count, states, send]

::: labfsm.DomainRuntime
    options:
      members: [start, stop, on_parameter_change, on_state_change, machine, host, domains]

::: labfsm.ParameterChange

::: labfsm.transport.make_transport

## Errors

::: labfsm.errors
    options:
      show_root_heading: false
      members: [DistError, MachineDead, CommandTimeout, CommandInterrupted, CommandRejected, NotOwner, ArgumentRejected, SettingRejected, RuleLoopError, RemoteError, PayloadTooLarge, UnknownMachine]

## Testing

::: labfsm.sim.FakeInstrument

::: labfsm.testing
    options:
      show_root_heading: false
      members: [tree, tree_factory]

## Exporters

::: labfsm.exporters.InfluxLineExporter

::: labfsm.exporters.PrometheusExporter

::: labfsm.exporters.influx_line

## UI layouts

::: labfsm.ui.panels
    options:
      show_root_heading: false
      members: [Row, Col, Big, Value, Input, Toggle, Select, Buttons, Trend, StateBadge, Diagram, Html]
