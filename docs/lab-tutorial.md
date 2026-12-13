# Lab tutorial

This walks through [`examples/lab/lab.py`](https://github.com/dnicotra/fsm/blob/main/examples/lab/lab.py).

## 1. Wrap an instrument

```python
class PowerSupply(DistributedStateMachine, domain="PSU"):
    off = State(initial=True); on = State(); fault = State()
    switch_on = off.to(on); switch_off = on.to(off); reset = fault.to(off)

    voltage = Monitored(float, unit="V", every=0.2)
    current = Monitored(float, unit="A", every=0.2, limits=(0, 2.0))
    v_set   = Setting(float, unit="V", range=(0, 30), allowed_in=["off", "on"], default=0.0)

    trip = on.to(fault).when(current.above(2.0))

    def __init__(self, resource: str = "sim://psu"):
        self.dev = open_instrument(resource)        # PyVISA for real resources
        super().__init__()

    def read_current(self) -> float:
        return float(self.dev.query("MEAS:CURR?"))  # blocking: runs in a worker thread
    ...
    def on_switch_on(self) -> None:
        self.dev.write("OUTP 1")
```

Test it on its own, without any network:

```python
async with Tree.local(PowerSupply) as tree:
    psu = await tree.get("PSU::PowerSupply")
    await psu.params.v_set.set(12)
    await psu.send("switch_on")
```

## 2. Interlocks with peers

The digitizer may only acquire while the chiller is stable. It does not own the chiller,
so it is a `Peer`, and the interlock is a guard:

```python
class Digitizer(DistributedStateMachine, domain="DAQ"):
    chiller = Peer("TEMP::Chiller")
    start_acq = armed.to(acquiring, cond=chiller.is_("stable"))
```

## 3. A coordinator

```python
class Measurement(DistributedStateMachine, domain="LAB"):
    psu = Child("PSU::PowerSupply"); chiller = Child("TEMP::Chiller")
    daq = Child("DAQ::Digitizer");   chans = Children("HV::ch{00..03}")

    configure = idle.to(ready)
    start     = ready.to(running, cond=chiller.is_("stable"))
    to_error  = (ready.to(error) | running.to(error)).when(
        psu.is_("fault") | chiller.is_dead() | chans.any("tripped"))

    async def on_configure(self):
        if self.chiller.is_("idle"):                 # idempotent: survives restarts
            await self.chiller.send("cool_down")
        await self.psu.params.v_set.set(12.0)
        if self.psu.is_("off"):
            await self.psu.send("switch_on")
```

Commands go down (`send`, `set`); states come up (the rule reacts to the PSU's `fault`,
to the chiller being `DEAD`, to any channel `tripped`).

Write coordinator callbacks to be **idempotent**: any process can restart, and a restarted
coordinator may find its children already configured.

## 4. Several instances

```python
HV_CHANNELS = [instance(HVChannel, name=f"ch{i:02d}", channel=i) for i in range(4)]
MACHINES = [Measurement, PowerSupply, Chiller, Digitizer, *HV_CHANNELS]
```

`statemachine-dist run lab.py` hosts `MACHINES` (filtered by `--domain`).

## 5. Panels

`PowerSupply.Panel` lays out its generated panel; `panels/overview.html` is the lab's
synoptic; `panels/chiller.html` replaces the chiller's generated panel. See
[Web UI](ui.md).

## 6. Test it

See [Testing](testing.md): the same integration tests run in one process and across three
OS processes over NATS.
