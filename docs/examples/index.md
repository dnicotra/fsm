# Examples

Complete, runnable programs. Every one works on a laptop (the instruments are simulated),
runs in CI exactly as shown here, and can be started three ways: as a script, with
`labfsm run FILE --ui`, or split over processes with `--bus` and `--domain`.

| example | shows | domains |
|---|---|---|
| [A heater](hello.md) | the basics: states, a `Monitored`, a `Setting`, one rule | `LAB` |
| [Vacuum interlock](interlock.md) | a `Peer`, a guard and a rule on another machine, hysteresis, a dying process | `VAC`, `HV` |
| [HV ramp](ramp.md) | a long blocking ramp that a trip, `ramp_down` or `abort` interrupts; `fsm_sleep()` | `HV` |
| [HV crate](crate.md) | `Children` with 16 instances, aggregates, concurrent commands, `exclude` | `CRATE`, `HV` |
| [Serial instrument](instrument.md) | a real-driver pattern: SCPI on pyserial, locking, lost links, `reconnect()`, `deploy.yaml` | `BENCH` |
| [DAQ integration](daq.md) | a separate acquisition process, one call read into several parameters (`@reads`), transitional states, run numbers, conditions in the data | `RUN`, `DAQ`, `BIAS` |
| [The example lab](lab.md) | everything together, with a synoptic UI | `LAB`, `PSU`, `TEMP`, `DAQ`, `HV` |

```console
$ python examples/crate/crate.py                       # as a script
$ labfsm run examples/crate/crate.py --ui                  # hosted, with the web UI
$ labfsm diagram examples/crate/crate.py -o crate.svg      # its diagrams
```
