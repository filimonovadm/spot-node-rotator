"""No request may fail while the node of a service is emptied."""

import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from stand import (
    Cluster,
    prepare,
    requests,
    rotator_log,
    start_rotation,
    temporary_cluster,
    wait_until,
)


@pytest.fixture
def cluster(tmp_path: Path) -> Iterator[Cluster]:
    with temporary_cluster(tmp_path) as cluster:
        prepare(cluster)
        yield cluster


def has_moved(cluster: Cluster) -> bool:
    nodes = cluster.nodes_of('web')
    return len(nodes) == 2 and cluster.spot not in nodes


def test_service_keeps_working_while_its_node_is_emptied(
        cluster: Cluster) -> None:
    ok_before, failed_before = requests(cluster)

    start_rotation(cluster)
    wait_until('web moved to other nodes', lambda: has_moved(cluster))
    time.sleep(5)  # the old pods finish

    ok, failed = requests(cluster)
    print(rotator_log(cluster))
    log = cluster.run('kubectl', 'logs', 'deployment/client').splitlines()
    print('\n'.join(
        line
        for line in log
        if line.startswith('error')
    ))
    ok, failed = ok - ok_before, failed - failed_before
    print(f'requests during the move: {ok} ok, {failed} failed')
    assert ok > 0
    assert failed == 0
    cordoned = {
        node['metadata']['name']
        for node in cluster.items('nodes')
        if node['spec'].get('unschedulable')
    }
    assert cordoned == {cluster.spot}
    # A Job must be left to finish.
    assert cluster.nodes_of('batch') == [cluster.spot]
