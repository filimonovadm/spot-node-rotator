"""A real k3d cluster: a service gets requests while its node is emptied."""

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

import pytest

REPO = Path(__file__).parents[2]
IMAGE = os.environ.get("IMAGE", "spot-node-rotator:dev")
USER_KUBECONFIG = Path.home() / ".kube" / "config"
PYTHON = "/app/.venv/bin/python"
CLIENT = """
import time, urllib.request
ok = failed = 0
while True:
    try:
        urllib.request.urlopen("http://web:8000/", timeout=2).read()
        ok += 1
    except Exception as error:
        failed += 1
        print("error", time.strftime("%H:%M:%S"), error, flush=True)
    print("total", ok, failed, flush=True)
    time.sleep(0.05)
"""


def wait_until[T](what: str, check: Callable[[], T], timeout: float = 60) -> T:
    start = time.monotonic()
    while not (value := check()):
        assert time.monotonic() - start < timeout, f"timed out: {what}"
        time.sleep(0.3)
    print(f"{what}: {time.monotonic() - start:.0f} s", flush=True)
    return value


class Cluster:
    def __init__(self, name: str, kubeconfig: Path) -> None:
        self.name = name
        self.spot, self.other = f"k3d-{name}-agent-0", f"k3d-{name}-agent-1"
        # Also for k3d: it edits the default kubeconfig when it deletes a cluster.
        self.env = os.environ | {"KUBECONFIG": str(kubeconfig)}

    def run(self, *command: str, stdin: str | None = None) -> str:
        result = subprocess.run(
            command, input=stdin, env=self.env, capture_output=True, text=True, timeout=180
        )
        assert result.returncode == 0, f"{' '.join(command)}: {result.stderr}"
        return result.stdout

    def items(self, *args: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = json.loads(self.run("kubectl", "get", *args, "-o", "json"))[
            "items"
        ]
        return result

    def nodes_of(self, app: str) -> list[str]:
        """Return the nodes of the ready pods."""
        return [
            pod["spec"]["nodeName"]
            for pod in self.items("pods", "-l", f"app={app}")
            if "deletionTimestamp" not in pod["metadata"]
            and any(
                condition["type"] == "Ready" and condition["status"] == "True"
                for condition in pod["status"].get("conditions", [])
            )
        ]


def _hash() -> str | None:
    if not USER_KUBECONFIG.exists():
        return None
    return hashlib.sha256(USER_KUBECONFIG.read_bytes()).hexdigest()


@contextmanager
def temporary_cluster(tmp_path: Path) -> Iterator[Cluster]:
    before = _hash()
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.touch(mode=0o600)
    cluster = Cluster(f"snr-{secrets.token_hex(3)}", kubeconfig)
    try:
        cluster.run(
            "k3d", "cluster", "create", cluster.name,
            "--agents", "2", "--no-lb", "--timeout", "120s",
            "--kubeconfig-update-default=false", "--kubeconfig-switch-context=false",
            "--k3s-arg", "--disable=traefik,servicelb,metrics-server,local-storage@server:*",
        )  # fmt: skip
        kubeconfig.write_text(cluster.run("k3d", "kubeconfig", "get", cluster.name))
        cluster.run("k3d", "image", "import", "--cluster", cluster.name, IMAGE)
        yield cluster
    finally:
        cluster.run("k3d", "cluster", "delete", cluster.name)
        assert _hash() == before, "~/.kube/config was changed"


@pytest.fixture
def cluster(tmp_path: Path) -> Iterator[Cluster]:
    with temporary_cluster(tmp_path) as cluster:
        yield cluster


def container(name: str, *command: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "image": IMAGE, "command": [PYTHON, *command], **extra}


def workload(kind: str, app: str, pod: dict[str, Any], **spec: Any) -> dict[str, Any]:
    if kind == "Deployment":
        spec["selector"] = {"matchLabels": {"app": app}}
    return {
        "apiVersion": "batch/v1" if kind == "Job" else "apps/v1",
        "kind": kind,
        "metadata": {"name": app},
        "spec": {**spec, "template": {"metadata": {"labels": {"app": app}}, "spec": pod}},
    }


def budget(name: str, namespace: str, labels: dict[str, str]) -> dict[str, Any]:
    return {
        "apiVersion": "policy/v1",
        "kind": "PodDisruptionBudget",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"minAvailable": 1, "selector": {"matchLabels": labels}},
    }


