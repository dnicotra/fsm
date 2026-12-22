# Event arguments

An event can carry values that matter only once: a run number, a comment, how many pulses to
fire. Declare them as parameters of the callbacks the event runs:

```python
from typing import Annotated, Literal

from labfsm import Arg, DistributedStateMachine, State

class Digitizer(DistributedStateMachine, domain="DAQ", name="digitizer"):
    ready = State(initial=True)
    running = State()
    start = ready.to(running)
    stop = running.to(ready)

    def on_start(
        self,
        run: Annotated[int, Arg(range=(1, 99999), description="Run number")],
        mode: Literal["cosmics", "beam"],
        comment: str = "",
        zero_suppress: bool = True,
    ) -> None:
        ...
```

There is nothing else to write. The machine publishes what its events take, so that everyone
can send them, and refuses an event with wrong arguments before it starts:

=== "Web UI"

    ![The form of an event with arguments](../assets/screenshots/ui-event-form.png){ .screenshot width="640" }

=== "Python"

    ```python
    await daq.send("start", run=42, mode="beam")
    ```

=== "Command line"

    ```console
    $ labfsm get DAQ::digitizer
    DAQ::digitizer  ready
      events: start(run: int, mode: 'cosmics' | 'beam', comment: str = '', zero_suppress: bool = True)
    $ labfsm send DAQ::digitizer start run=42 mode=beam
    running
    $ labfsm send DAQ::digitizer start run=0 mode=beam
    error: ArgumentRejected: start: run: 0 is outside range [1, 99999]
    ```

!!! tip "Argument or `Setting`?"

    Use a [`Setting`](parameters.md) for a value that stays: it is always visible, is
    recorded by the exporters, and rules can use it. Use an argument for a value that belongs
    to one command.

## Declaring them

| in the signature | means |
|---|---|
| no default | **required**: the event is refused without it |
| a default | optional: the callback gets the default if it is left out |
| the annotation | the type, checked and converted as for a [parameter](parameters.md): `run: int` turns `"42"` into `42`, an `Enum` arrives as its member |
| `int \| None` | `None` is accepted too |
| `Literal[...]`, an `Enum` | the choices |
| `Annotated[int, Arg(range=..., unit=..., description=...)]` | the range accepted, and what UIs show |
| no annotation | any value, not checked |

Pydantic's own constraints work as well: `Annotated[str, Field(max_length=80)]`.

**Which callbacks count.** Every one that the event runs: guards and validators,
`before_`/`on_`/`after_<event>()`, `on_exit_<source>()`, `on_enter_<target>()`, and those given
with `cond=`, `on=` or a decorator. If several take the same argument, it is required if one of
them has no default for it, and that one's annotation is used. What python-statemachine fills in
itself (`event`, `source`, `target`, `state`, `machine`, `model`, `transition`, `event_data`...) is
not an argument.

Two things are refused when the class is defined:

- a `.when()` rule on an event that needs an argument: a rule sends none, so give it a default;
- an argument called `timeout`, `delay`, `send_id` or `internal`: `send()` has options with
  these names, so the callback would never get it.

## When they are checked

The machine checks the arguments after ownership, and before any guard or callback. A missing,
unknown or invalid argument raises **`ArgumentRejected`** at the sender, wherever it is, and
nothing has happened: the machine did not leave its state, no callback ran, and an
[interrupting event](commands.md#interrupting-events) did not interrupt anything. In a state
where the event is not allowed, the sender gets the usual `TransitionNotAllowed`.

Undeclared arguments are accepted if the class cannot tell what they are for: a callback takes
`**kwargs`, the class has a `prepare_event()`, or the machine has listeners or a model of
its own. With a `prepare_event()`, which can supply arguments itself, none is required either.

Only commands are checked: an event that a callback queues with `self.send("next", x=1)`, and a
machine used without a runtime, behave as in plain python-statemachine.

## In the web UI

- An event with a **required** argument has a button like `start…`: it opens a form.
- If all arguments are **optional**, the button sends the event at once with the defaults, and
  the `▾` next to it opens the form.

The field depends on the type: number, text, drop-down list, checkbox, or JSON for
lists and dicts. Fields marked `*` are required. Mistakes are reported next to the form, which
keeps what you typed. ++enter++ sends, ++escape++ closes. If the state changes meanwhile so that
the event is no longer allowed, **send** is greyed out until it is again.

In your own [HTML panels](panels.md#level-3-free-html-panels), `args` gives a button fixed
arguments. It asks only for the required ones that are missing:

```html
<sm-button machine="DAQ::digitizer" event="start" args='{"mode": "cosmics"}'>Cosmics</sm-button>
<sm-button machine="PULSER::p1" event="fire" args='{"pulses": 100}'>Fire 100</sm-button>
```
