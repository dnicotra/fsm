# Deployment

A deployment is: one NATS server, and one `labfsm run` process per group of domains, each on
the PC its instruments are attached to.

```mermaid
flowchart LR
    subgraph A ["pc-a (instruments)"]
        RA["labfsm run lab.py -d PSU -d TEMP"]
    end
    subgraph B ["pc-b (DAQ)"]
        RB["labfsm run lab.py -d DAQ"]
    end
    subgraph C ["pc-c (control room)"]
        RC["labfsm run lab.py -d LAB --ui"]
        N(("nats-server -js"))
    end
    RA <--> N
    RB <--> N
    RC <--> N
    U(["browsers, labfsm CLI, scripts"]) <--> N
    U -. "http :8080" .-> RC
```

## The NATS server

One [nats-server](https://docs.nats.io/running-a-nats-service/introduction) is enough for a
lab. Enable JetStream — it stores the ownership leases:

```text title="/etc/nats/labfsm.conf"
listen: 0.0.0.0:4222
jetstream {
  store_dir: /var/lib/nats
  max_memory_store: 64MB
  max_file_store: 1GB
}
# max_payload: 1MB    # the default; labfsm parameters must fit in one message
```

```console
$ nats-server -c /etc/nats/labfsm.conf
```

Any PC can host it; pick one that is always on. labfsm reconnects automatically if the server
restarts.

## Splitting the tree

Any split of domains over processes works, and the machine code does not change. Typically:

- one process per instrument PC, hosting the domains of the instruments plugged into it;
- coordinators wherever convenient — often with the UI, in the control room;
- machines that share a physical bus (one GPIB adapter, one RS-485 line) in the same
  process, so a lock can serialise them.

```console
pc-a$ labfsm run lab.py --bus nats://pc-c:4222 -d PSU -d TEMP
pc-b$ labfsm run lab.py --bus nats://pc-c:4222 -d DAQ
pc-c$ labfsm run lab.py --bus nats://pc-c:4222 -d LAB --ui
```

## deploy.yaml

Instead of repeating options, describe the deployment once and copy the same file to every
PC:

```yaml title="deploy.yaml"
bus: nats://pc-c:4222
hb_interval: 1.0

domains:                 # domain -> host name; `labfsm run` without --domain
  PSU: pc-a              # hosts the domains mapped to the PC it runs on
  TEMP: pc-a
  DAQ: pc-b
  LAB: pc-c

machines:                # constructor arguments, by full machine name
  PSU::PowerSupply:
    resource: TCPIP0::192.168.0.5::INSTR
  TEMP::Chiller:
    resource: ASRL/dev/ttyUSB0::INSTR
  HV::ch07:              # an instance not in MACHINES: give its class
    class: HVChannel
    channel: 7
```

```console
pc-a$ labfsm run lab.py --config deploy.yaml
pc-c$ labfsm run lab.py --config deploy.yaml --ui
```

The full format is in the [configuration reference](../reference/configuration.md).

## As a service

```ini title="/etc/systemd/system/labfsm.service"
[Unit]
Description=labfsm machines
After=network-online.target
Wants=network-online.target

[Service]
User=lab
WorkingDirectory=/opt/lab
ExecStart=/opt/lab/.venv/bin/labfsm run lab.py --config deploy.yaml --ui
Restart=always
RestartSec=2
# labfsm logs to stderr; journald keeps it
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

```console
$ sudo systemctl enable --now labfsm
$ journalctl -u labfsm -f
```

`Restart=always` matters: a restarted process comes back with fresh machines in their
initial states, and everybody resynchronises with it.

## What happens when things fail

| event | effect |
|---|---|
| a process crashes | its machines are `DEAD` everywhere after 3 heartbeats; rules like `chiller.is_dead()` fire; ownership leases held by UIs or scripts in it expire |
| it restarts | its machines start in the state `fsm_resume()` reads from the hardware, else in their initial state ([details](instruments.md#restarts-and-shutdown)); the others notice the new incarnation, fetch snapshots, re-evaluate rules |
| it is stopped (`systemctl stop`, Ctrl+C) | running commands are interrupted, then each machine's `fsm_shutdown()` leaves its hardware safe (if it has one) |
| a network cut | each side sees the other as `DEAD`; on reconnection the runtime announces itself again and everybody resynchronises |
| the NATS server restarts | every process sees everything `DEAD` for a moment, reconnects, and resynchronises |
| a driver call hangs | only that machine's worker thread is blocked; commands to it time out (`CommandTimeout`); `abort` and interrupting events still change its state, but its blocking calls wait for the hung one; the rest keeps running |
| a reader raises | the quality of every parameter it reads becomes `error`; comparisons on them are *unknown* to rules, `unreliable()` is true |

Write coordinators so they survive restarts: check a child's state before commanding it.

## Clocks

Ownership leases expire by wall-clock time, and parameter timestamps come from the PC that
read them. Keep the PCs synchronised with NTP (to well under a second).

## Logging and monitoring

- labfsm logs to stderr through Python's `logging` (`labfsm.*` loggers): every transition,
  command, rejection, DEAD/alive change and forced action, with the machine and the sender.
  `--log-level DEBUG` or `--debug` for more; `--debug` also warns when the event loop is
  blocked for more than 100 ms.
- `--prometheus 9108` serves `/metrics` for Prometheus; see [Exporting data](exporters.md).
- The local expert view (`/local` on `127.0.0.1`) shows each machine's recent log, poll
  timings and errors.

## Upgrading

Machines are defined by code, so an upgrade is: deploy the new code, restart the processes.
Restart children before parents if a parent relies on a new child state. Messages between
labfsm versions are not guaranteed to be compatible: upgrade every PC together.

## Security

labfsm guards against **accidents**, not against people who mean harm. There is no
authentication: anyone who can reach the bus or the overview can operate the lab, under any
user name they type. If that is not acceptable, put the lab on its own network (a VLAN, a
separate switch, a firewall that only lets the operators' PCs in): that is the protection
labfsm relies on.

Within the network, the guards are:

- **ownership**: whoever took a machine is the only one who can command it. Each browser
  starts under its own name, `ui@<its address>`, so a colleague's browser cannot operate
  what yours took unless they deliberately type your name;
- **a read-only overview**: `labfsm run ... --ui --ui-read-only` shows everything but refuses
  commands, setting writes and ownership changes, for a screen in the corridor or an
  office network. The local expert view on the PC itself is not affected;
- **the local expert view** only listens on `127.0.0.1`; reach it through an SSH tunnel;
- **the bus**: NATS URLs can carry TLS and credentials, `--bus tls://nats.lab:4222` and
  `--bus nats://fsm:secret@nats.lab:4222` (configure the server to match).

What the UI does protect against is **other web pages**. A browser on a lab PC also opens
sites from anywhere, and without protection such a page could send commands to
`ws://127.0.0.1:8081/ws` or post forms to the local view. Both views refuse requests whose
`Origin` is another site (HTTP 403, logged as "UI refused ..."); the local view also
answers only to `127.0.0.1`, `localhost` and `::1`, which defeats DNS rebinding, and
requires the CSRF token its own pages carry.

Behind a **reverse proxy** (TLS, a nicer name) that rewrites the `Host` header, the
browser's `Origin` (`https://lab.example.org`) no longer matches what labfsm sees. Allow it:

```console
$ labfsm run lab.py --ui --ui-host 127.0.0.1 --ui-origin https://lab.example.org
```

or keep the original `Host` in the proxy (nginx: `proxy_set_header Host $host;`, plus the
WebSocket `Upgrade`/`Connection` headers).
