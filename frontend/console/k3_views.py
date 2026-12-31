import json
import re
import shlex
from datetime import datetime, timezone as dt_timezone
from urllib.parse import urlencode, urlparse

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import HttpResponse, redirect, render, reverse
from django.template.loader import render_to_string
from django.utils.html import format_html
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.http import require_GET, require_POST
from kubernetes import client
from kubernetes.client.rest import ApiException

from . import audit, k3
from .access import allowed, redirect_if_allowed
from .deployment_observability import deployment_resource_snapshot
from .deployment_sync import (
    check_http_health,
    deployment_status,
    service_for_deployment,
    validate_health_check_url,
)
from .image_inspect import architectures_of, image_problems, inspect_image
from .pull_secrets import image_pull_secrets
from .models import Deployment, Machine, RegistryCredential
from .ops import NotFound, OperationError
from .permissions import request_permissions
from .tunnels_views import (
    add_deployment_public_route,
    check_public_routes,
    deploy_route_options,
    public_routes_for_deployment,
)

DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
IMAGE_PULL_POLICIES = {"IfNotPresent", "Always", "Never"}
STRATEGIES = {"RollingUpdate", "Recreate"}
ENV_NAME = re.compile(r"[^=\s]+")


# --- input parsing ------------------------------------------------------------

def _api_error(error, verb):
    if isinstance(error, ApiException) and error.status == 404:
        return NotFound("Deployment not found.")
    return OperationError(f"error {verb} deployment: {error}", status=503)


def parse_port_mappings(value):
    """Accept "container:service,..." or a list of mappings.

    List items may be ``{"container_port": 8080, "service_port": 80}`` or
    ``[8080, 80]``. Returns a list of ``(container_port, service_port)``.
    """
    if value in (None, ""):
        return []
    if isinstance(value, str):
        items = []
        for mapping in value.split(","):
            if ":" not in mapping:
                raise OperationError(f"invalid port mapping: {mapping}")
            items.append(mapping.split(":", 1))
    elif isinstance(value, list):
        items = []
        for mapping in value:
            if isinstance(mapping, dict):
                items.append((mapping.get("container_port"), mapping.get("service_port")))
            elif isinstance(mapping, (list, tuple)) and len(mapping) == 2:
                items.append(tuple(mapping))
            else:
                raise OperationError(f"invalid port mapping: {mapping}")
    else:
        raise OperationError("ports must be a list of port mappings.")

    mappings = []
    seen = set()
    seen_service = set()
    for container_port, service_port in items:
        try:
            container_port = int(str(container_port).strip())
            service_port = int(str(service_port).strip())
        except (TypeError, ValueError):
            raise OperationError(f"invalid port mapping: {container_port}:{service_port}")
        if not 1 <= container_port <= 65535 or not 1 <= service_port <= 65535:
            raise OperationError("ports must be between 1 and 65535")
        if container_port in seen:
            raise OperationError(f"duplicate container port: {container_port}")
        if service_port in seen_service:
            raise OperationError(f"duplicate service port: {service_port}")
        seen.add(container_port)
        seen_service.add(service_port)
        mappings.append((container_port, service_port))
    return mappings


def parse_env(value, separator="\n"):
    """Accept "KEY=value" lines (or comma-separated pairs), a dict, or a list.

    Returns a list of ``(name, value)`` pairs.
    """
    if value in (None, ""):
        return []
    if isinstance(value, dict):
        pairs = [(str(k), "" if v is None else str(v)) for k, v in value.items()]
    elif isinstance(value, list):
        pairs = []
        for item in value:
            if not isinstance(item, dict) or "name" not in item:
                raise OperationError('env list items must look like {"name": "KEY", "value": "..."}')
            pairs.append((str(item["name"]), "" if item.get("value") is None else str(item.get("value"))))
    elif isinstance(value, str):
        pairs = []
        for line in value.split(separator):
            line = line.strip()
            if not line:
                continue
            if "=" not in line:
                raise OperationError(f"invalid environment variable: {line}")
            key, val = line.split("=", 1)
            pairs.append((key.strip(), val if separator == "\n" else val.strip()))
    else:
        raise OperationError("env must be an object of KEY: value pairs.")

    names = set()
    for name, _ in pairs:
        if not ENV_NAME.fullmatch(name) or name in names:
            raise OperationError(f"invalid or duplicate environment variable: {name}")
        names.add(name)
    return pairs


def parse_command(value, field="command"):
    """Accept a list of strings or a shell-quoted line. Returns a list, or None for the image's own."""
    if value in (None, "", []):
        return None
    if isinstance(value, str):
        try:
            value = shlex.split(value)
        except ValueError as error:
            raise OperationError(f"{field} can't be read: {str(error).lower()}")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise OperationError(f"{field} must be a list of strings.")
    return value or None


HEALTH_CHECK_TIMES = {  # field: (default, least)
    "interval_seconds": (10, 1), "timeout_seconds": (5, 1), "retries": (3, 1), "start_period_seconds": (0, 0),
}
HEALTH_CHECK_FIELDS = {
    "http": {"path", "port"}, "tcp": {"port"}, "command": {"command"},
}


