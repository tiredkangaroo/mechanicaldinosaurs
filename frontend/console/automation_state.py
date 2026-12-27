"""The deployment state the automation engine watches (GET /internal/automations/state/).

The engine compares one snapshot with the next to see status changes, restarts,
rollouts and threshold crossings, so every field here is something a trigger or a
condition can use. Keep it in step with DeploymentState in automation-engine/state.go.
"""

import logging
from concurrent.futures import ThreadPoolExecutor

from kubernetes import client

from . import k3
from .deployment_observability import aggregate_usage
from .deployment_sync import check_http_health, deployment_for_service, deployment_status
from .models import Deployment

logger = logging.getLogger(__name__)

MIB = 1024 * 1024


def _labels_match(selector, labels):
    return bool(selector) and all((labels or {}).get(k) == v for k, v in selector.items())


def _percent(part, whole):
    return round(float(part) * 100 / float(whole), 2) if whole else None


def _rollout_state(deployment):
    status = deployment.status
    for condition in status.conditions or []:
        if condition.type == "Progressing" and condition.reason == "ProgressDeadlineExceeded":
            return "failed"
    desired = deployment.spec.replicas or 0
    done = (
        (status.observed_generation or 0) >= (deployment.metadata.generation or 0)
        and (status.updated_replicas or 0) == desired
        and (status.available_replicas or 0) == desired
        and (status.replicas or 0) == desired
    )
    return "complete" if done else "progressing"


def _pod_health(pods):
    """Total restarts, the reason the most recent container exit, and crash-looping."""
    restarts, crash_looping = 0, False
    last_reason, last_finished = "", None
    for pod in pods:
        for status in (pod.status.container_statuses or []) if pod.status else []:
            restarts += status.restart_count or 0
            waiting = getattr(status.state, "waiting", None) if status.state else None
            if waiting is not None and waiting.reason == "CrashLoopBackOff":
                crash_looping = True
            terminated = getattr(status.last_state, "terminated", None) if status.last_state else None
            if terminated is not None and terminated.finished_at is not None:
                if last_finished is None or terminated.finished_at > last_finished:
                    last_finished, last_reason = terminated.finished_at, terminated.reason or ""
    return restarts, last_reason, crash_looping


def _health_checks(deployments):
    """Run every configured HTTP health check in parallel: (namespace, name) -> bool."""
    urls = {
        (record.namespace, record.name): record.health_check_url
        for record in Deployment.objects.exclude(health_check_url="")
    }
    keys = [
        (d.metadata.namespace, d.metadata.name)
        for d in deployments
        if urls.get((d.metadata.namespace, d.metadata.name))
    ]
    if not keys:
        return {}
    with ThreadPoolExecutor(max_workers=min(16, len(keys))) as pool:
        results = pool.map(lambda key: check_http_health(urls[key]), keys)
        return dict(zip(keys, results))


def deployment_snapshot(deployment, pods, metric_pods, health_check_healthy):
    desired = deployment.spec.replicas or 0
    ready = deployment.status.ready_replicas or 0
    current = deployment.status.replicas or 0
    containers = deployment.spec.template.spec.containers or []
    restarts, last_reason, crash_looping = _pod_health(pods)

    metrics = {
        "ready_replicas": float(ready),
        "unavailable_replicas": float(max(desired - ready, 0)),
        "cpu_millicores": None, "memory_mib": None,
        "cpu_percent_of_request": None, "cpu_percent_of_limit": None,
        "memory_percent_of_request": None, "memory_percent_of_limit": None,
    }
    usage = None  # what the engine records for the usage charts
    if metric_pods is not None:
        totals, pod_count = aggregate_usage(deployment, metric_pods)
        if pod_count:
            usage = {"pod_count": pod_count, **{key: float(value) for key, value in totals.items()}}
            metrics.update({
                "cpu_millicores": float(totals["cpu_millicores"]),
                "memory_mib": round(float(totals["memory_bytes"]) / MIB, 2),
                "cpu_percent_of_request": _percent(totals["cpu_millicores"], totals["cpu_request_millicores"]),
                "cpu_percent_of_limit": _percent(totals["cpu_millicores"], totals["cpu_limit_millicores"]),
                "memory_percent_of_request": _percent(totals["memory_bytes"], totals["memory_request_bytes"]),
                "memory_percent_of_limit": _percent(totals["memory_bytes"], totals["memory_limit_bytes"]),
            })

    return {
        "namespace": deployment.metadata.namespace,
        "deployment": deployment.metadata.name,
        "status": deployment_status(desired, ready, current, health_check_healthy=health_check_healthy),
        "image": containers[0].image if containers else "",
        "desired_replicas": desired,
        "ready_replicas": ready,
        "current_replicas": current,
        "unavailable_replicas": max(desired - ready, 0),
        "health_check": None if health_check_healthy is None else ("healthy" if health_check_healthy else "failing"),
        "restarts": restarts,
        "last_termination_reason": last_reason,
        "crash_looping": crash_looping,
        "rollout": _rollout_state(deployment),
        "metrics": metrics,
        "usage": usage,
    }


