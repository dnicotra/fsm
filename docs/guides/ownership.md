# Ownership and partitioning

When one person runs a bench, anybody may press any button. When a lab is shared — a
measurement running overnight, a colleague calibrating a channel, a script automating a
scan — you want to know who is in control of what. labfsm follows SMI++: users **take**
machines, ownership **flows down** the tree, and parts of the tree can be **excluded** or put
in **manual** mode.

## Taking and releasing

=== "Python"

    ```python
    async with Tree.connect("nats://lab-pc:4222", user="alice") as tree:
        await tree.take("LAB::Measurement")        # renewed while this tree is open
        lab = await tree.get("LAB::Measurement")
        await lab.send("configure")
        await tree.release("LAB::Measurement")
    ```

=== "Command line"

    ```console
    $ labfsm take LAB::Measurement --as alice          # 600 s lease, not renewed
    LAB::Measurement owned by alice for 600 s
    $ labfsm send LAB::Measurement configure --as alice
    ready
    $ labfsm release LAB::Measurement --as alice
    ```

=== "Web UI"

    Type your name in the **operator** field (top right), then press **take** next to the
    machine's owner. The local expert view also offers **force-take**.

The rules:

- An **unowned** machine accepts commands and setting writes from anyone.
- An **owned** machine accepts them only from its owner; anyone else gets `NotOwner`.
- Taking fails with `NotOwner` if somebody else already owns the machine — directly or
  through a parent — unless you **force** it (`force=True`, `labfsm take --force`, or the local
  view). Forced takes are logged.
- A lease is stored on the bus with a time-to-live. Python and the UI renew it while they
  run; if they crash, it **expires** (10 s by default) and the machine is free again.
  `labfsm take` writes a lease that is not renewed and lasts `--ttl` seconds.

## Ownership flows down

Owning a machine means owning its children (and their children...):

```console
$ labfsm take LAB::Measurement --as alice
$ labfsm tree
LAB::Measurement  ready  owner=alice
├─ PSU::PowerSupply  on  owner=alice
├─ TEMP::Chiller  stable  owner=alice
...
$ labfsm send PSU::PowerSupply switch_off --as bob
error: NotOwner: PSU::PowerSupply is owned by alice; bob may not send 'switch_off'
```

The coordinator itself keeps commanding its children: its commands carry its owner's
identity. If bob force-takes the power supply, the coordinator loses control of it — its
commands to the PSU now fail with `NotOwner` — until bob releases it.

Peers are not affected: a `Peer` is someone else's machine.

## Excluding a child

```console
$ labfsm exclude LAB::Measurement HV::ch01 --as alice
HV::ch01 excluded from LAB::Measurement
$ labfsm include LAB::Measurement HV::ch01 --as alice
```

or `await tree.exclude(parent, child)` / `tree.include(...)`. Excluding is a command to the
parent, so it obeys ownership: while alice owns `LAB::Measurement`, only she can exclude
its children (anyone else gets `NotOwner`). An excluded child:

- is **ignored by its parent's rules and aggregates**: `chans.all("on")` is computed over
  the other channels, and `psu.is_("fault")` is false for an excluded `psu`;
- receives **no commands** from its parent: `child.send(...)` is skipped (returns `None`)
  and `children.send(...)` leaves it out;
- **leaves its parent's ownership tree**: whoever owns the parent no longer owns it, so
  somebody else can take it.

Typical use: one channel misbehaves during a run — exclude it, let the run carry on, and
debug the channel separately. Exclusions are reset when the parent's process restarts.

## Manual mode

```console
$ labfsm manual HV::ch00 on --as alice
$ labfsm manual HV::ch00 off --as alice
```

or `await tree.set_manual("HV::ch00", True)`. Like excluding, it obeys ownership: the owner
of the machine (here alice, through the measurement) switches it. A machine in manual mode **ignores its parent's commands** — they are answered "ignored",
not refused, so the parent's sequence carries on — but still publishes its state, so the
parent's rules see it. Commands from users (subject to ownership) still work. Use it when an
expert drives a device by hand without taking it out of the tree.

| | parent's rules see it | parent's commands reach it | parent's owner owns it |
|---|---|---|---|
| normal | yes | yes | yes |
| excluded | no | no | no |
| manual | yes | no (ignored) | yes |

## Who is "the user"?

There is no authentication: a user is a name. In Python it is `Tree(user=...)`, on the
command line `--as` (or `LABFSM_USER`), in the UI the operator field. The default is
`user@hostname` for programs and `ui@<browser address>` for each browser, so two browsers
on different PCs are two users. Ownership prevents accidents, not malice — keep the bus on
a trusted network ([Deployment](deployment.md#security)).