def parse_health_check(value):
    """Validate the check that Kubernetes runs on each pod. Returns it with defaults, or None.

    ``{"type": "http", "path": "/health", "port": 8080}``, ``{"type": "tcp", "port": 5432}``
    or ``{"type": "command", "command": ["pg_isready"]}``, plus HEALTH_CHECK_TIMES and
    ``restart``: whether a container that keeps failing is restarted.
    """
    if value in (None, "", {}):
        return None
    if not isinstance(value, dict) or value.get("type") not in HEALTH_CHECK_FIELDS:
        raise OperationError("health_check.type must be http, tcp or command.")
    kind = value["type"]
    unknown = set(value) - HEALTH_CHECK_FIELDS[kind] - set(HEALTH_CHECK_TIMES) - {"type", "restart"}
    if unknown:
        raise OperationError(f"health_check can't have {', '.join(sorted(unknown))} with type {kind}.")
    check = {"type": kind}
    if "port" in HEALTH_CHECK_FIELDS[kind]:
        check["port"] = _positive_int(value.get("port"), "the health check's port")
        if check["port"] > 65535:
            raise OperationError("ports must be between 1 and 65535")
    if kind == "http":
        check["path"] = str(value.get("path") or "/").strip()
        if not check["path"].startswith("/") or any(char.isspace() for char in check["path"]):
            raise OperationError("the health check's path must start with / and have no spaces.")
    if kind == "command":
        check["command"] = parse_command(value.get("command"), "the health check's command")
        if not check["command"]:
            raise OperationError("the health check needs a command.")
    for field, (default, least) in HEALTH_CHECK_TIMES.items():
        given = value.get(field)
        try:
            check[field] = default if given in (None, "") else int(given)
        except (TypeError, ValueError):
            raise OperationError(f"health_check.{field} must be a whole number")
        if not least <= check[field] <= 86400:
            raise OperationError(f"health_check.{field} must be between {least} and 86400")
    if not isinstance(value.get("restart", False), bool):
        raise OperationError("health_check.restart must be true or false")
    check["restart"] = value.get("restart", False)
    return check


def health_check_probes(check):
    """The container's readiness and liveness probes for a check from parse_health_check."""
    if not check:
        return None, None

    def probe(delay):
        return client.V1Probe(
            http_get=client.V1HTTPGetAction(path=check["path"], port=check["port"]) if check["type"] == "http" else None,
            tcp_socket=client.V1TCPSocketAction(port=check["port"]) if check["type"] == "tcp" else None,
            _exec=client.V1ExecAction(command=check["command"]) if check["type"] == "command" else None,
            initial_delay_seconds=delay,
            period_seconds=check["interval_seconds"],
            timeout_seconds=check["timeout_seconds"],
            failure_threshold=check["retries"],
        )
    # only being restarted has to wait: a pod that isn't ready yet just gets no traffic
    return probe(None), probe(check["start_period_seconds"] or None) if check["restart"] else None


def describe_health_check(container):
    """The opposite of health_check_probes. Type "custom" is for probes made elsewhere that don't fit."""
    readiness = getattr(container, "readiness_probe", None)
    liveness = getattr(container, "liveness_probe", None)
    probe = readiness or liveness
    if not probe:
        return None
    check = {}
    http, tcp, command = (getattr(probe, name, None) for name in ("http_get", "tcp_socket", "_exec"))
    if http and isinstance(http.port, int):
        check = {"type": "http", "path": http.path or "/", "port": http.port}
    elif tcp and isinstance(tcp.port, int):
        check = {"type": "tcp", "port": tcp.port}
    elif command and command.command:
        check = {"type": "command", "command": list(command.command)}
    if not check:
        return {"type": "custom"}
    return {
        **check,
        "interval_seconds": probe.period_seconds or 10,
        "timeout_seconds": probe.timeout_seconds or 1,
        "retries": probe.failure_threshold or 3,
        "start_period_seconds": (liveness.initial_delay_seconds if liveness else None) or 0,
        "restart": bool(liveness),
    }


def _positive_int(value, field):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise OperationError(f"{field} must be a whole number")
    if number < 1:
        raise OperationError(f"{field} must be at least 1")
    return number


def _image(value):
    image = (value or "").strip()
    if not image or any(char.isspace() for char in image):
        raise OperationError("image must be set and must not contain whitespace")
    return image


def _pull_policy(value):
    policy = (value or "").strip() or None
    if policy not in IMAGE_PULL_POLICIES | {None}:
        raise OperationError("image pull policy must be IfNotPresent, Always or Never")
    return policy


def _health_check(value):
    try:
        return validate_health_check_url(value)
    except ValidationError as error:
        raise OperationError("; ".join(error.messages))


# --- shared operations (used by the UI views below and the JSON API) -------

