# Panels and synoptics

`labfsm run FILE --ui` serves a web UI from the runtime process. Out of the box, every machine
gets a usable panel. When you want more, there are two more levels — each overrides the
one before:

1. **Generated** — automatic, from the class.
2. **Per-machine layout** — a `Panel` class next to the machine, in Python.
3. **Free HTML panels** — your own pages with `<sm-*>` elements, hot-reloaded.

```console
$ labfsm run lab.py --ui                     # overview on :8080, local view on 127.0.0.1:8081
$ labfsm run lab.py --ui --ui-port 9000 --local-port 9001 --panels ./panels
```

The browser talks to the runtime over a WebSocket and never to the bus; each page subscribes
only to the machines it shows. Every action goes through the same API as Python code, as the
operator named in the page header, so [ownership](ownership.md) applies.

## Level 1: generated panels

![A generated panel](../assets/screenshots/ui-generated-panel.png){ .screenshot width="560" }

Every machine gets:

- its **state**, colour-coded (DEAD and UNKNOWN greyed out);
- one **button per event allowed** in the current state — automatic (`.when()`) events are
  left out — updated the moment the state changes. An event that takes
  [arguments](arguments.md#in-the-web-ui) gets a form;
- each **parameter** as a widget chosen by its type:

    | parameter | widget |
    |---|---|
    | `Monitored` | value with unit; red outside `limits` or on error, grey when stale or not polled in this state |
    | `Setting(float)`, `Setting(int)` | number input, checked against `range` before it is sent |
    | `Setting(Enum)`, `Setting(Literal[...])` | drop-down list |
    | `Setting(bool)` | checkbox |
    | `Setting(str)` | text input |

- a **trend** of the numeric readings (kept in the browser only, from the moment the page
  opened);
- the **state diagram**, with the current state highlighted.

Open it at `/m/DOMAIN::name`, or click the machine in the tree at `/tree`.

## Level 2: a `Panel` layout in Python

Put a `Panel` class inside the machine to arrange the widgets yourself. From the example
lab's power supply:

```python
from labfsm.ui.panels import Big, Buttons, Input, Row, StateBadge, Trend

class PowerSupply(DistributedStateMachine, domain="PSU"):
    ...
    class Panel:
        title = "Bench PSU"
        layout = [
            Row(StateBadge(), Big("voltage"), Big("current")),
            Row(Input("v_set"), Buttons()),
            Trend("voltage", "current", span="2m"),
        ]
        hide = ["sim_load"]
```

![The PSU's Panel layout](../assets/screenshots/ui-panel-layout.png){ .screenshot width="560" }

| widget | shows |
|---|---|
| `Row(*w)`, `Col(*w)` | children side by side / stacked |
| `Big("p")`, `Value("p")` | a parameter, large / compact; `label=`, `format="%.2f"` |
| `Input("p")`, `Toggle("p")`, `Select("p")` | a setting |
| `Buttons(only=["a", "b"])` | buttons for the allowed events (or only these) |
| `Trend("p", "q", span="10m")` | a trend of one or more parameters |
| `StateBadge()`, `Diagram()` | the state, the diagram |
| `Html("<b>raw</b>")` | raw HTML; may contain `<sm-*>` elements, `$machine` is replaced |

The layout travels with the machine's description, so a UI running in another process
renders it without importing your code.

## Level 3: free HTML panels

For a synoptic — a drawing of your setup with live values on it — write HTML. Every `.html`
file in the panels directory (`--panels`, by default `panels/` next to the machine file) is
served at `/p/<name>`; `overview.html` becomes the home page.

![The lab's synoptic](../assets/screenshots/ui-synoptic.png){ .screenshot }

The example lab's `panels/overview.html`:

```html
--8<-- "examples/lab/panels/overview.html"
```

**Hot reload.** Save the file and every open page showing it reloads. Keep the panel open on
one screen and your editor on another.

### The elements

| element | attributes | shows |
|---|---|---|
| `<sm-panel>` | `title`; `for="D::name"` | a container; with `for`, the file replaces that machine's panel |
| `<sm-state>` | `machine` | the state, colour-coded |
| `<sm-value>` | `param="D::name.p"`, `format`, `label` | a value with unit, limit colouring, quality |
| `<sm-input>`, `<sm-select>`, `<sm-toggle>` | `param`, `label` | a setting, validated |
| `<sm-button>` | `machine`, `event`, `args='{"run": 1}'`; text content | a button, enabled only when the event is allowed; asks for the [arguments](arguments.md#in-the-web-ui) that `args` does not give |
| `<sm-buttons>` | `machine`, `only="a,b"` | the allowed events |
| `<sm-owner>` | `machine` | the owner, with take/release |
| `<sm-trend>` | `params="D::a.x,D::b.y"`, `span="30m"` | a trend |
| `<sm-diagram>` | `machine` | the state diagram |
| `<sm-machine>` | `machine` | the machine's whole level-1 or level-2 panel |
| `<sm-include>` | `src`, any other attribute | another panel file, with `$attr` replaced |

Any element takes `at="x,y"` to be placed at those pixel coordinates inside its container —
that is how values are put on top of a drawing.

### Reusable symbols

`<sm-include>` inserts another file, replacing `$name` with each attribute's value. The lab
draws its four HV channels with one row template:

```html title="panels/hv_row.html"
--8<-- "examples/lab/panels/hv_row.html"
```

```html
<sm-include src="hv_row.html" ch="HV::ch00"></sm-include>
<sm-include src="hv_row.html" ch="HV::ch01"></sm-include>
```

### Replacing one machine's panel

A file whose `<sm-panel>` has `for="DOMAIN::name"` replaces that machine's generated panel
everywhere (its page and the tree's detail pane):

```html title="panels/chiller.html"
--8<-- "examples/lab/panels/chiller.html"
```

Images and other files in the panels directory are served at `/panels/<file>`, as the
synoptic's `<img src="/panels/setup.svg">` shows.

## The local expert view

`/local`, served **only on `127.0.0.1`** (on `--local-port`; the overview has no route to
it), lists the machines hosted by this process with what an expert needs when something is
wrong, and actions that are deliberately not on the overview:

![The local expert view](../assets/screenshots/ui-local.png){ .screenshot }

- per parameter: value, quality, poll period, last poll duration, polls and errors, the last
  error message (parameters read by one `@reads` method share its period and counts);
- rule errors (including halted automatic transitions), the command running and the number
  waiting, owner, manual mode and exclusions;
- the machine's recent log;
- **force state** (bypasses transitions and guards), **force-take ownership**, **release**,
  **change a poll interval**, **reconnect driver** (calls the machine's `reconnect()`).

Every expert action is logged.

!!! note "Access control"

    The UI has no login. The overview listens on all interfaces (change with `--ui-host`);
    keep it on the lab network. The local view is only reachable from the PC itself — use an
    SSH tunnel (`ssh -L 8081:127.0.0.1:8081 daq-pc`) to reach it remotely.

    Pages from other sites open in the same browser cannot use either view: both refuse
    cross-site WebSockets and posts, and the local view also requires its own CSRF token
    and answers only to `127.0.0.1`/`localhost`. Behind a reverse proxy, allow the proxy's
    public origin with `--ui-origin` (see [Deployment](deployment.md#security)). With
    `--ui-read-only` the overview shows everything but refuses commands; its controls are
    greyed out and the header says READ-ONLY.
