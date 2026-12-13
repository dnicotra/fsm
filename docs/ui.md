# Web UI

`statemachine-dist run FILE --ui [--ui-port 8080] [--local-port 8081] [--panels DIR]`
serves two views from the runtime process. The browser talks JSON over a WebSocket to the
server, which subscribes only to the machines the open page shows; it never talks to the
bus. Every write goes through the same proxy API as Python code (`send`, `set`), as the
operator named in the page header, so ownership applies.

## Overview — `/`

Bound to all interfaces (`--ui-host` to change). Shows `panels/overview.html` if the panels
directory has one; otherwise (and always at `/tree`) a generated list of every machine
known on the bus: state (colour-coded; `DEAD`/`UNKNOWN` greyed), owner, manual/excluded
flags, faults pinned at the top, and a live transition log. Clicking a machine opens its
panel; `/m/DOMAIN::Name` is a page per machine.

## Local expert view — `/local`

Served on a **separate listener bound to 127.0.0.1** (`--local-port`); the overview has no
route to it. Only the machines hosted by this process, with driver errors, the last reader
exceptions, poll timings, rule errors and the process log, plus expert actions: force a
state, force-take ownership, change a poll interval, reconnect a driver (calls the
machine's `reconnect()` method). All are logged.

## Customising panels — three levels

Each level overrides the previous one.

### 1. Generated (default)

Every machine gets a panel: state, one button per event allowed in the current state
(automatic `.when()` events excluded), each parameter as a widget chosen by type (value with
unit and limit colouring, number input with range validation for Settings, select for
Enum/Literal, toggle for bool), an in-browser mini trend and the state diagram with the
current state highlighted.

### 2. Per-machine layout

```python
from statemachine_dist.ui.panels import Big, Buttons, Input, Row, StateBadge, Trend

class PowerSupply(DistributedStateMachine, domain="PSU"):
    class Panel:
        title = "Bench PSU"
        layout = [
            Row(StateBadge(), Big("voltage"), Big("current")),
            Row(Input("v_set"), Buttons()),
            Trend("voltage", "current", span="10m"),
        ]
        hide = ["raw_status"]
```

Widgets: `Row`, `Col`, `Big`, `Value`, `Input`, `Toggle`, `Select`, `Buttons(only=[...])`,
`Trend`, `StateBadge`, `Diagram`, `Html(raw)`. The layout travels with the machine's
metadata, so a UI in another process renders it without importing your code.

### 3. Free HTML panels

Put `.html` files in `--panels DIR` (default: `panels/` next to the machine file). They are
hot-reloaded: save a file and open pages update.

```html
<sm-panel title="Cryo bench">
  <img src="/panels/setup.svg">
  <sm-value  at="120,80"  param="TEMP::Chiller.temp" format="%.2f"></sm-value>
  <sm-state  at="300,80"  machine="PSU::PowerSupply"></sm-state>
  <sm-input  at="300,120" param="PSU::PowerSupply.v_set"></sm-input>
  <sm-button machine="LAB::Measurement" event="start">Start</sm-button>
  <sm-trend  params="TEMP::Chiller.temp" span="30m"></sm-trend>
  <sm-include src="psu_row.html" machine="PSU::ps2"></sm-include>
</sm-panel>
```

| element | attributes |
|---|---|
| `sm-panel` | `title`; `for="D::Name"` makes the file replace that machine's panel |
| `sm-state` | `machine` |
| `sm-value` | `param`, `format` (`%.2f`, `%d`, `%e`, `%g`), `label` |
| `sm-input`, `sm-select`, `sm-toggle` | `param`, `label` |
| `sm-button` | `machine`, `event` (enabled only when the event is allowed) |
| `sm-buttons` | `machine`, `only="a,b"` |
| `sm-owner` | `machine` (owner, take/release) |
| `sm-trend` | `params="D::M.a,D::N.b"`, `span` (`30s`, `10m`, `1h`) |
| `sm-diagram` | `machine` |
| `sm-machine` | `machine` (its full level-1/2 panel) |
| `sm-include` | `src`; every other attribute `foo` replaces `$foo` in the included file |

`at="x,y"` positions any element absolutely inside its panel. Trends keep their history in
the browser only; nothing is stored on the server. Elements subscribe to what they display
and unsubscribe when removed.
