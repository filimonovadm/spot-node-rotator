"""Decides which node to empty and when. All state lives in node annotations."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from spot_node_rotator import metrics
from spot_node_rotator.model import BOOT_ID, DRAINING_SINCE, SKIP, STARTED_AT, Node, Pod

log = logging.getLogger(__name__)


class Kube(Protocol):
    def nodes(self) -> list[Node]:
        """Return the spot nodes."""

    def pods(self) -> list[Pod]:
        """Return all pods of the cluster."""

    def patch_node(
        self, name: str, annotations: Mapping[str, str | None], unschedulable: bool | None = None
    ) -> None:
        """Change annotations (None removes one) and, if given, the cordon, in one request."""

    def evict(self, pod: Pod) -> bool:
        """Return False if a PodDisruptionBudget refuses for now."""


@dataclass(frozen=True)
class Settings:
    max_age: float = 20 * 3600
    max_parallel: int = 1
    drain_timeout: float = 900


class Rotator:
    def __init__(self, kube: Kube, settings: Settings) -> None:
        self._kube = kube
        self._settings = settings

    def step(self, now: float) -> None:
        pods = self._kube.pods()
        draining: list[tuple[Node, float]] = []
        old: list[tuple[float, Node]] = []
        ages = [0.0]
        for node in self._kube.nodes():
            if node.annotations.get(SKIP) == "true":
                continue
            started, since = self._observe(node, now)
            ages.append(now - started)
            if since is not None:
                draining.append((node, since))
            elif (
                now - started >= self._settings.max_age
                and node.ready_since is not None
                and not node.unschedulable  # somebody else cordoned it: not our business
            ):
                old.append((started, node))
        metrics.OLDEST_NODE_AGE.set(max(ages))
        metrics.DRAINING_NODES.set(len(draining))

        busy = 0
        for node, since in draining:
            if not node.unschedulable:
                self._kube.patch_node(node.name, {}, unschedulable=True)
            # A node that is stuck longer than the timeout must not hold back the others.
            if self._evict(node, pods) and now - since < self._settings.drain_timeout:
                busy += 1

        free = self._settings.max_parallel - busy
        if free <= 0 or not old:
            return
        if waiting := self._waiting_pods(pods, now):
            log.info("Next node has to wait: %d pods have no place yet", waiting)
            return
        for started, node in sorted(old, key=lambda item: item[0])[:free]:
            log.info("Emptying %s, it is %.1f h old", node.name, (now - started) / 3600)
            self._kube.patch_node(node.name, {DRAINING_SINCE: str(int(now))}, unschedulable=True)
            metrics.ROTATIONS.inc()
            self._evict(node, pods)

    def _observe(self, node: Node, now: float) -> tuple[float, float | None]:
        """Return when the machine started and since when we have been emptying it.

        A stopped spot machine may start again as the same Node object, so the age of the object
        is not the age of the machine. A new boot id means that the 24 hours start again.
        """
        known = node.annotations.get(BOOT_ID)
        since = node.annotations.get(DRAINING_SINCE)
        if known == node.boot_id:
            return float(node.annotations.get(STARTED_AT, node.created)), (
                float(since) if since else None
            )
        if known is None:
            started = node.created
        else:
            started = now if node.ready_since is None else min(now, node.ready_since)
            log.info("%s was restarted by the cloud", node.name)
        self._kube.patch_node(
            node.name,
            {BOOT_ID: node.boot_id, STARTED_AT: str(int(started)), DRAINING_SINCE: None},
            unschedulable=False if since else None,
        )
        return started, None

    def _evict(self, node: Node, pods: list[Pod]) -> int:
        """Ask every movable pod to leave. Return how many are still there."""
        left = [pod for pod in pods if pod.node == node.name and pod.movable]
        for pod in left:
            if pod.terminating:
                continue
            if self._kube.evict(pod):
                log.info("Evicted %s/%s from %s", pod.namespace, pod.name, node.name)
                metrics.EVICTIONS.labels("accepted").inc()
            else:
                metrics.EVICTIONS.labels("refused").inc()
        return len(left)

    def _waiting_pods(self, pods: list[Pod], now: float) -> int:
        """Count pods that wait for a new node. Ones that wait for too long do not count."""
        return sum(
            pod.phase == "Pending"
            and pod.unschedulable
            and now - pod.created < self._settings.drain_timeout
            for pod in pods
        )
