"""Nodes and pods, read from raw Kubernetes JSON."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

PREFIX = 'spot-node-rotator/'
BOOT_ID = PREFIX + 'boot-id'
STARTED_AT = PREFIX + 'started-at'
DRAINING_SINCE = PREFIX + 'draining-since'
SKIP = PREFIX + 'skip'
SAFE_TO_EVICT = 'cluster-autoscaler.kubernetes.io/safe-to-evict'


def _time(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


@dataclass(frozen=True)
class Node:
    name: str
    created: float
    boot_id: str
    ready_since: float | None  # None: the node is not ready
    unschedulable: bool
    annotations: dict[str, str]

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> Node:
        meta, status = item['metadata'], item.get('status', {})
        ready = [
            _time(condition['lastTransitionTime'])
            for condition in status.get('conditions') or []
            if condition['type'] == 'Ready' and condition['status'] == 'True'
        ]
        return cls(
            name=meta['name'],
            created=_time(meta['creationTimestamp']),
            boot_id=status.get('nodeInfo', {}).get('bootID', ''),
            ready_since=ready[0] if ready else None,
            unschedulable=item.get('spec', {}).get('unschedulable', False),
            annotations=meta.get('annotations') or {},
        )


@dataclass(frozen=True)
class Pod:
    namespace: str
    name: str
    uid: str
    node: str | None
    created: float
    owner: str | None  # kind of the controller
    phase: str
    terminating: bool
    unschedulable: bool
    annotations: dict[str, str]

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> Pod:
        meta, status = item['metadata'], item.get('status', {})
        owners = [
            o['kind']
            for o in meta.get('ownerReferences') or []
            if o.get('controller')
        ]
        return cls(
            namespace=meta['namespace'],
            name=meta['name'],
            uid=meta['uid'],
            node=item.get('spec', {}).get('nodeName'),
            created=_time(meta['creationTimestamp']),
            owner=owners[0] if owners else None,
            phase=status.get('phase', ''),
            terminating='deletionTimestamp' in meta,
            unschedulable=any(
                condition['type'] == 'PodScheduled'
                and condition.get('reason') == 'Unschedulable'
                for condition in status.get('conditions') or []
            ),
            annotations=meta.get('annotations') or {},
        )

    @property
    def movable(self) -> bool:
        """Whether the pod should move to another node.

        DaemonSet and static pods belong to the node. A pod without a
        controller would be lost. A Job would lose its work, so it gets
        the remaining time of the node to finish.
        """
        return (
            self.owner not in (None, 'DaemonSet', 'Node', 'Job')
            and self.phase not in ('Succeeded', 'Failed')
            and self.annotations.get(SAFE_TO_EVICT) != 'false'
        )
