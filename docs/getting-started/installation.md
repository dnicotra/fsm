# Installation

labfsm needs **Python 3.11 or later**. Install it from [PyPI](https://pypi.org/project/labfsm/)
into a virtual environment:

```console
$ python -m venv .venv && . .venv/bin/activate
$ pip install "labfsm[nats,ui]"
```

The tutorial runs the examples of the repository, which the package does not include.
Clone it too:

```console
$ git clone https://github.com/dnicotra/labfsm.git && cd labfsm
```

To try changes not released yet, install from the clone instead (`pip install -e
".[nats,ui]"`), or straight from GitHub:
`pip install "labfsm[nats,ui] @ git+https://github.com/dnicotra/labfsm"`.

The core has few dependencies (python-statemachine, pydantic, msgpack, typer, PyYAML). The
rest is optional:

| extra | gives you | needed for |
|---|---|---|
| `nats` | the NATS transport ([nats-py](https://github.com/nats-io/nats.py)) | running machines in several processes or on several PCs |
| `ui` | the web UI (FastAPI, uvicorn, Jinja2) | `labfsm run --ui` |
| `visa` | PyVISA and pyserial | talking to real instruments |
| `diagrams` | pydot, for Graphviz output | `labfsm diagram -o out.svg` with Graphviz |
| `all` | all of the above | |

Check it works:

```console
$ labfsm --version
labfsm 1.0.0
```

## Run the example lab

The repository ships a simulated lab: a power supply, a chiller, a digitizer and four HV
channels, coordinated by a `Measurement` machine.

```console
$ labfsm run examples/lab/lab.py --ui
labfsm: UI on http://0.0.0.0:8080/ (local view: http://127.0.0.1:8081/local)
labfsm: hosting LAB::Measurement, PSU::PowerSupply, TEMP::Chiller, ... on memory://
```

Open <http://localhost:8080/>. Press **Configure**: the coordinator commands its children,
the chiller starts cooling, the power supply and the HV channels switch on. When the chiller
reports *stable*, **Start** becomes available. Press **Ctrl+C** in the terminal to stop.

Or drive it from Python:

```console
$ python examples/lab/drive.py
configure -> ready
chiller stable at 15.27 °C
start -> running
events so far: 698
stop -> ready
shutdown -> idle
```

## For the distributed part: a NATS server

Running machines in several processes needs a [NATS server](https://docs.nats.io/running-a-nats-service/introduction)
with JetStream enabled. It is a single binary:

=== "Download"

    Get `nats-server` from the [releases page](https://github.com/nats-io/nats-server/releases),
    put it on your `PATH`, and start it:

    ```console
    $ nats-server -js
    ```

=== "Docker"

    ```console
    $ docker run -p 4222:4222 nats -js
    ```

=== "Homebrew"

    ```console
    $ brew install nats-server
    $ nats-server -js
    ```

You won't need it until [step 3](distributed.md) of the tutorial.

## For development

```console
$ pip install uv
$ uv sync --all-extras --group dev
$ uv run pytest -n auto --dist worksteal   # in parallel; NATS tests need nats-server
                                           # on PATH or NATS_SERVER_BIN
```