def create_deployment(*, name, image, namespace="default", replicas=1, resources=None,
                      env=None, ports=None, expose_externally=False, image_pull_policy=None,
                      persistent_storage=None, health_check_url="",
                      command=None, args=None, health_check=None):
    """Create a Deployment (plus Service and PVC when asked). Returns its name.

    ``resources`` is ``{"requests": {"cpu", "memory"}, "limits": {...}}``,
    ``env`` a list of ``(name, value)``, ``ports`` a list of
    ``(container_port, service_port)`` and ``persistent_storage`` either None
    or ``{"size": "1Gi", "mount_path": "/data"}``. ``command`` and ``args`` replace
    the image's own (its ENTRYPOINT and CMD), and ``health_check`` is described at
    parse_health_check.
    """
    name = (name or "").lower().strip()
    namespace = (namespace or "default").strip()
    if not DNS_LABEL.fullmatch(name) or len(name) > 50:
        raise OperationError("name must be a lowercase DNS label (letters, digits and '-').")
    if not DNS_LABEL.fullmatch(namespace):
        raise OperationError("namespace must be a lowercase DNS label.")
    image = _image(image)
    replicas = _positive_int(replicas, "replicas")
    image_pull_policy = _pull_policy(image_pull_policy)
    health_check_url = _health_check(health_check_url)
    command, args = parse_command(command), parse_command(args, "args")
    readiness_probe, liveness_probe = health_check_probes(parse_health_check(health_check))
    env = env or []
    ports = ports or []
    resources = resources or {}
    if persistent_storage and not (
        persistent_storage.get("size") and (persistent_storage.get("mount_path") or "").startswith("/")
    ):
        raise OperationError("persistent storage needs a size (e.g. 1Gi) and an absolute mount path.")

    k3.configure()
    pull_secrets = image_pull_secrets(namespace, [image])  # before anything else is created
    container_ports = [client.V1ContainerPort(container_port=c_port) for c_port, _ in ports]
    service_ports = [
        client.V1ServicePort(name=f"port-{c_port}", port=s_port, target_port=c_port)
        for c_port, s_port in ports
    ]
    requests_ = {k: v for k, v in (resources.get("requests") or {}).items() if v}
    limits = {k: v for k, v in (resources.get("limits") or {}).items() if v}

    volume_mounts = []
    pod_volumes = []
    if persistent_storage:
        pvc_name = f"{name}-pvc"
        pvc = client.V1PersistentVolumeClaim(
            metadata=client.V1ObjectMeta(name=pvc_name),
            spec=client.V1PersistentVolumeClaimSpec(
                access_modes=["ReadWriteOnce"],
                resources=client.V1VolumeResourceRequirements(
                    requests={"storage": persistent_storage["size"]}
                ),
            ),
        )
        try:
            k3.kube_core_api.create_namespaced_persistent_volume_claim(namespace=namespace, body=pvc)
        except ApiException as e:
            if e.status != 409:  # an existing claim is reused
                raise OperationError(f"error creating persistent volume claim: {e}", status=503)
        volume_mounts.append(client.V1VolumeMount(
            name="persistent-volume-storage", mount_path=persistent_storage["mount_path"],
        ))
        pod_volumes.append(client.V1Volume(
            name="persistent-volume-storage",
            persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(claim_name=pvc_name),
        ))

    container = client.V1Container(
        name=f"{name}-container",
        image=image,
        command=command,
        args=args,
        readiness_probe=readiness_probe,
        liveness_probe=liveness_probe,
        ports=container_ports or None,
        env=[client.V1EnvVar(name=k, value=v) for k, v in env] or None,
        resources=client.V1ResourceRequirements(requests=requests_ or None, limits=limits or None),
        image_pull_policy=image_pull_policy,
        volume_mounts=volume_mounts or None,
    )
    deployment_name = f"{name}-deployment"
    deployment = client.V1Deployment(
        api_version="apps/v1",
        kind="Deployment",
        metadata=client.V1ObjectMeta(name=deployment_name),
        spec=client.V1DeploymentSpec(
            replicas=replicas,
            selector=client.V1LabelSelector(match_labels={"app": name}),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels={"app": name}),
                spec=client.V1PodSpec(
                    containers=[container], volumes=pod_volumes or None, image_pull_secrets=pull_secrets,
                ),
            ),
        ),
    )
    try:
        k3.kube_app_api.create_namespaced_deployment(namespace=namespace, body=deployment)
    except ApiException as e:
        status = 409 if e.status == 409 else 503
        raise OperationError(f"error creating deployment: {e}", status=status)

    if service_ports:
        service = client.V1Service(
            api_version="v1",
            kind="Service",
            metadata=client.V1ObjectMeta(name=f"{name}-service"),
            spec=client.V1ServiceSpec(
                selector={"app": name},
                ports=service_ports,
                type="LoadBalancer" if expose_externally else "ClusterIP",
            ),
        )
        try:
            k3.kube_core_api.create_namespaced_service(namespace=namespace, body=service)
        except ApiException as e:
            raise OperationError(f"error creating service: {e}", status=503)

    try:
        Deployment.objects.update_or_create(
            namespace=namespace,
            name=deployment_name,
            defaults={
                "replicas_desired": replicas,
                "service_name": f"{name}-service" if service_ports else None,
                "health_check_url": health_check_url,
            },
        )
    except Exception as e:
        print(f"error creating deployment record in db: {str(e)}")
    return namespace, deployment_name


def _waiting(status):
    """Why a pod's containers don't start, or None. Being started isn't a reason."""
    for container in [
        *(getattr(status, "init_container_statuses", None) or []), *(status.container_statuses or []),
    ]:
        waiting = getattr(getattr(container, "state", None), "waiting", None)
        if waiting and waiting.reason not in (None, "ContainerCreating", "PodInitializing"):
            return {
                "reason": waiting.reason, "message": waiting.message or "",
                "image_pull": waiting.reason in ("ErrImagePull", "ImagePullBackOff"),
            }
    return None


