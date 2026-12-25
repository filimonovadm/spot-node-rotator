"""Shows what would happen, without changing the cluster."""

from collections.abc import Mapping
from dataclasses import replace

from spot_node_rotator.model import Node, Pod
from spot_node_rotator.rotator import Kube


class DryRun:
    """Reads the real cluster, but keeps every change only in memory.

    The rotator sees its own changes, so it goes on to the next node as
    it would in real life.
    """

    def __init__(self, kube: Kube) -> None:
        self._kube = kube
        self._annotations: dict[str, dict[str, str | None]] = {}
        self._unschedulable: dict[str, bool] = {}
        self._evicted: set[str] = set()

    def nodes(self) -> list[Node]:
        return [
            self._changed(node)
            for node in self._kube.nodes()
        ]

    def pods(self) -> list[Pod]:
        return [
            pod for pod in self._kube.pods() if pod.uid not in self._evicted
        ]

    def patch_node(
            self,
            name: str,
            annotations: Mapping[str, str | None],
            unschedulable: bool | None = None,
    ) -> None:
        self._annotations.setdefault(name, {}).update(annotations)
        if unschedulable is not None:
            self._unschedulable[name] = unschedulable

    def evict(self, pod: Pod) -> bool:
        self._evicted.add(pod.uid)
        return True

    def _changed(self, node: Node) -> Node:
        merged = {**node.annotations, **self._annotations.get(node.name, {})}
        cordon = self._unschedulable.get(node.name, node.unschedulable)
        return replace(
            node,
            annotations={
                key: value
                for key, value in merged.items()
                if value is not None
            },
            unschedulable=cordon,
        )
