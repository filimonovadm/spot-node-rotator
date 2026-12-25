from collections.abc import Mapping
from dataclasses import replace

import pytest

from spot_node_rotator.dry_run import DryRun
from spot_node_rotator.model import (
    BOOT_ID,
    DRAINING_SINCE,
    SAFE_TO_EVICT,
    SKIP,
    Node,
    Pod,
)
from spot_node_rotator.rotator import EvictionError, Rotator, Settings

HOUR = 3600.0
NOW = 1000 * HOUR


class FakeKube:
    def __init__(self) -> None:
        self.node: dict[str, Node] = {}
        self.pod: dict[str, Pod] = {}
        self.protected: set[str] = set()
        self.broken: set[str] = set()
        self.evicted: list[str] = []

    def add_node(self, name: str, age_hours: float) -> None:
        created = NOW - age_hours * HOUR
        self.node[name] = Node(name, created, 'boot-1', created, False, {})

    def add_pod(
            self,
            name: str,
            node: str | None,
            owner: str | None = 'ReplicaSet',
    ) -> None:
        phase = 'Running' if node else 'Pending'
        self.pod[name] = Pod(
            'default',
            name,
            name,
            node,
            NOW,
            owner,
            phase,
            False,
            node is None,
            {},
        )

    def nodes(self) -> list[Node]:
        return list(self.node.values())

    def pods(self) -> list[Pod]:
        return list(self.pod.values())

    def patch_node(
            self,
            name: str,
            annotations: Mapping[str, str | None],
            unschedulable: bool | None = None,
    ) -> None:
        node = self.node[name]
        merged = {**node.annotations, **annotations}
        self.node[name] = replace(
            node,
            annotations={
                key: value
                for key, value in merged.items()
                if value is not None
            },
            unschedulable=node.unschedulable
            if unschedulable is None
            else unschedulable,
        )

    def evict(self, pod: Pod) -> bool:
        if pod.name in self.broken:
            raise EvictionError('two budgets')
        if pod.name in self.protected:
            return False
        self.evicted.append(pod.name)
        del self.pod[pod.name]
        return True

    def cordoned(self) -> set[str]:
        return {
            node.name
            for node in self.node.values()
            if node.unschedulable
        }


@pytest.fixture
def kube() -> FakeKube:
    return FakeKube()


@pytest.fixture
def rotator(kube: FakeKube) -> Rotator:
    return Rotator(kube, Settings())


def test_only_an_old_node_is_emptied(kube: FakeKube, rotator: Rotator) -> None:
    kube.add_node('old', 20)
    kube.add_node('young', 19.9)
    kube.add_pod('a', 'old')
    kube.add_pod('b', 'young')
    rotator.step(NOW)
    assert kube.cordoned() == {'old'}
    assert kube.evicted == ['a']


def test_oldest_node_goes_first_and_the_next_waits(
        kube: FakeKube, rotator: Rotator) -> None:
    kube.add_node('old', 21)
    kube.add_node('oldest', 22)
    kube.add_pod('a', 'oldest')
    kube.protected = {'a'}
    rotator.step(NOW)
    rotator.step(NOW + 30)
    assert kube.cordoned() == {'oldest'}
    kube.protected = set()
    rotator.step(NOW + 60)  # evicts the last pod
    rotator.step(NOW + 90)
    assert kube.cordoned() == {'oldest', 'old'}


def test_a_stuck_node_does_not_hold_back_the_next_forever(
        kube: FakeKube, rotator: Rotator) -> None:
    kube.add_node('old', 21)
    kube.add_node('stuck', 22)
    kube.add_pod('a', 'stuck')
    kube.protected = {'a'}
    rotator.step(NOW)
    rotator.step(NOW + 899)
    assert kube.cordoned() == {'stuck'}
    rotator.step(NOW + 900)
    assert kube.cordoned() == {'stuck', 'old'}


def test_next_node_waits_until_pods_have_a_place(
        kube: FakeKube, rotator: Rotator) -> None:
    kube.add_node('old', 21)
    kube.add_pod('waiting', None)
    rotator.step(NOW)
    assert kube.cordoned() == set()
    rotator.step(NOW + 900)  # it can never be placed, so it is not our problem
    assert kube.cordoned() == {'old'}


def test_max_parallel(kube: FakeKube) -> None:
    for name in ('a', 'b', 'c'):
        kube.add_node(name, 21)
    Rotator(kube, Settings(max_parallel=2)).step(NOW)
    assert len(kube.cordoned()) == 2


