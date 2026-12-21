# Exporters

labfsm stores no history. A runtime calls `on_parameter_change` callbacks for
every published parameter change of the machines it hosts (`on_state_change` for
transitions); exporters forward them.

```python
from labfsm.exporters import InfluxLineExporter, PrometheusExporter

runtime.on_parameter_change(lambda change: print(change))   # ParameterChange(machine, param, value, quality, ts, unit)

InfluxLineExporter.to_influxdb("http://influx:8086", org="lab", bucket="fsm",
                               token="...").attach(runtime)
await PrometheusExporter(port=9108).attach(runtime)
```

- `InfluxLineExporter(write)` batches InfluxDB line protocol
  (`fsm,machine=PSU::PowerSupply,param=voltage,quality=ok,unit=V value=12.0 <ns>`) and calls
  `write(text)` in a worker thread every second; `to_influxdb(...)` posts to the v2 HTTP API.
- `PrometheusExporter` serves `/metrics`: `fsm_param{machine,param,unit}`,
  `fsm_param_ok{machine,param}` and `fsm_state{machine,state}`. From the command line:
  `labfsm run lab.py --prometheus 9108`.
