"""Single-node placement: this node owns every instance."""

from __future__ import annotations


class LocalPlacement:
    def __init__(self, node_id: str = "local") -> None:
        self._node_id = node_id

    @property
    def node_id(self) -> str:
        return self._node_id

    def owner(self, instance_id: str) -> str:
        return self._node_id
