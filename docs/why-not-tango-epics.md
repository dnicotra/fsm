# Why not Tango Controls or EPICS?

Use them when you can. They are mature, battle-tested control systems with archivers, alarm
handlers, access control, device-server ecosystems, and people who know them. If your lab
has a controls group, a long-lived installation, hundreds of devices or a need for those
services, that is where you should be.

statemachine-dist is for the other case: a small lab, a test bench, a detector prototype,
a handful of instruments on two or three PCs, run by the physicists who also write the
analysis code. There the costs of a full control system dominate:

| | Tango / EPICS | statemachine-dist |
|---|---|---|
| install | database / IOC infrastructure, device servers, admin | `pip install`, one `nats-server` binary |
| unit of design | devices and attributes (process variables) | **state machines** with their parameters |
| coordination | written separately (sequencers, scripts, SMI++ on top) | built in: `Child`, `.when()` rules, ownership |
| language | C++/Java/Python bindings, EPICS DB/records | plain Python, python-statemachine |
| drivers | write a device server / IOC per instrument | a Python class calling PyVISA/pyserial |
| local development | needs the infrastructure | the whole tree runs in one process, in tests |
| UI | separate toolkits (Taurus, Phoebus, ...) | generated panels + HTML synoptics, no build step |
| archiving, alarms | yes | no — export to InfluxDB/Prometheus if needed |

The model is SMI++'s (hierarchical finite-state machines: commands go down, states go up,
"when" rules, ownership and partitioning) without its DIM/C++ toolchain, and without
claiming wire compatibility with any of these systems.

When a setup outgrows it — many users, safety-relevant interlocks, long-term archiving,
alarm management — move to a real control system. Interlocks that protect people or
equipment belong in hardware or a PLC in any case, not in software state machines.
