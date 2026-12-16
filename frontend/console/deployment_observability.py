from decimal import Decimal

from kubernetes import client
from kubernetes.utils.quantity import parse_quantity

from . import k3


def _quantity(value):
    if value in (None, ""):
        return Decimal(0)
    return Decimal(str(parse_quantity(str(value))))


def deployment_resource_snapshot(namespace, deployment_name):
    """Return current aggregate pod usage and configured requests/limits."""
    k3.configure()
    deployment = k3.kube_app_api.read_namespaced_deployment(
        name=deployment_name, namespace=namespace, _request_timeout=8
    )
    selector = deployment.spec.selector.match_labels or {}
    if not selector:
        return {
            "available": True,
            "sampled_at": None,
            "pod_count": 0,
            "cpu_millicores": 0,
            "memory_bytes": 0,
            "cpu_request_millicores": 0,
            "memory_request_bytes": 0,
            "cpu_limit_millicores": 0,
            "memory_limit_bytes": 0,
        }

    label_selector = ",".join(f"{key}={value}" for key, value in selector.items())
    metrics_api = client.CustomObjectsApi(k3.kube_core_api.api_client)
    metrics = metrics_api.list_namespaced_custom_object(
        group="metrics.k8s.io",
        version="v1beta1",
        namespace=namespace,
        plural="pods",
        label_selector=label_selector,
        _request_timeout=8,
    )

    totals, pod_count = aggregate_usage(deployment, metrics.get("items", []))
    metric_pods = metrics.get("items", [])
    sampled_at = metric_pods[0].get("timestamp") if metric_pods else None
    return {
        "available": True,
        "sampled_at": sampled_at,
        "pod_count": pod_count,
        **{key: int(value) for key, value in totals.items()},
    }


def aggregate_usage(deployment, metric_pods):
    """Sum usage and the matching requests/limits over a deployment's pod metrics.

    Returns ``(totals, pod_count)``; totals are Decimals in millicores and bytes.
    """
    containers_by_name = {
        container.name: container
        for container in (deployment.spec.template.spec.containers or [])
    }
    totals = {
        "cpu_millicores": Decimal(0),
        "memory_bytes": Decimal(0),
        "cpu_request_millicores": Decimal(0),
        "memory_request_bytes": Decimal(0),
        "cpu_limit_millicores": Decimal(0),
        "memory_limit_bytes": Decimal(0),
    }
    pod_count = 0
    for pod in metric_pods:
        pod_count += 1
        for metric_container in pod.get("containers", []):
            usage = metric_container.get("usage") or {}
            totals["cpu_millicores"] += _quantity(usage.get("cpu")) * 1000
            totals["memory_bytes"] += _quantity(usage.get("memory"))
            container = containers_by_name.get(metric_container.get("name"))
            if not container:
                continue
            resources = container.resources
            requests = getattr(resources, "requests", None) or {}
            limits = getattr(resources, "limits", None) or {}
            totals["cpu_request_millicores"] += _quantity(requests.get("cpu")) * 1000
            totals["memory_request_bytes"] += _quantity(requests.get("memory"))
            totals["cpu_limit_millicores"] += _quantity(limits.get("cpu")) * 1000
            totals["memory_limit_bytes"] += _quantity(limits.get("memory"))
    return totals, pod_count