def deployment_details(namespace, deployment_name, request=None):
    """Everything the deployment page shows, as plain data."""
    k3.configure()
    try:
        deployment = k3.kube_app_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
    except ApiException as e:
        raise _api_error(e, "fetching")

    desired_replicas = deployment.spec.replicas or 0
    ready_replicas = deployment.status.ready_replicas or 0
    running_replicas = deployment.status.replicas or 0
    record = Deployment.objects.filter(namespace=namespace, name=deployment_name).first()
    health_check_url = record.health_check_url if record else ""
    health_check_healthy = check_http_health(health_check_url)

    deploy_data = {
        "name": deployment.metadata.name,
        "namespace": deployment.metadata.namespace,
        "status": deployment_status(
            desired_replicas, ready_replicas, running_replicas,
            health_check_healthy=health_check_healthy,
        ),
        "strategy": deployment.spec.strategy.type if deployment.spec.strategy else "RollingUpdate",
        "replicas_desired": desired_replicas,
        "replicas_ready": ready_replicas,
        "replicas_updated": deployment.status.updated_replicas or 0,
        "replicas_available": deployment.status.available_replicas or 0,
        "replicas_running": running_replicas,
        "labels": deployment.metadata.labels or {},
        "created_at": deployment.metadata.creation_timestamp,
        "health_check_url": health_check_url,
        "health_check_healthy": health_check_healthy,
    }

    containers = []
    for c in deployment.spec.template.spec.containers or []:
        env_map = {}
        for env_var in c.env or []:
            if env_var.value is not None:
                env_map[env_var.name] = env_var.value
            elif env_var.value_from:
                env_map[env_var.name] = "[Value From Source]"
        containers.append({
            "name": c.name,
            "command": c.command,
            "args": c.args,
            "command_text": shlex.join(c.command or []),
            "args_text": shlex.join(c.args or []),
            "health_check": describe_health_check(c),
            "image": c.image,
            "ports": c.ports,
            "env_from": c.env_from,
            "env": env_map,
            "image_pull_policy": c.image_pull_policy,
            "restart_policy": c.restart_policy,
            "resources": {
                "requests": getattr(c.resources, 'requests', {}) or {},
                "limits": getattr(c.resources, 'limits', {}) or {},
            },
            "env_text": "\n".join(
                f"{env_var.name}={env_var.value}"
                for env_var in (c.env or [])
                if env_var.value is not None
            ),
            "volume_mounts": c.volume_mounts,
        })

    service_ports = []
    service_cluster_ip = None
    service_name = None
    try:
        services = k3.kube_core_api.list_namespaced_service(namespace=namespace).items
        service_name = service_for_deployment(deployment, services)
        if service_name:
            service = k3.kube_core_api.read_namespaced_service(name=service_name, namespace=namespace)
            if service and service.spec:
                service_cluster_ip = service.spec.cluster_ip
                service_ports = [
                    {"name": p.name, "port": p.port, "target_port": p.target_port}
                    for p in (service.spec.ports or [])
                ]
    except ApiException as e:
        print("error fetching service for deployment: " + str(e))

    public_routes, public_routes_status = public_routes_for_deployment(request, namespace, deployment_name)
    for port in service_ports:
        port["public_routes"] = public_routes.get(port["port"], [])

    machine_aliases = {}
    for machine in Machine.objects.all():
        machine_aliases[machine.name.casefold()] = machine.name
        machine_host = urlparse(f"//{machine.hostport}").hostname
        if machine_host:
            machine_aliases[machine_host.casefold()] = machine.name

    node_machine_names = {}
    architectures = {}
    try:
        nodes = k3.kube_core_api.list_node().items
        architectures = architectures_of(nodes)
        for node in nodes:
            node_identifiers = {
                (node.metadata.name or "").casefold(),
                ((node.metadata.labels or {}).get("kubernetes.io/hostname") or "").casefold(),
            }
            node_identifiers.update(
                address.address.casefold()
                for address in (node.status.addresses or [])
                if address.address
            )
            for identifier in node_identifiers:
                machine_name = machine_aliases.get(identifier)
                if machine_name:
                    node_machine_names[node.metadata.name] = machine_name
                    break
    except Exception as e:
        print("error matching Kubernetes nodes to machines: " + str(e))

    pods = []
    selector_labels = deployment.spec.selector.match_labels
    if selector_labels:
        selector_str = ",".join(f"{k}={v}" for k, v in selector_labels.items())
        try:
            managed_pods = k3.kube_core_api.list_namespaced_pod(namespace=namespace, label_selector=selector_str)
        except ApiException as e:
            raise _api_error(e, "fetching pods for")
        for pod in managed_pods.items:
            pods.append({
                "name": pod.metadata.name,
                "status": pod.status.phase,
                "ip": pod.status.pod_ip,
                "node": pod.spec.node_name,
                "node_machine_name": node_machine_names.get(
                    pod.spec.node_name,
                    machine_aliases.get((pod.spec.node_name or "").casefold()),
                ),
                "restarts": sum(c.restart_count for c in pod.status.container_statuses)
                if pod.status.container_statuses else 0,
                "created_at": pod.metadata.creation_timestamp,
                "volumes": pod.spec.volumes,
                "waiting": _waiting(pod.status),
            })

    # An image without a version for the nodes only shows as "can't pull image" (or as a
    # crash), so look for that when something isn't running.
    problems = []
    if desired_replicas and ready_replicas < desired_replicas:
        pod_spec = deployment.spec.template.spec
        problems = image_problems(
            [c.image for c in [*(pod_spec.init_containers or []), *(pod_spec.containers or [])]], architectures,
        )

    return {
        "deployment": deploy_data,
        "image_problems": problems,
        "containers": containers,
        "service_name": service_name,
        "service_ports": service_ports,
        "service_cluster_ip": service_cluster_ip,
        "public_routes_status": public_routes_status,
        "pods": pods,
    }


