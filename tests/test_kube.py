import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from kubernetes import client

from spot_node_rotator.cli import parse_args
from spot_node_rotator.kube import KubeClient
from spot_node_rotator.model import Node, Pod
from spot_node_rotator.rotator import EvictionError

TIME = '2026-01-01T00:00:00Z'
POD: dict[str, Any] = {
    'metadata': {
        'namespace': 'default',
        'name': 'a',
        'uid': 'u1',
        'creationTimestamp': TIME,
        'ownerReferences': [{'kind': 'ReplicaSet', 'controller': True}],
    },
    'spec': {'nodeName': 'n'},
    'status': {'phase': 'Running'},
}
NODE: dict[str, Any] = {
    'metadata': {'name': 'n', 'creationTimestamp': TIME},
    'spec': {'unschedulable': True},
    'status': {
        'nodeInfo': {'bootID': 'b'},
        'conditions': [
            {'type': 'Ready', 'status': 'True', 'lastTransitionTime': TIME}
        ],
    },
}


def test_reads_nodes_with_the_selector() -> None:
    api = Mock()
    api.list_node.return_value = SimpleNamespace(
        data=json.dumps({'items': [NODE]}))
    [node] = KubeClient(api, 'spot=true').nodes()
    assert node == Node('n', node.created, 'b', node.created, True, {})
    assert api.list_node.call_args.kwargs['label_selector'] == 'spot=true'


def test_reads_pods() -> None:
    pod = Pod.from_api(POD)
    assert (pod.node, pod.owner, pod.movable, pod.terminating) == (
        'n',
        'ReplicaSet',
        True,
        False,
    )


@pytest.mark.parametrize(
    ('status', 'expected'), [(429, False), (404, True), (409, True)])
def test_eviction_answers(status: int, expected: bool) -> None:
    api = Mock()
    api.create_namespaced_pod_eviction.side_effect = client.ApiException(
        status=status)
    assert KubeClient(api, 's').evict(Pod.from_api(POD)) is expected


def test_other_eviction_errors_are_not_hidden() -> None:
    api = Mock()
    error = client.ApiException(status=500)
    error.body = json.dumps({'message': 'more than one budget'})
    api.create_namespaced_pod_eviction.side_effect = error
    with pytest.raises(EvictionError, match='500 more than one budget'):
        KubeClient(api, 's').evict(Pod.from_api(POD))


@pytest.mark.parametrize(
    'argv',
    [
        ['--selector='],
        ['--max-age-hours=0'],
        ['--max-parallel=0'],
        ['--interval=nan'],
    ],
)
def test_bad_options_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        parse_args(argv)
