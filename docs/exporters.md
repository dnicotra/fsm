# Exporters

statemachine-dist stores no history. A runtime calls `on_parameter_change` callbacks for
every published parameter change of the machines it hosts (`on_state_change` for
transitions); exporters forward them.

```python
from statemachine_dist.exporters import InfluxLineExporter, PrometheusExporter

runtime.on_parameter_change(lambda change: print(change))   # ParameterChange(machine, param, value, quality, ts, unit)

InfluxLineExporter.to_influxdb("http://influx:8086", org="lab", bucket="smd",
                               token="...").attach(runtime)
await PrometheusExporter(port=9108).attach(runtime)
```

- `InfluxLineExporter(write)` batches InfluxDB line protocol
  (`smd,machine=PSU::PowerSupply,param=voltage,quality=ok,unit=V value=12.0 <ns>`) and calls
  `write(text)` in a worker thread every second; `to_influxdb(...)` posts to the v2 HTTP API.
- `PrometheusExporter` serves `/metrics`: `smd_param{machine,param,unit}`,
  `smd_param_ok{machine,param}` and `smd_state{machine,state}`. From the command line:
  `statemachine-dist run lab.py --prometheus 9108`.