def _pull_secrets_of(namespace, deployment, image=None, required=False):
    """The ``imagePullSecrets`` that a deployment is missing for its images, or None.
    ``image`` is what its first container is about to run."""
    if not RegistryCredential.objects.exists():
        return None
    pod_spec = deployment.spec.template.spec
    first, *others = pod_spec.containers
    images = [image or first.image, *(c.image for c in [*others, *(pod_spec.init_containers or [])])]
    return image_pull_secrets(namespace, images, pod_spec.image_pull_secrets, required=required)


def update_deployment_spec(namespace, deployment_name, changes):
    """Update the first container (and its Service ports) of a deployment.

    Keys absent from ``changes`` are left as they are:
    ``replicas``, ``strategy``, ``image``, ``image_pull_policy``,
    ``resources`` (``{"requests": {"cpu": ..}, "limits": {..}}``; an empty
    value removes that entry), ``ports`` (list of ``(container, service)``;
    an empty list removes the Service), ``env`` (list of ``(name, value)``;
    replaces every literal variable, keeping Secret/ConfigMap-sourced ones),
    ``command`` and ``args`` (empty for the image's own) and ``health_check``
    (see parse_health_check; empty removes it).
    """
    k3.configure()
    try:
        deployment = k3.kube_app_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
    except ApiException as e:
        raise _api_error(e, "updating")

    containers = deployment.spec.template.spec.containers or []
    if not containers:
        raise OperationError("deployment has no containers to update")
    container = containers[0]
    current_strategy = getattr(deployment.spec, "strategy", None)
    current_strategy_type = getattr(current_strategy, "type", None) or "RollingUpdate"

    if changes.get("replicas") not in (None, ""):
        replicas = _positive_int(changes["replicas"], "replicas")
    else:
        replicas = deployment.spec.replicas if deployment.spec.replicas is not None else 1

    strategy_type = str(changes.get("strategy") or current_strategy_type).strip()
    if strategy_type not in STRATEGIES:
        raise OperationError("strategy must be RollingUpdate or Recreate")

    current_resources = getattr(container, "resources", None)
    resource_requests = dict(getattr(current_resources, "requests", None) or {})
    resource_limits = dict(getattr(current_resources, "limits", None) or {})
    resource_changes = changes.get("resources") or {}
    for section, target in (("requests", resource_requests), ("limits", resource_limits)):
        for key, value in (resource_changes.get(section) or {}).items():
            if key not in {"cpu", "memory"}:
                raise OperationError("resources may only set cpu and memory")
            value = (str(value).strip() if value is not None else "")
            if value:
                target[key] = value
            else:
                target.pop(key, None)

    image = _image(changes["image"]) if changes.get("image") else container.image
    if "image_pull_policy" in changes:
        image_pull_policy = _pull_policy(changes["image_pull_policy"])
    else:
        image_pull_policy = container.image_pull_policy or None

    api_client = client.ApiClient()
    container_patch = api_client.sanitize_for_serialization(container)
    container_patch.update({
        "image": image,
        "imagePullPolicy": image_pull_policy,
        "resources": {
            "requests": resource_requests or None,
            "limits": resource_limits or None,
        },
    })

    for field in ("command", "args"):
        if field in changes:
            container_patch.pop(field, None)
            if value := parse_command(changes[field], field):
                container_patch[field] = value
    if "health_check" in changes:
        check = parse_health_check(changes["health_check"])
        # left alone if it's the same, as probes made elsewhere can have more settings
        if check != describe_health_check(container):
            for field, probe in zip(("readinessProbe", "livenessProbe"), health_check_probes(check)):
                container_patch.pop(field, None)
                if probe:
                    container_patch[field] = api_client.sanitize_for_serialization(probe)

    ports = changes.get("ports")
    if ports is not None:
        container_patch["ports"] = [
            {"containerPort": c_port, "protocol": "TCP"} for c_port, _ in ports
        ]

    env = changes.get("env")
    if env is not None:
        env_names = {name for name, _ in env}
        new_env = [client.V1EnvVar(name=name, value=value) for name, value in env]
        # Keep variables sourced from Secrets/ConfigMaps unless the caller
        # explicitly replaced that variable with a literal value.
        for existing_env in container.env or []:
            if existing_env.value_from and existing_env.name not in env_names:
                new_env.append(client.V1EnvVar(name=existing_env.name, value_from=existing_env.value_from))
        container_patch["env"] = api_client.sanitize_for_serialization(new_env)

    strategy_patch = {"type": strategy_type}
    if strategy_type == "Recreate":
        strategy_patch["rollingUpdate"] = None
    elif current_strategy_type == "Recreate":
        strategy_patch["rollingUpdate"] = {"maxSurge": "25%", "maxUnavailable": "25%"}
    elif getattr(current_strategy, "rolling_update", None) is not None:
        strategy_patch["rollingUpdate"] = api_client.sanitize_for_serialization(current_strategy.rolling_update)

    pod_patch = {"containers": [container_patch]}
    if changes.get("image"):
        # only then, as changing them starts new pods
        pull_secrets = _pull_secrets_of(
            namespace, deployment, image, required=image != container.image)
        if pull_secrets:
            pod_patch["imagePullSecrets"] = pull_secrets

    try:
        k3.kube_app_api.patch_namespaced_deployment(
            name=deployment_name,
            namespace=namespace,
            body={
                "spec": {
                    "replicas": replicas,
                    "strategy": strategy_patch,
                    "template": {"spec": pod_patch},
                }
            },
            _content_type="application/merge-patch+json",
        )

        services = k3.kube_core_api.list_namespaced_service(namespace=namespace).items
        service_name = service_for_deployment(deployment, services)
        if ports is not None:
            service = next((item for item in services if item.metadata.name == service_name), None)
            service_ports = [
                {"name": f"port-{c_port}", "port": s_port, "target_port": c_port, "protocol": "TCP"}
                for c_port, s_port in ports
            ]
            if service_ports:
                if service:
                    k3.kube_core_api.patch_namespaced_service(
                        name=service_name,
                        namespace=namespace,
                        body={"spec": {"ports": [
                            {
                                "name": port["name"],
                                "port": port["port"],
                                "targetPort": port["target_port"],
                                "protocol": port["protocol"],
                            }
                            for port in service_ports
                        ]}},
                        _content_type="application/merge-patch+json",
                    )
                else:
                    selector = deployment.spec.selector.match_labels or {}
                    name = deployment_name.removesuffix("-deployment")
                    k3.kube_core_api.create_namespaced_service(
                        namespace=namespace,
                        body=client.V1Service(
                            metadata=client.V1ObjectMeta(name=f"{name}-service"),
                            spec=client.V1ServiceSpec(
                                selector=selector,
                                ports=[client.V1ServicePort(**port) for port in service_ports],
                                type="ClusterIP",
                            ),
                        ),
                    )
                    service_name = f"{name}-service"
            elif service:
                k3.kube_core_api.delete_namespaced_service(name=service_name, namespace=namespace)
                service_name = None
    except ApiException as e:
        raise _api_error(e, "updating")

    record, _ = Deployment.objects.get_or_create(
        namespace=namespace,
        name=deployment_name,
        defaults={"replicas_desired": deployment.spec.replicas or 1, "service_name": service_name},
    )
    record.service_name = service_name
    record.replicas_desired = replicas
    record.save(update_fields=["service_name", "replicas_desired"])
    return record


