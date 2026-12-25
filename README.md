# spot-node-rotator

[![CI](https://github.com/filimonovadm/spot-node-rotator/actions/workflows/ci.yml/badge.svg)](https://github.com/filimonovadm/spot-node-rotator/actions/workflows/ci.yml)

**Use cheap spot nodes in Kubernetes without broken requests.**
This controller moves pods off a spot node before the cloud stops it.

![Two web pods move to another node, and no request fails](docs/demo.gif)

The [live test](tests/e2e/test_rotation.py) runs in CI: a service gets hundreds of requests while its
node is emptied. The test fails if **one** request fails.

## The problem

Spot nodes (Yandex Cloud calls them "preemptible") are much cheaper than normal nodes. But when the
cloud stops a node, users see errors. So teams go back to normal nodes and pay more.

## Why it happens

- Yandex Cloud stops every spot machine
  [after 24 hours or earlier](https://yandex.cloud/en/docs/compute/concepts/preemptible-vm).
- When a node shuts down, Kubernetes can still send requests to its pods. This is a
  [known open bug](https://github.com/kubernetes/kubernetes/issues/116965).
- A normal pod eviction does not have this bug. But nobody evicts the pods in time.

## The solution

The controller does it in time:

1. It finds a spot node that is 20 hours old.
2. It closes the node for new pods.
3. It evicts the pods and respects every PodDisruptionBudget.
4. The cluster autoscaler adds a new node if pods need one, and removes the empty node.
5. Then the next node. One at a time.

Some pods are not evicted. They can use the time that is left to finish:

- pods of a Job;
- pods without a controller, because nothing would create them again;
- pods with the annotation `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"`.

It uses only the Kubernetes API. It needs no cloud keys. It is made for Yandex Managed Kubernetes and
its built-in autoscaler. For other clouds, change the node label and the age.

## Try it

You need Docker, [uv](https://docs.astral.sh/uv/), k3d, kubectl and Helm.

```sh
make demo   # the picture above: creates a small local cluster and deletes it at the end
make e2e    # the same as a test
```

## Install

Start with a dry run. It changes nothing and writes to the log what it would do. Every line has the
mark `DRY RUN`.

```sh
helm install spot-node-rotator oci://ghcr.io/filimonovadm/charts/spot-node-rotator \
  --version 0.1.0 -n spot-node-rotator --create-namespace --set dryRun=true
```

Read the log. If you like the plan, turn it on:

```sh
kubectl -n spot-node-rotator logs deployment/spot-node-rotator
helm upgrade spot-node-rotator oci://ghcr.io/filimonovadm/charts/spot-node-rotator \
  --version 0.1.0 -n spot-node-rotator --set dryRun=false
```

All settings are in [values.yaml](chart/values.yaml). To protect one node, add the annotation
`spot-node-rotator/skip: "true"`.

## Metrics

Port 8080, path `/metrics`. All names start with `spot_node_rotator_`.

| Metric | Meaning |
|---|---|
| `oldest_node_age_seconds` | Age of the oldest spot node. Alert if it is over 22 hours |
| `draining_nodes` | Nodes that are being emptied or are already empty |
| `rotations_total` | Nodes that the rotator started to empty |
| `evictions_total` | Evictions by `result`: `accepted`, `refused` by a budget, `failed` |
| `last_success_timestamp_seconds` | Time of the last loop without errors |

## Limits

- The cloud can stop a node early, without waiting for 24 hours. This controller cannot prevent that.
- To move without errors, a service needs two or more replicas, a PodDisruptionBudget and a short
  `preStop` pause. This includes the cluster DNS: our test failed until DNS had all three.
- Tested on k3d. Not tested in a real cloud yet.

## Inside

Python, strict types, unit tests, a live test in CI, a Helm chart with minimal rights, Prometheus
metrics, an image scan. The main logic is one file: [rotator.py](src/spot_node_rotator/rotator.py).

MIT license.