@pytest.mark.parametrize('owner', [None, 'DaemonSet', 'Node', 'Job'])
def test_pods_that_must_stay(
        kube: FakeKube, rotator: Rotator, owner: str | None) -> None:
    kube.add_node('old', 21)
    kube.add_pod('a', 'old', owner)
    rotator.step(NOW)
    assert kube.cordoned() == {'old'}
    assert kube.evicted == []


@pytest.mark.parametrize(
    'change',
    [
        {'annotations': {SAFE_TO_EVICT: 'false'}},
        {'phase': 'Succeeded'},
        {'terminating': True},
    ],
)
def test_pods_in_a_state_that_must_stay(
        kube: FakeKube, rotator: Rotator, change: dict[str, object]) -> None:
    kube.add_node('old', 21)
    kube.add_pod('a', 'old')
    kube.pod['a'] = replace(kube.pod['a'], **change)  # type: ignore[arg-type]
    rotator.step(NOW)
    assert kube.evicted == []


@pytest.mark.parametrize(
    'change',
    [
        {'unschedulable': True},
        {'ready_since': None},
        {'annotations': {SKIP: 'true'}},
    ],
)
def test_nodes_that_are_left_alone(
        kube: FakeKube, rotator: Rotator, change: dict[str, object]) -> None:
    kube.add_node('old', 21)
    kube.add_pod('a', 'old')
    kube.node['old'] = replace(kube.node['old'], **change)  # type: ignore[arg-type]
    rotator.step(NOW)
    assert DRAINING_SINCE not in kube.node['old'].annotations
    assert kube.evicted == []


def test_restarted_machine_is_young_again_and_takes_pods(
        kube: FakeKube, rotator: Rotator) -> None:
    kube.add_node('old', 21)
    rotator.step(NOW)
    assert kube.cordoned() == {'old'}
    restarted = NOW + 2 * HOUR
    kube.node['old'] = replace(
        kube.node['old'], boot_id='boot-2', ready_since=restarted)
    rotator.step(restarted + 60)
    assert kube.cordoned() == set()
    assert kube.node['old'].annotations[BOOT_ID] == 'boot-2'
    # 20 hours count from the restart, not from when we noticed it.
    rotator.step(restarted + 20 * HOUR - 1)
    assert kube.cordoned() == set()
    rotator.step(restarted + 20 * HOUR)
    assert kube.cordoned() == {'old'}


def test_restart_keeps_a_cordon_made_by_somebody_else(
        kube: FakeKube, rotator: Rotator) -> None:
    kube.add_node('node', 1)
    rotator.step(NOW)
    kube.node['node'] = replace(
        kube.node['node'], boot_id='boot-2', unschedulable=True)
    rotator.step(NOW + 60)
    assert kube.cordoned() == {'node'}


def test_work_continues_after_a_restart_of_the_rotator(
        kube: FakeKube, rotator: Rotator) -> None:
    kube.add_node('old', 21)
    kube.add_pod('a', 'old')
    kube.protected = {'a'}
    rotator.step(NOW)
    kube.protected = set()
    Rotator(kube, Settings()).step(NOW + 30)
    assert kube.evicted == ['a']


def test_a_pod_that_cannot_be_evicted_does_not_stop_the_others(
        kube: FakeKube, rotator: Rotator) -> None:
    kube.add_node('old', 21)
    kube.add_node('oldest', 22)
    kube.add_pod('broken', 'oldest')
    kube.add_pod('a', 'oldest')
    kube.add_pod('b', 'old')
    kube.broken = {'broken'}
    rotator.step(NOW)
    assert kube.evicted == ['a']
    rotator.step(NOW + 900)
    assert kube.evicted == ['a', 'b']


def test_dry_run_shows_every_step_once_and_changes_nothing(
        kube: FakeKube, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level('INFO')
    kube.add_node('old', 21)
    kube.add_node('oldest', 22)
    kube.add_pod('a', 'oldest')
    kube.add_pod('b', 'old')
    before = (dict(kube.node), dict(kube.pod))
    rotator = Rotator(DryRun(kube), Settings())
    for loop in range(5):
        rotator.step(NOW + loop * 30)
    assert (kube.node, kube.pod, kube.evicted) == (*before, [])
    assert [
        message.split(',')[0]
        for message in caplog.messages
    ] == [
        'Emptying oldest',
        'Evicted default/a from oldest',
        'Emptying old',
        'Evicted default/b from old',
    ]