def set_health_check(namespace, deployment_name, health_check_url):
    health_check_url = _health_check(health_check_url)
    record, _ = Deployment.objects.get_or_create(
        namespace=namespace,
        name=deployment_name,
        defaults={"replicas_desired": 1, "service_name": None},
    )
    record.health_check_url = health_check_url
    record.save(update_fields=["health_check_url"])
    return record


def stop_deployment_replicas(namespace, deployment_name):
    """Scale to zero, remembering the current replica count for start."""
    k3.configure()
    try:
        if not Deployment.objects.filter(namespace=namespace, name=deployment_name).exists():
            deployment = k3.kube_app_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
            Deployment.objects.create(
                namespace=namespace,
                name=deployment_name,
                replicas_desired=(deployment.spec.replicas or 0) or 1,
                service_name=None,
            )
        k3.kube_app_api.patch_namespaced_deployment_scale(
            name=deployment_name, namespace=namespace,
            body=client.V1Scale(spec=client.V1ScaleSpec(replicas=0)),
        )
    except ApiException as e:
        raise _api_error(e, "stopping")


def start_deployment_replicas(namespace, deployment_name):
    """Scale back to the replica count saved when it was stopped (default 1)."""
    k3.configure()
    record = Deployment.objects.filter(namespace=namespace, name=deployment_name).first()
    desired_replicas = record.replicas_desired if record and record.replicas_desired else 1
    try:
        k3.kube_app_api.patch_namespaced_deployment_scale(
            name=deployment_name, namespace=namespace,
            body=client.V1Scale(spec=client.V1ScaleSpec(replicas=desired_replicas)),
        )
    except ApiException as e:
        raise _api_error(e, "starting")
    return desired_replicas


