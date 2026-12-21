"""Loading machine modules and ``deploy.yaml`` files for ``labfsm run``.

A machine file either defines ``MACHINES = [...]`` (classes and ``instance(...)`` specs) or
simply defines ``DistributedStateMachine`` subclasses with a ``domain=``; every such class
defined in the file is then hosted once.

``deploy.yaml`` (optional) looks like::

    bus: nats://pc-a:4222
    hb_interval: 1.0
    domains:              # domain -> host name: `run` without --domain hosts the
      PSU: pc-a           # domains mapped to the machine it runs on
      TEMP: pc-a
      LAB: pc-b
    machines:             # constructor kwargs per instance (by full name)
      PSU::PowerSupply:
        resource: TCPIP0::192.168.0.5::INSTR
      HV::ch07:           # a new instance: give its class
        class: HVChannel
        channel: 7
"""

from __future__ import annotations

import importlib.util
import socket
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

from .machine import DistributedStateMachine, MachineSpec, as_spec

__all__ = ["DeployConfig", "load_config", "load_module", "machine_specs", "select_specs"]


def load_module(path: str | Path) -> ModuleType:
    """Import a machine file by path (its directory is put on ``sys.path`` so it can import
    its neighbours).

    Args:
        path: The Python file.
    """
    path = Path(path).resolve()
    if not path.exists():
        raise FileNotFoundError(path)
    folder = str(path.parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    name = path.stem
    if name in sys.modules and getattr(sys.modules[name], "__file__", None) == str(path):
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def machine_specs(module: ModuleType) -> list[MachineSpec]:
    """The machines a module asks to host.

    Args:
        module: A loaded machine file. Its ``MACHINES`` list if it has one, else every
            machine class it defines with a domain and states.
    """
    declared = getattr(module, "MACHINES", None)
    if declared is not None:
        return [as_spec(m) for m in declared]
    specs = []
    for value in vars(module).values():
        if (
            isinstance(value, type)
            and issubclass(value, DistributedStateMachine)
            and value.fsm_domain is not None
            and value.__module__ == module.__name__
            and value.states
        ):
            specs.append(MachineSpec(value))
    return specs


@dataclass
class DeployConfig:
    """Parsed ``deploy.yaml``."""

    bus: str | None = None
    """Bus URL, used when ``--bus`` is not given."""
    hb_interval: float | None = None
    """Heartbeat period, used when ``--hb-interval`` is not given."""
    domains: dict[str, str] = field(default_factory=dict)
    """``{domain: host name}``: where each domain runs."""
    machines: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Constructor keyword arguments by full machine name (with ``class``: a new instance)."""


def load_config(path: str | Path | None) -> DeployConfig:
    """Read a ``deploy.yaml`` (an empty config if ``path`` is ``None``).

    Args:
        path: The YAML file, or ``None``.
    """
    if path is None:
        return DeployConfig()
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return DeployConfig(
        bus=data.get("bus"),
        hb_interval=data.get("hb_interval"),
        domains={str(k): str(v) for k, v in (data.get("domains") or {}).items()},
        machines={str(k): dict(v or {}) for k, v in (data.get("machines") or {}).items()},
    )


def apply_config(
    specs: list[MachineSpec], config: DeployConfig, module: ModuleType
) -> list[MachineSpec]:
    """Merge per-instance constructor kwargs (and extra instances) from ``config``.

    Args:
        specs: The module's machines.
        config: The deployment config.
        module: The machine file (classes named in the config are looked up there).
    """
    by_name = {s.full_name: s for s in specs}
    out = list(specs)
    for full, kwargs in config.machines.items():
        kwargs = dict(kwargs)
        cls_name = kwargs.pop("class", None)
        if full in by_name:
            idx = out.index(by_name[full])
            out[idx] = replace(by_name[full], kwargs={**by_name[full].kwargs, **kwargs})
            continue
        if cls_name is None:
            raise ValueError(f"deploy config names unknown machine {full!r} without a class")
        cls = getattr(module, cls_name)
        domain, name = full.split("::", 1)
        out.append(MachineSpec(cls, name, kwargs, domain))
    return out


def select_specs(
    specs: list[MachineSpec], domains: list[str] | None, config: DeployConfig
) -> list[MachineSpec]:
    """Keep the machines of ``domains`` (or of the domains mapped to this host).

    Args:
        specs: Every machine of the module.
        domains: Domains to host (``None``: the ones the config maps to this host name, else all).
        config: The deployment config.
    """
    wanted: set[str] | None = set(domains) if domains else None
    if wanted is None and config.domains:
        here = {socket.gethostname(), socket.getfqdn(), "localhost"}
        wanted = {d for d, host in config.domains.items() if host in here}
    if wanted is None:
        return specs
    unknown = wanted - {s.domain_name for s in specs}
    if unknown:
        raise ValueError(f"no machine in domain(s) {sorted(unknown)}")
    return [s for s in specs if s.domain_name in wanted]