def manifests(cluster: Cluster) -> str:
    web = container(
        "web", "-m", "http.server", "8000", "--directory", "/app/.venv/bin",
        readinessProbe={"httpGet": {"path": "/", "port": 8000}, "initialDelaySeconds": 3},
        # The usual advice for any service: let load balancers forget the pod first.
        lifecycle={"preStop": {"sleep": {"seconds": 3}}},
    )  # fmt: skip
    # Both web pods start on the spot node. "Preferred" lets them move later.
    prefer_spot = {
        "nodeAffinity": {
            "preferredDuringSchedulingIgnoredDuringExecution": [
                {
                    "weight": 100,
                    "preference": {
                        "matchExpressions": [
                            {
                                "key": "kubernetes.io/hostname",
                                "operator": "In",
                                "values": [cluster.spot],
                            }
                        ]
                    },
                }
            ]
        }
    }
    sleep = container("work", "-c", "import time; time.sleep(600)")
    objects = [
        workload(
            "Deployment", "web", replicas=2,
            pod={
                "containers": [web],
                "affinity": prefer_spot,
                "terminationGracePeriodSeconds": 5,
            },
        ),
        workload(
            "Job", "batch",
            pod={"containers": [sleep], "nodeName": cluster.spot, "restartPolicy": "Never"},
        ),
        workload(
            "Deployment", "client", replicas=1,
            pod={
                "containers": [container("client", "-c", CLIENT)],
                "nodeName": cluster.other,
                "terminationGracePeriodSeconds": 1,
            },
        ),
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "web"},
            "spec": {"selector": {"app": "web"}, "ports": [{"port": 8000}]},
        },
        budget("web", "default", {"app": "web"}),
        budget("coredns", "kube-system", {"k8s-app": "kube-dns"}),
    ]  # fmt: skip
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": objects})


def requests(cluster: Cluster) -> tuple[int, int]:
    log = cluster.run("kubectl", "logs", "deployment/client", "--tail=1").split()
    return (int(log[1]), int(log[2])) if log[:1] == ["total"] else (0, 0)


def prepare(cluster: Cluster) -> None:
    """Start the service on the node that will be emptied, the client and the rotator."""
    cluster.run("kubectl", "apply", "-f", "-", stdin=manifests(cluster))
    # k3s runs one DNS pod that stops at once. Give it what every service needs to move without
    # errors: a second replica, a budget (see manifests) and a pause before it stops.
    pause = {"name": "coredns", "lifecycle": {"preStop": {"sleep": {"seconds": 5}}}}
    dns_spec = {"replicas": 2, "template": {"spec": {"containers": [pause]}}}
    dns = ("kubectl", "-n", "kube-system")
    wait_until("DNS exists", lambda: cluster.items("deployments", "-n", "kube-system"))
    cluster.run(*dns, "patch", "deployment/coredns", "-p", json.dumps({"spec": dns_spec}))
    cluster.run(*dns, "rollout", "status", "deployment/coredns", "--timeout=90s")
    wait_until("web is on the spot node", lambda: cluster.nodes_of("web") == [cluster.spot] * 2)
    wait_until("batch is running", lambda: cluster.nodes_of("batch") == [cluster.spot])

    repository, _, tag = IMAGE.rpartition(":")
    cluster.run(
        "helm", "install", "spot-node-rotator", str(REPO / "chart"),
        "--namespace", "rotator", "--create-namespace", "--wait", "--timeout", "90s",
        "--set", f"image.repository={repository},image.tag={tag},image.pullPolicy=Never",
        "--set", "maxAgeHours=0.001,interval=1",
        "--set-string", r"selector=test/spot=true",
    )  # fmt: skip
    wait_until("client gets answers", lambda: requests(cluster)[0] > 20)


def test_service_keeps_working_while_its_node_is_emptied(cluster: Cluster) -> None:
    prepare(cluster)
    ok_before, failed_before = requests(cluster)

    cluster.run("kubectl", "label", "node", cluster.spot, "test/spot=true")
    wait_until(
        "web moved to other nodes",
        lambda: len(nodes := cluster.nodes_of("web")) == 2 and cluster.spot not in nodes,
    )
    time.sleep(5)  # the old pods finish

    ok, failed = requests(cluster)
    print(cluster.run("kubectl", "-n", "rotator", "logs", "deployment/spot-node-rotator"))
    log = cluster.run("kubectl", "logs", "deployment/client").splitlines()
    print("\n".join(line for line in log if line.startswith("error")))
    print(f"requests during the move: {ok - ok_before} ok, {failed - failed_before} failed")
    assert ok > ok_before
    assert failed == failed_before
    cordoned = {
        node["metadata"]["name"]
        for node in cluster.items("nodes")
        if node["spec"].get("unschedulable")
    }
    assert cordoned == {cluster.spot}
    assert cluster.nodes_of("batch") == [cluster.spot], "a Job must be left to finish"
