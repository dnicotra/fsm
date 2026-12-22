# Exporting data

labfsm stores no history: trends in the UI live in the browser, and a value that changed an
hour ago is gone. For long-term storage, dashboards and alerting, a runtime hands every
change of the machines it hosts to **exporters**, which forward them to the tools made for
that. Two ship with labfsm, without extra dependencies:

| exporter | for | how it works |
|---|---|---|
| `PrometheusExporter` | Prometheus, Grafana | serves `/metrics` with the last value of every parameter and the current state of every machine; Prometheus scrapes it |
| `InfluxLineExporter` | InfluxDB, Telegraf, a file | batches every change as InfluxDB line protocol and writes it every second |

An exporter sees the machines of **its own runtime**. With machines in several processes,
attach one to each process (or to each process whose machines you want to keep).

## Prometheus

From the command line, on each `labfsm run` process:

```console
$ labfsm run lab.py --config deploy.yaml --prometheus 9108
labfsm: metrics on :9108/metrics
```

```text title="http://pc-a:9108/metrics"
# TYPE fsm_param gauge
fsm_param{machine="PSU::PowerSupply",param="current",unit="A"} 1.2
fsm_param{machine="PSU::PowerSupply",param="voltage",unit="V"} 12.0
# TYPE fsm_param_ok gauge
fsm_param_ok{machine="PSU::PowerSupply",param="current"} 1
# TYPE fsm_state gauge
fsm_state{machine="PSU::PowerSupply",state="on"} 1
```

| metric | labels | value |
|---|---|---|
| `fsm_param` | `machine`, `param`, `unit` | the last value of every numeric or boolean parameter |
| `fsm_param_ok` | `machine`, `param` | 1 if its quality is `ok`, else 0 |
| `fsm_state` | `machine`, `state` | 1, for the machine's current state |

A parameter [not polled in the current state](parameters.md#polling-only-in-some-states) keeps its
last value with `fsm_param_ok` 0: an alert on that metric should look at the state too.

Then add the processes to Prometheus's scrape targets:

```yaml title="prometheus.yml"
scrape_configs:
  - job_name: labfsm
    static_configs:
      - targets: ["pc-a:9108", "pc-b:9108", "pc-c:9108"]
```

Prometheus keeps one sample per scrape (every 15 s by default): good for dashboards and
alerts, not for catching a 100 ms spike. For every change, use InfluxDB.

## InfluxDB

`InfluxLineExporter` turns each published parameter change into one line:

```text
fsm,machine=PSU::PowerSupply,param=voltage,quality=ok,unit=V value=12.0 1797851629285977344
```

with the change's own timestamp (taken on the PC that read the value: keep the clocks
synchronised). Numbers, booleans and strings are exported; lists and other structured
values are skipped. Lines are batched and written every second, from a worker thread, so a
slow database never holds up the machines; a failed write is logged and its batch dropped.

There is no `labfsm run` option for it, because it needs a URL and a token. Host the
machines with a short script of your own instead:

```python title="run_lab.py"
import asyncio
import os
import signal

import lab                                       # the file that defines the machines
from labfsm import DomainRuntime
from labfsm.exporters import InfluxLineExporter, PrometheusExporter
from labfsm.transport import make_transport


async def main() -> None:
    runtime = DomainRuntime(make_transport("nats://pc-c:4222"), [lab.PowerSupply, lab.Chiller])
    await runtime.start()
    influx = InfluxLineExporter.to_influxdb(
        "http://influx:8086", org="lab", bucket="slowcontrol", token=os.environ["INFLUX_TOKEN"]
    ).attach(runtime)
    prometheus = await PrometheusExporter(port=9108).attach(runtime)   # both, if you like

    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    try:
        await stop.wait()
    finally:
        await influx.close()                     # writes what is still buffered
        await prometheus.close()
        await runtime.stop()                     # interrupts commands, calls fsm_shutdown()


asyncio.run(main())
```

`to_influxdb(url, org=, bucket=, token=)` posts to the InfluxDB v2 `/api/v2/write`
endpoint. For anything else — InfluxDB 1.x, Telegraf, a file — give the exporter your own
`write(text)` function:

```python
def append(text: str) -> None:                   # one batch: lines, each ending in "\n"
    with open("/data/slowcontrol.lp", "a") as f:
        f.write(text)

InfluxLineExporter(append, measurement="lab", flush_interval=5.0).attach(runtime)
```

## Your own exporter

An exporter is a callback. `on_parameter_change` calls it with a `ParameterChange`
(`machine`, `param`, `value`, `quality`, `ts`, `unit`) for every published change;
`on_state_change` with the published `StateMsg` (`machine`, `state`, `event`, `source`,
`sender`, `owner`...) for every state publication. Either may be a plain function or
`async def`:

```python
runtime.on_parameter_change(lambda change: print(change.machine, change.param, change.value))
runtime.on_state_change(lambda msg: print(msg.machine, "->", msg.state))
```

Keep plain callbacks quick: they run on the event loop. Do the slow part (a network write)
in a thread or batch it, as `InfluxLineExporter` does.