def _host_ports(service):
    """The ports where a Service is reachable on the machines' own addresses."""
    ports = service.spec.ports or []
    host_ports = {port.node_port for port in ports if port.node_port}
    if service.spec.type == "LoadBalancer":  # k3s opens the Service's own ports on every machine
        host_ports.update(port.port for port in ports)
    return sorted(host_ports)


def network_workloads():
    """Whose pods and addresses are whose, for the engine to name them in the network log."""
    k3.configure()
    deployments = k3.kube_app_api.list_deployment_for_all_namespaces(_request_timeout=8).items
    pods = k3.kube_core_api.list_pod_for_all_namespaces(_request_timeout=8).items
    services = k3.kube_core_api.list_service_for_all_namespaces(_request_timeout=8).items

    owners = []
    for pod in pods:
        namespace, name, kind = pod.metadata.namespace, pod.metadata.name, "pod"
        for deployment in deployments:
            if deployment.metadata.namespace == namespace and _labels_match(
                deployment.spec.selector.match_labels, pod.metadata.labels
            ):
                name, kind = deployment.metadata.name, "deployment"
                break
        owners.append({
            "uid": pod.metadata.uid, "kind": kind, "namespace": namespace, "name": name,
            # a pod on the host's network has the machine's own address
            "ip": "" if pod.spec.host_network else (pod.status.pod_ip or ""),
        })
    return {
        "pods": owners,
        "services": [
            {
                "ip": service.spec.cluster_ip, "namespace": service.metadata.namespace, "name": service.metadata.name,
                "host_ports": _host_ports(service),
                "deployment": deployment.metadata.name if (deployment := deployment_for_service(service, deployments)) else "",
            }
            for service in services if service.spec.cluster_ip not in (None, "", "None")
        ],
    }


def deployments_state():
    """Every deployment in the cluster, as the engine expects it."""
    k3.configure()
    deployments = k3.kube_app_api.list_deployment_for_all_namespaces(_request_timeout=10).items
    pods = k3.kube_core_api.list_pod_for_all_namespaces(_request_timeout=10).items
    try:
        metrics_api = client.CustomObjectsApi(k3.kube_core_api.api_client)
        metric_items = metrics_api.list_cluster_custom_object(
            group="metrics.k8s.io", version="v1beta1", plural="pods", _request_timeout=8,
        ).get("items", [])
    except Exception as error:  # no metrics server: usage metrics are unknown
        logger.info("pod metrics unavailable: %s", error)
        metric_items = None
    health = _health_checks(deployments)

    snapshots = []
    for deployment in deployments:
        namespace = deployment.metadata.namespace
        selector = deployment.spec.selector.match_labels or {}
        own_pods = [
            pod for pod in pods
            if pod.metadata.namespace == namespace and _labels_match(selector, pod.metadata.labels)
        ]
        own_metrics = None
        if metric_items is not None:
            own_metrics = [
                item for item in metric_items
                if item.get("metadata", {}).get("namespace") == namespace
                and _labels_match(selector, item.get("metadata", {}).get("labels"))
            ]
        snapshots.append(deployment_snapshot(
            deployment, own_pods, own_metrics, health.get((namespace, deployment.metadata.name)),
        ))
    return snapshots
