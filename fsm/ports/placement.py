"""Placement port: which node owns an instance. v1 has one node, which owns everything."""

from __future__ import annotations

from typing import Protocol


class Placement(Protocol):
    @property
    def node_id(self) -> str: ...

    def owner(self, instance_id: str) -> str: ...
