# A heater

The smallest complete machine: three states, a temperature that is polled, a target that is
validated, and a rule that trips the heater when it overheats.
[`examples/hello/heater.py`](https://github.com/dnicotra/labfsm/blob/main/examples/hello/heater.py)

**Shows:** `DistributedStateMachine`, `Monitored`, `Setting` with a range, `.when()`,
`Tree.local`, handles (`send`, `params`, `wait_for`, `wait_param`), a simulator driven by
a `sim_*` setting, and [tests](https://github.com/dnicotra/labfsm/blob/main/examples/hello/test_heater.py).

```mermaid
stateDiagram-v2
    direction LR
    [*] --> off
    off --> heating : switch_on
    heating --> off : switch_off
    heating --> overheated : overheat (when temperature > 75)
    overheated --> off : reset
```

## Run it

```console
$ python examples/hello/heater.py
state: off | events allowed: ['switch_on']
switch_on -> heating
temperature 50.4 °C
rejected: target: 90.0 is outside range [20, 70]
simulating a stuck relay...
state: overheated at 88.9 °C
reset -> off
$ labfsm run examples/hello/heater.py --ui
$ pytest examples/hello
```

## The code

```python
--8<-- "examples/hello/heater.py"
```

The [first tutorial step](../getting-started/first-machine.md) explains it line by line.

## Things to try

- Lower the trip threshold to 60 °C and set the target to 65: what happens, and why does
  the `range` of `target` matter?
- Add `cooling = overheated.to(off).when(temperature.below(40))` and remove `reset`.
- Add a `power` parameter (`Monitored(float, unit="W")`) computed from the temperature.
