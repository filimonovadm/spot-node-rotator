"""A temporary k3d cluster: a service on a spot node gets requests."""

import hashlib
import json
import os
import secrets
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
IMAGE = 'spot-node-rotator:dev'
USER_KUBECONFIG = Path.home() / '.kube' / 'config'


def wait_until[T](what: str, check: Callable[[], T], timeout: float = 60) -> T:
    start = time.monotonic()
    while not (value := check()):
        assert time.monotonic() - start < timeout, f'timed out: {what}'
        time.sleep(0.3)
    print(f'{what}: {time.monotonic() - start:.0f} s', flush=True)
    return value


class Cluster:
    def __init__(self, name: str, kubeconfig: Path) -> None:
        self.name = name
        self.spot = f'k3d-{name}-agent-0'
        # Also for k3d: it edits the default kubeconfig when it deletes
        # a cluster.
        self.env = os.environ | {'KUBECONFIG': str(kubeconfig)}

    def run(self, *command: str) -> str:
        result = subprocess.run(
            command, env=self.env, capture_output=True, text=True, timeout=180)
        assert result.returncode == 0, f'{" ".join(command)}: {result.stderr}'
        return result.stdout

    def items(self, *args: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = json.loads(
            self.run('kubectl', 'get', *args, '-o', 'json'))['items']
        return result

    def nodes_of(self, app: str) -> list[str]:
        """Return the nodes of the ready pods."""
        return [
            pod['spec']['nodeName']
            for pod in self.items('pods', '-l', f'app={app}')
            if 'deletionTimestamp' not in pod['metadata']
            and any(
                condition['type'] == 'Ready' and condition['status'] == 'True'
                for condition in pod['status'].get('conditions', [])
            )
        ]


def _hash() -> str | None:
    if not USER_KUBECONFIG.exists():
        return None
    return hashlib.sha256(USER_KUBECONFIG.read_bytes()).hexdigest()


@contextmanager
def temporary_cluster(tmp_path: Path) -> Iterator[Cluster]:
    before = _hash()
    kubeconfig = tmp_path / 'kubeconfig'
    kubeconfig.touch(mode=0o600)
    cluster = Cluster(f'snr-{secrets.token_hex(3)}', kubeconfig)
    try:
        cluster.run(
            'k3d',
            'cluster',
            'create',
            cluster.name,
            '--config',
            str(HERE / 'k3d.yaml'),
        )
        kubeconfig.write_text(
            cluster.run('k3d', 'kubeconfig', 'get', cluster.name))
        cluster.run('k3d', 'image', 'import', '--cluster', cluster.name, IMAGE)
        yield cluster
    finally:
        cluster.run('k3d', 'cluster', 'delete', cluster.name)
        assert _hash() == before, '~/.kube/config was changed'


def prepare(cluster: Cluster) -> None:
    """Start the service on the spot node, a client and the rotator."""
    cluster.run('kubectl', 'apply', '-f', str(HERE / 'manifests.yaml'))
    # k3s runs one DNS pod that stops at once. Give it what every
    # service needs to move without errors: a second replica, a budget
    # (see manifests) and a pause before it stops.
    pause = {
        'name': 'coredns',
        'lifecycle': {'preStop': {'sleep': {'seconds': 5}}},
    }
    dns_spec = {'replicas': 2, 'template': {'spec': {'containers': [pause]}}}
    dns = ('kubectl', '-n', 'kube-system')
    wait_until(
        'DNS exists',
        lambda: cluster.items('deployments', '-n', 'kube-system'),
    )
    cluster.run(
        *dns,
        'patch',
        'deployment/coredns',
        '-p',
        json.dumps({'spec': dns_spec}),
    )
    cluster.run(
        *dns, 'rollout', 'status', 'deployment/coredns', '--timeout=90s')
    wait_until(
        'web is on the spot node',
        lambda: cluster.nodes_of('web') == [cluster.spot] * 2,
    )
    wait_until(
        'batch is running',
        lambda: cluster.nodes_of('batch') == [cluster.spot],
    )

    cluster.run(
        'helm',
        'install',
        'spot-node-rotator',
        str(HERE.parents[1] / 'chart'),
        '--namespace=rotator',
        '--create-namespace',
        f'--values={HERE / "values.yaml"}',
        '--wait',
        '--timeout=90s',
    )
    wait_until('client gets answers', lambda: requests(cluster)[0] > 20)


def start_rotation(cluster: Cluster) -> None:
    """Add the label that the rotator looks for.

    Every node here is already old enough.
    """
    cluster.run('kubectl', 'label', 'node', cluster.spot, 'test/spot=true')


def requests(cluster: Cluster) -> tuple[int, int]:
    log = cluster.run(
        'kubectl', 'logs', 'deployment/client', '--tail=1').split()
    return (int(log[1]), int(log[2])) if log[:1] == ['total'] else (0, 0)


def rotator_log(cluster: Cluster) -> str:
    return cluster.run(
        'kubectl', '-n', 'rotator', 'logs', 'deployment/spot-node-rotator')
