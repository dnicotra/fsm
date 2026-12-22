# 4. Operating the lab

With machines running, people need to see and drive them. This page tours the web UI, the
command line, and how several people share a lab without stepping on each other. We use the
example lab:

```console
$ labfsm run examples/lab/lab.py --ui
```

## The web UI

`--ui` serves two views from the runtime process.

### The overview — <http://localhost:8080/>

For everybody, on every network interface. If the panels directory has an `overview.html`,
that is the home page — the lab ships a synoptic drawn over an SVG of the setup:

![The synoptic](../assets/screenshots/ui-synoptic.png){ .screenshot }

`/tree` always shows the generated list of **every machine known on the bus**, wherever it
runs: state (colour-coded, `DEAD` greyed out, faults pinned at the top), owner, flags, and a
live log of transitions. Click a machine to open its panel next to the list:

![The tree with a machine panel](../assets/screenshots/ui-tree.png){ .screenshot }

Every button the UI shows is an event allowed in the current state, and it disappears as
soon as the state changes. Red buttons are interrupting events (a `stop` that does not wait
for a running command); **abort** interrupts whatever command the machine is running. Writes go through exactly the same path as Python code and the
command line, as the operator named in the top-right corner — so ownership applies.

### The local expert view — <http://127.0.0.1:8081/local>

Only on the PC that hosts the machines (it listens on `127.0.0.1` only), and only for those
machines. It shows what you need when something is wrong — driver errors, the last reader
exceptions, poll timings, the process log — and offers expert actions: **force a state**,
**force-take ownership**, **change a poll interval** (that of the
reader, so of every parameter it reads), **reconnect a driver**. All of them are logged.

![The local expert view](../assets/screenshots/ui-local.png){ .screenshot }

How to change what the panels look like is in [Panels and synoptics](../guides/panels.md).

## The command line

Everything the UI can do, from a terminal or a script. Point it at the bus once:

```console
$ export LABFSM_BUS=nats://127.0.0.1:4222
```

| to... | run |
|---|---|
| see the whole tree | `labfsm tree` |
| see one machine, or one value | `labfsm get PSU::PowerSupply`, `labfsm get PSU::PowerSupply.current` |
| send an event (with [arguments](../guides/arguments.md)) | `labfsm send LAB::Measurement configure`, `labfsm send DAQ::x start run=42` |
| interrupt a running command | `labfsm abort LAB::Measurement` |
| change a setting | `labfsm set PSU::PowerSupply.v_set 12` |
| follow what happens | `labfsm watch`, `labfsm watch 'HV::*'` |
| take, release a machine | `labfsm take LAB::Measurement --as alice`, `labfsm release ...` |
| take a child out of its parent's control | `labfsm exclude LAB::Measurement HV::ch01` |
| stop a machine obeying its parent | `labfsm manual HV::ch00 on` |
| put it back | `labfsm include LAB::Measurement HV::ch01`, `labfsm manual HV::ch00 off` |
| draw the machines | `labfsm diagram examples/lab/lab.py -o lab.svg` |

Refused operations exit with status 1 and say why — the same exception types Python code
gets:

```console
$ labfsm set PSU::PowerSupply.v_set 99
error: SettingRejected: v_set: 99.0 is outside range [0, 30]
$ labfsm send LAB::Measurement recover
error: TransitionNotAllowed: Can't Recover when in Ready.
```

The [command-line reference](../reference/cli.md) lists every option.

## Sharing the lab: ownership

When several people use one setup, you don't want someone else's script switching off your
power supply mid-run. labfsm borrows SMI++'s answer: **ownership**.

```console
$ labfsm take LAB::Measurement --as alice
LAB::Measurement owned by alice for 600 s
$ labfsm tree
LAB::Measurement  ready  owner=alice
├─ PSU::PowerSupply  on  owner=alice
├─ TEMP::Chiller  stable  owner=alice
...
$ labfsm send PSU::PowerSupply switch_off --as bob
error: NotOwner: PSU::PowerSupply is owned by alice; bob may not send 'switch_off'
```

- Taking a machine takes its **children** too: alice owns the PSU because she owns the
  measurement that coordinates it. The coordinator itself can still command its children —
  it acts on her behalf.
- Anyone may command an **unowned** machine.
- A lease taken from Python or the UI is renewed while that program runs, and expires by
  itself if it crashes. One taken with `labfsm take` lasts `--ttl` seconds (10 minutes by
  default) unless released.

```python
async with Tree.connect("nats://127.0.0.1:4222", user="alice") as tree:
    await tree.take("LAB::Measurement")      # renewed until the tree closes
    ...
```

Two more tools partition the tree. Both obey ownership: on an owned machine, only its owner
can use them.

`exclude`
:   The parent stops counting the child in its rules and aggregates, stops sending it
    commands, and no longer passes its ownership down. Use it to run a sub-system on its
    own — calibrate one channel while the rest of the crate carries on.

`manual`
:   The machine ignores its parent's commands (they are answered "ignored", not refused)
    but keeps publishing its state, so the parent's rules still see it.

The [ownership guide](../guides/ownership.md) covers the details.

## Where next

You have seen the whole of labfsm. From here:

- [Concepts](../concepts.md) explains how it works underneath.
- The [guides](../guides/index.md) go deeper: wrapping real instruments, rules, parameters,
  panels, DAQ integration, testing, deployment.
- The [examples](../examples/index.md) are complete programs to start from.
