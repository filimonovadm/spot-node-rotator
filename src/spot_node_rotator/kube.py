"""Kubernetes API access."""

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from kubernetes import client, config

from spot_node_rotator.model import Node, Pod
from spot_node_rotator.rotator import EvictionError

REQUEST_TIMEOUT = 30


class KubeClient:
    def __init__(self, api: Any, selector: str) -> None:
        self._api = api
        self._selector = selector

    @classmethod
    def connect(cls, kubeconfig: Path | None, selector: str) -> KubeClient:
        """Use the given kubeconfig or the service account.

        The default kubeconfig is never used.
        """
        if kubeconfig is not None:
            api = config.new_client_from_config(
                str(kubeconfig), persist_config=False)
        else:
            in_cluster = client.Configuration()
            config.load_incluster_config(client_configuration=in_cluster)
            api = client.ApiClient(in_cluster)
        return cls(client.CoreV1Api(api), selector)

    def nodes(self) -> list[Node]:
        items = self._list(self._api.list_node, label_selector=self._selector)
        return [
            Node.from_api(item)
            for item in items
        ]

    def pods(self) -> list[Pod]:
        return [
            Pod.from_api(item)
            for item in self._list(self._api.list_pod_for_all_namespaces)
        ]

    def patch_node(
            self,
            name: str,
            annotations: Mapping[str, str | None],
            unschedulable: bool | None = None,
    ) -> None:
        body: dict[str, Any] = {'metadata': {'annotations': dict(annotations)}}
        if unschedulable is not None:
            body['spec'] = {'unschedulable': unschedulable}
        self._api.patch_node(name, body, _request_timeout=REQUEST_TIMEOUT)

    def evict(self, pod: Pod) -> bool:
        body = {
            'apiVersion': 'policy/v1',
            'kind': 'Eviction',
            'metadata': {'name': pod.name, 'namespace': pod.namespace},
            # Do not evict a new pod that got the same name, as
            # StatefulSet pods do.
            'deleteOptions': {'preconditions': {'uid': pod.uid}},
        }
        try:
            self._api.create_namespaced_pod_eviction(
                pod.name,
                pod.namespace,
                body,
                _request_timeout=REQUEST_TIMEOUT,
            )
        except client.ApiException as error:
            if error.status == 429:  # a PodDisruptionBudget says "not now"
                return False
            if error.status not in (404, 409):  # already gone or replaced
                raise EvictionError(_reason(error)) from error
        return True

    @staticmethod
    def _list(
            method: Callable[..., Any],
            **options: str,
    ) -> list[dict[str, Any]]:
        response = method(
            _preload_content=False,
            _request_timeout=REQUEST_TIMEOUT,
            **options,
        )
        items: list[dict[str, Any]] = json.loads(response.data)['items']
        return items


def _reason(error: client.ApiException) -> str:
    try:
        return f'{error.status} {json.loads(error.body or "")["message"]}'
    except KeyError, TypeError, ValueError:
        return f'{error.status} {error.reason}'
