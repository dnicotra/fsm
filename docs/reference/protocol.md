# Wire protocol

You never need this to use labfsm. It documents what travels on the bus, for debugging with
NATS tools and for integrating other software. The subjects are internal and may change
between versions.

## Subjects

| subject | kind | payload |
|---|---|---|
| `fsm.<domain>._hb` | publish, every `hb_interval` | `Heartbeat` |
| `fsm.<domain>.<name>.state` | publish, on change | `StateMsg` |
| `fsm.<domain>.<name>.param.<param>` | publish, on change | `ParamMsg` |
| `fsm.<domain>._rpc.<name>.cmd` | request/reply | `CommandMsg` → `CommandReply` |
| `fsm.<domain>._rpc.<name>.snapshot` | request/reply | `SnapshotRequest` → `SnapshotReply` |
| `fsm.<domain>._rpc.<name>.param` | request/reply | `ParamRequest` → `ParamReply` |
| KV bucket `fsm_owners`: `owner.<domain>.<name>` | JetStream KV | `Lease` (with an expiry) |
| KV bucket `fsm_owners`: `parent.<domain>.<name>` | JetStream KV | `ParentLink` |

Payloads are [msgpack](https://msgpack.org/)-encoded pydantic models defined in
`labfsm.messages`. Watch a lab with the [`nats` CLI](https://github.com/nats-io/natscli):

```console
$ nats sub 'fsm.>' --raw | head
```

Request subjects live under `_rpc` so that a subscription to a machine's publications
(`fsm.<domain>.<name>.>`) never counts as a responder: a request to a dead machine fails
at once with "no responders" instead of timing out.

## Messages

`StateMsg`
:   `machine`, `state` (comma-joined active state ids), `seq`, `ts`, `owner`, `excluded`,
    `manual`, `allowed_events`, and the last transition: `event`, `source`, `sender`; plus
    the runtime's `epoch`.

`ParamMsg`
:   `machine`, `param`, `packed` (the value, msgpack-encoded), `seq`, `ts`, `quality`
    (`ok`, `error`, or `inactive`: not polled in the machine's state), `error`, `epoch`, `more`. The parameters updated by one
    `@reads` method are published one message each, with consecutive `seq`; `more` is true
    on all but the last, and a proxy applies them together when the last arrives.

`CommandMsg`
:   `machine`, `kind` (`event`, `set`, `control`), `event`, `kwargs`, `sender`,
    `owner_token`, `from_parent`, `id`. The reply has `ok`, `new_state`, `error_type`
    (`CommandInterrupted`, `ArgumentRejected`...), `error_msg`, `failed_event` (an event
    queued by a callback, if it is the one that failed), `result`, `ignored`, and
    `interrupted` (a rule cut the callbacks short after the transition happened).
    Control actions: `exclude`, `include`, `manual`, `abort`, and in the local view
    `force_state`, `set_poll`, `reconnect`.

`SnapshotReply`
:   the full state: `state`, every parameter (`ParamValue`: `packed`, `quality`, `ts`,
    `error`, `omitted`), `seq`, `epoch`, owner, flags, and the machine's static description
    (`MachineMeta`: states, transitions, events and their arguments (`event_args`), automatic and interrupting events,
    children, peers, parameter metadata, panel layout).

`Heartbeat`
:   `domain`, `machines` (the names it hosts), `interval`, `epoch`, `host`.

## Sequence numbers, epochs and resynchronisation

Each hosted machine numbers its publications (state and parameters share one counter).
Each runtime picks a random **epoch** when it starts. A proxy:

1. on start-up, after a reconnection, a sequence gap, or a new epoch (the process
   restarted), sets the machine to `UNKNOWN` and requests a **snapshot**, buffering
   publications meanwhile;
2. applies the snapshot, then the buffered publications whose sequence number is higher;
3. afterwards accepts only the next sequence number; anything older is a duplicate and is
   dropped, anything further ahead triggers another snapshot.

Snapshots are fitted under the bus's message size limit: parameter values that do not fit
are marked `omitted` and fetched one by one with `param` requests, so the state itself can
always be synchronised. Values fetched this way arrive one after the other, even those of
one read.

## Liveness

A proxy marks a machine `DEAD` when no heartbeat of its domain arrived for 3 × the
heartbeat interval announced in the heartbeats, when its domain's heartbeat no longer lists
it, or when a command or snapshot request finds no responder. A heartbeat from a DEAD
machine's domain makes it `UNKNOWN` and triggers a snapshot.

## Commands and ownership

Commands to one machine run one at a time in arrival order; interrupting events and
`abort` go first and may interrupt the running command, and rule cascades run before the
next command (decision D17). Before running one, the owner side checks the **effective owner**: the
machine's own lease, else (walking up `parent.*` links that are not excluded) its parent's.
The command passes if there is no owner or `owner_token` equals it. A command from a parent
carries the parent's effective owner as its token.

## Size limit

Every message must fit in the NATS server's `max_payload` (1 MiB by default); the in-memory
bus enforces the same limit. Larger messages raise `PayloadTooLarge`; a parameter value too
large is published as quality `error` instead.