def restart_deployment_pods(namespace, deployment_name):
    """Rolling restart, the same way ``kubectl rollout restart`` does it. The new pods also
    get the registry login for their images, if one was saved since."""
    k3.configure()
    restarted_at = datetime.now(dt_timezone.utc).isoformat().replace("+00:00", "Z")
    template = {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": restarted_at}}}
    try:
        if RegistryCredential.objects.exists():
            pull_secrets = _pull_secrets_of(namespace, k3.kube_app_api.read_namespaced_deployment(
                name=deployment_name, namespace=namespace))
            if pull_secrets:
                template["spec"] = {"imagePullSecrets": pull_secrets}
        k3.kube_app_api.patch_namespaced_deployment(
            name=deployment_name,
            namespace=namespace,
            body={"spec": {"template": template}},
        )
    except ApiException as e:
        raise _api_error(e, "restarting")
    return restarted_at


def delete_deployment_and_service(namespace, deployment_name):
    k3.configure()
    record = Deployment.objects.filter(namespace=namespace, name=deployment_name).first()
    service_name = record.service_name if record else None
    try:
        # Resolve the Service from its selector too, so deletion still works
        # when this deployment has not been recorded in the DB yet.
        kube_deployment = k3.kube_app_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
        matching_service = service_for_deployment(
            kube_deployment,
            k3.kube_core_api.list_namespaced_service(namespace=namespace).items,
        )
        if matching_service:
            service_name = matching_service
        k3.kube_app_api.delete_namespaced_deployment(name=deployment_name, namespace=namespace)
        if service_name:
            try:
                k3.kube_core_api.delete_namespaced_service(name=service_name, namespace=namespace)
            except ApiException as e:
                print(f"error deleting service for deployment: {str(e)}")
    except ApiException as e:
        raise _api_error(e, "deleting")
    if record is not None:
        record.delete()
    return service_name


def stream_pod_logs(namespace, pod_name, tail_lines=100, follow=True):
    """Yield pod log chunks (follows the log until the client disconnects)."""
    k3.configure()
    try:
        log_stream = k3.kube_core_api.read_namespaced_pod_log(
            name=pod_name,
            namespace=namespace,
            follow=follow,
            tail_lines=tail_lines,
            _preload_content=False,
        )
        for chunk in log_stream.stream(amt=1024):
            yield chunk
    except Exception as e:
        yield f"error: {str(e)}"


# --- UI views ---------------------------------------------------------------

def _error_response(request, error):
    audit.annotate(request, error=error.message)
    return HttpResponse(error.message, status=error.status)


def _health_check_from_form(post):
    """The fields of partials/health_check_fields.html, for parse_health_check."""
    kind = post.get("health_check_type", "none")
    if kind == "none":
        return None
    return {
        "type": kind,
        **{field: post.get(f"health_check_{field}", "") for field in HEALTH_CHECK_FIELDS.get(kind, ())},
        **{field: post.get(f"health_check_{field}", "") for field in HEALTH_CHECK_TIMES},
        "restart": post.get("health_check_restart") == "true",
    }


def _public_routes_from_form(post, ports):
    """The form's public addresses, and ports with those that only an address uses added."""
    try:
        routes = json.loads(post.get("public_routes") or "[]")
    except ValueError:
        routes = None
    if not isinstance(routes, list) or not all(isinstance(route, dict) for route in routes):
        raise OperationError("the public addresses couldn't be read")
    service_ports = dict(ports)
    for route in routes:
        port = _positive_int(route.get("port"), "a public address's port")
        service_ports.setdefault(port, port)
        route["service_port"] = service_ports[port]
    return routes, parse_port_mappings([list(mapping) for mapping in service_ports.items()])


def _deploy_from_form(request):
    """Create what the new deployment form describes. Returns the page to go to."""
    post = request.POST
    use_storage = post.get('use_persistent_storage') == 'true'
    routes, ports = _public_routes_from_form(post, parse_port_mappings(post.get('ports')))
    options = dict(
        name=post.get('name'),
        image=post.get('image'),
        replicas=post.get('replicas', 1),
        resources={
            "requests": {"cpu": post.get('cpuResourceRequest'), "memory": post.get('memoryResourceRequest')},
            "limits": {"cpu": post.get('cpuResourceLimit'), "memory": post.get('memoryResourceLimit')},
        },
        # The env editor submits KEY=value pairs joined by commas.
        env=parse_env(post.get('env_vars'), separator=","),
        ports=ports,
        expose_externally=post.get('expose_externally') == 'true',
        image_pull_policy=post.get('image_pull_policy'),
        persistent_storage={
            "size": post.get('storage_size'),
            "mount_path": post.get('storage_mount_path'),
        } if use_storage else None,
        health_check_url=post.get("health_check_url", ""),
        command=post.get("command"),
        args=post.get("args"),
        health_check=_health_check_from_form(post),
    )
    if routes:
        if "networks:create" not in request_permissions(request):
            raise OperationError("You don't have permission to create public addresses.", status=403)
        check_public_routes(routes)  # before anything is created
        # for the same hostname, the one without a path has to be there first
        routes.sort(key=lambda route: bool(route.get("path")))
    namespace, deployment_name = create_deployment(**options)

    hostnames, failures = [], []
    for route in routes:
        try:
            hostnames.append(add_deployment_public_route(namespace, deployment_name, route))
        except OperationError as error:
            # the deployment is there, so say what's missing on its page
            failures.append(error.message)
            messages.error(
                request, f"Could not create the public address {route.get('subdomain', '')}: {error.message}")
    audit.annotate(
        request, context={"deployment_name": deployment_name, "namespace": namespace},
        metadata={
            key: value for key, value in
            {"public_hostnames": hostnames, "public_address_errors": failures}.items() if value
        },
    )
    if not allowed(request, 'deployment_detail'):
        return reverse('index')
    return reverse('deployment_detail', kwargs={"namespace": namespace, "deployment_name": deployment_name})


@login_required
def deploy(request):
    if request.method != 'POST':
        return render(request, 'deploy.html')

    # The form is sent by deploy.js, which stays on the page to show what's wrong.
    wants_json = "application/json" in request.headers.get("Accept", "")
    try:
        url = _deploy_from_form(request)
    except OperationError as error:
        if not wants_json:
            return _error_response(request, error)
        audit.annotate(request, error=error.message)
        return JsonResponse({"error": error.message}, status=error.status)
    return JsonResponse({"url": url}, status=201) if wants_json else redirect(url)


@login_required
@never_cache
@require_GET
def deploy_image(request):
    """What the new deployment form fills in, and whether the nodes can run the image."""
    return JsonResponse(inspect_image(request.GET.get("image", "")))


@login_required
@never_cache
@require_GET
def deploy_routes(request):
    try:
        return JsonResponse(deploy_route_options())
    except OperationError as error:
        return JsonResponse({"error": error.message}, status=error.status)


@login_required
@never_cache
@require_GET
def deploy_address(request):
    """Whether a public address is still free."""
    try:
        return JsonResponse({"available": True, "hostname": check_public_routes([request.GET])[0]})
    except OperationError as error:
        return JsonResponse({"available": False, "error": error.message}, status=200 if error.status < 500 else error.status)


@login_required
def deployment_detail(request, namespace, deployment_name):
    """The page without anything slow; deployment_detail_data fills in the rest."""
    from .automation_views import automations_for  # here: automation_views imports this module

    url_kwargs = {"namespace": namespace, "deployment_name": deployment_name}
    return render(request, 'deployment_detail.html', {
        "deployment": {"name": deployment_name, "namespace": namespace},
        "data_url": reverse("deployment_detail_data", kwargs=url_kwargs),
        "public_route_options_url": reverse("deployment_public_route_options", kwargs=url_kwargs),
        "public_route_create_url": reverse("create_deployment_public_route", kwargs=url_kwargs),
        "deployment_metrics_url": reverse("deployment_metrics", kwargs=url_kwargs),
        "deployment_metrics_history_url": reverse("deployment_metrics_history", kwargs=url_kwargs),
        "related_automations": (
            automations_for(namespace=namespace, deployment=deployment_name)
            if "automations:read" in request_permissions(request) else []
        ),
        "automation_target_query": urlencode({"deployment": f"{namespace}/{deployment_name}"}),
    })


@login_required
@never_cache
@require_GET
def deployment_detail_data(request, namespace, deployment_name):
    try:
        context = deployment_details(namespace, deployment_name, request)
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return JsonResponse({
            "actions": "",
            "overview": format_html('<div class="error-flash" role="alert">{}</div>', error.message),
            "workload": "",
        })
    context["public_route_delete_url"] = reverse(
        "delete_deployment_public_route", kwargs={"namespace": namespace, "deployment_name": deployment_name},
    )
    for container in context["containers"]:
        check = container.get("health_check") or {}
        container["health_check_command"] = shlex.join(check.get("command") or [])
    context["ports_text"] = ", ".join(f"{p['target_port']}:{p['port']}" for p in context["service_ports"])
    return JsonResponse({
        name: render_to_string(f"partials/deployment_{name}.html", context, request=request)
        for name in ("actions", "overview", "workload")
    })


def metrics_response(namespace, deployment_name):
    try:
        return JsonResponse(deployment_resource_snapshot(namespace, deployment_name))
    except ApiException as error:
        status = 404 if error.status == 404 else 503
        return JsonResponse(
            {"available": False, "error": "Could not load Kubernetes pod metrics."},
            status=status,
        )
    except Exception:
        # Metrics are optional (for example, metrics-server may not be installed).
        return JsonResponse(
            {
                "available": False,
                "error": "Kubernetes Metrics API is unavailable. Check that metrics-server is installed and accessible.",
            },
            status=503,
        )


@login_required
@never_cache
@require_GET
def deployment_metrics(request, namespace, deployment_name):
    return metrics_response(namespace, deployment_name)


@login_required
@require_POST
def update_deployment(request, namespace, deployment_name):
    """Update the first application container and its associated Service ports."""
    post = request.POST
    try:
        changes = {
            "replicas": post.get("replicas", "").strip() or None,
            "resources": {
                "requests": {
                    "cpu": post.get("cpuResourceRequest", ""),
                    "memory": post.get("memoryResourceRequest", ""),
                },
                "limits": {
                    "cpu": post.get("cpuResourceLimit", ""),
                    "memory": post.get("memoryResourceLimit", ""),
                },
            },
            "ports": parse_port_mappings(post.get("ports", "").strip()),
            "env": parse_env(post.get("env_vars", "")),
        }
        if "strategy" in post:
            changes["strategy"] = post["strategy"]
        if post.get("image", "").strip():
            changes["image"] = post["image"]
        for field in ("image_pull_policy", "command", "args"):
            if field in post:
                changes[field] = post[field]
        if post.get("health_check_type", "custom") != "custom":
            changes["health_check"] = None if post["health_check_type"] == "none" else _health_check_from_form(post)
        update_deployment_spec(namespace, deployment_name, changes)
    except OperationError as error:
        return _error_response(request, error)

    detail_url = reverse("deployment_detail", kwargs={"namespace": namespace, "deployment_name": deployment_name})
    return redirect(f"{detail_url}?refresh=1")


@login_required
@require_POST
def update_deployment_health_check(request, namespace, deployment_name):
    try:
        set_health_check(namespace, deployment_name, request.POST.get("health_check_url", ""))
    except OperationError as error:
        return _error_response(request, error)
    return redirect_if_allowed(request, "deployment_detail", namespace=namespace, deployment_name=deployment_name)


@login_required
@xframe_options_exempt
def pod_logs(request, namespace, pod_name):
    return StreamingHttpResponse(stream_pod_logs(namespace, pod_name), content_type="text/plain")


@login_required
@require_POST
def stop_deployment(request, namespace, deployment_name):
    try:
        stop_deployment_replicas(namespace, deployment_name)
    except OperationError as error:
        return _error_response(request, error)
    return redirect_if_allowed(request, 'deployment_detail', namespace=namespace, deployment_name=deployment_name)


@login_required
@require_POST
def start_deployment(request, namespace, deployment_name):
    try:
        start_deployment_replicas(namespace, deployment_name)
    except OperationError as error:
        return _error_response(request, error)
    return redirect_if_allowed(request, 'deployment_detail', namespace=namespace, deployment_name=deployment_name)


@login_required
@require_POST
def delete_deployment(request, namespace, deployment_name):
    try:
        delete_deployment_and_service(namespace, deployment_name)
    except OperationError as error:
        return _error_response(request, error)
    return redirect('index')
