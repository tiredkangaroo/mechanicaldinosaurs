"""Deployment and VM actions the automation engine asks the console to run
(POST /internal/automations/actions/).

Each returns a sentence saying what it did, or with ``dry_run`` what it would do,
and every real run is written to the audit log as the automation.
"""

import math
from decimal import Decimal

from kubernetes.client.rest import ApiException
from kubernetes.utils.quantity import parse_quantity

from . import k3
from .k3_views import (
    _api_error,
    restart_deployment_pods,
    start_deployment_replicas,
    stop_deployment_replicas,
    update_deployment_spec,
)
from .models import AuditLog, Deployment, Machine
from .ops import NotFound, OperationError
from .vm_views import vm_power_action

MIB = 1024 * 1024
REVISION = "deployment.kubernetes.io/revision"


def _target(action, event, keys):
    """Targets left empty in the action come from the event that fired the trigger."""
    values = []
    for key in keys:
        value = (action.get(key) or "").strip() or str((event or {}).get(key) or "").strip()
        values.append(value)
    return values


def _read(namespace, name):
    k3.configure()
    try:
        return k3.kube_app_api.read_namespaced_deployment(name=name, namespace=namespace)
    except ApiException as e:
        raise _api_error(e, "reading")


def _first_container(deployment):
    containers = deployment.spec.template.spec.containers or []
    if not containers:
        raise OperationError("deployment has no containers")
    return containers[0]


# --- deployments --------------------------------------------------------------

def scale(namespace, name, action, dry_run):
    deployment = _read(namespace, name)
    current = deployment.spec.replicas or 0
    amount = int(action.get("amount") or 0)
    mode = action.get("mode") or "increase"
    target = {"set": amount, "increase": current + amount, "decrease": current - amount}[mode]
    low, high = int(action.get("min", 0) or 0), int(action.get("max", 10) or 10)
    target = max(low, min(high, target))
    where = f"{namespace}/{name}"
    if target == current:
        bound = " (the limit for this action)" if target in (low, high) and mode != "set" else ""
        return f"{where} already has {current} replicas{bound}; nothing to do"
    if dry_run:
        return f"Would scale {where} from {current} to {target} replicas"
    if target == 0:
        stop_deployment_replicas(namespace, name)
    else:
        update_deployment_spec(namespace, name, {"replicas": target})
    return f"Scaled {where} from {current} to {target} replicas"


def _format_quantity(resource, value):
    if resource == "cpu":
        return f"{math.ceil(value * 1000)}m"
    return f"{math.ceil(value / MIB)}Mi"


def resources(namespace, name, action, dry_run):
    deployment = _read(namespace, name)
    container = _first_container(deployment)
    current = {
        "requests": dict(getattr(container.resources, "requests", None) or {}),
        "limits": dict(getattr(container.resources, "limits", None) or {}),
    }
    changes = {"requests": {}, "limits": {}}
    described = []
    for change in action.get("resources") or []:
        resource, kind = change["resource"], change["kind"]
        label = f"{resource} {'request' if kind == 'requests' else 'limit'}"
        before = current[kind].get(resource)
        if change.get("mode") == "multiply":
            if not before:
                raise OperationError(f"{namespace}/{name} has no {label} to multiply; set one first")
            value = Decimal(str(parse_quantity(before))) * Decimal(str(change["value"]))
            if change.get("max"):
                value = min(value, Decimal(str(parse_quantity(change["max"]))))
            after = _format_quantity(resource, value)
        else:
            after = change["value"]
        changes[kind][resource] = after
        described.append(f"{label} {before or 'unset'} → {after}")
    where = f"{namespace}/{name}"
    if dry_run:
        return f"Would change {where}: " + ", ".join(described)
    update_deployment_spec(namespace, name, {"resources": changes})
    return f"Changed {where}: " + ", ".join(described)


def restart(namespace, name, action, dry_run):
    _read(namespace, name)
    if dry_run:
        return f"Would restart {namespace}/{name}"
    restart_deployment_pods(namespace, name)
    return f"Restarted {namespace}/{name}"


def stop(namespace, name, action, dry_run):
    deployment = _read(namespace, name)
    if not deployment.spec.replicas:
        return f"{namespace}/{name} is already stopped"
    if dry_run:
        return f"Would stop {namespace}/{name} (now {deployment.spec.replicas} replicas)"
    stop_deployment_replicas(namespace, name)
    return f"Stopped {namespace}/{name}"


def start(namespace, name, action, dry_run):
    deployment = _read(namespace, name)
    if deployment.spec.replicas:
        return f"{namespace}/{name} is already running ({deployment.spec.replicas} replicas)"
    record = Deployment.objects.filter(namespace=namespace, name=name).first()
    replicas = record.replicas_desired if record and record.replicas_desired else 1
    if dry_run:
        return f"Would start {namespace}/{name} with {replicas} replicas"
    replicas = start_deployment_replicas(namespace, name)
    return f"Started {namespace}/{name} with {replicas} replicas"


def previous_image(deployment):
    """The image of the newest earlier revision that ran a different image."""
    current_image = _first_container(deployment).image
    try:
        replica_sets = k3.kube_app_api.list_namespaced_replica_set(namespace=deployment.metadata.namespace).items
    except ApiException as e:
        raise _api_error(e, "reading the history of")
    owned = []
    for rs in replica_sets:
        if any(ref.uid == deployment.metadata.uid for ref in rs.metadata.owner_references or []):
            try:
                revision = int((rs.metadata.annotations or {}).get(REVISION, "0"))
            except ValueError:
                continue
            containers = rs.spec.template.spec.containers or []
            if containers:
                owned.append((revision, containers[0].image))
    for _, image in sorted(owned, reverse=True):
        if image != current_image:
            return image
    return None


def rollback(namespace, name, action, dry_run):
    deployment = _read(namespace, name)
    current = _first_container(deployment).image
    image = previous_image(deployment)
    if image is None:
        raise OperationError(f"{namespace}/{name} has no earlier image to roll back to")
    if dry_run:
        return f"Would roll {namespace}/{name} back from {current} to {image}"
    update_deployment_spec(namespace, name, {"image": image})
    return f"Rolled {namespace}/{name} back from {current} to {image}"


def set_env(namespace, name, action, dry_run):
    deployment = _read(namespace, name)
    container = _first_container(deployment)
    env = [(item.name, item.value or "") for item in container.env or [] if item.value_from is None]
    names = [key for key, _ in env]
    if action["name"] in names:
        env = [(key, action["value"] if key == action["name"] else value) for key, value in env]
    else:
        env.append((action["name"], action["value"]))
    if dry_run:
        return f"Would set {action['name']} on {namespace}/{name} (this restarts its pods)"
    update_deployment_spec(namespace, name, {"env": env})
    return f"Set {action['name']} on {namespace}/{name}"


DEPLOYMENT_ACTIONS = {
    "deployment.scale": (scale, "deployment.scaled", "Scaled"),
    "deployment.resources": (resources, "deployment.resources_updated", "Changed the resources of"),
    "deployment.restart": (restart, "deployment.restarted", "Restarted"),
    "deployment.stop": (stop, "deployment.stopped", "Stopped"),
    "deployment.start": (start, "deployment.started", "Started"),
    "deployment.rollback": (rollback, "deployment.rolled_back", "Rolled back"),
    "deployment.set_env": (set_env, "deployment.env_updated", "Set an environment variable on"),
}


# --- VMs ----------------------------------------------------------------------

def vm_power(machine_name, vm_name, action, dry_run):
    machine = Machine.objects.filter(name=machine_name).first()
    if machine is None:
        raise NotFound(f"machine {machine_name} does not exist")
    operation = action["operation"]
    force = " (forced)" if action.get("force") and operation != "start" else ""
    if dry_run:
        return f"Would {operation} VM {vm_name} on {machine_name}{force}"
    vm_power_action(machine, vm_name, operation, force=bool(action.get("force")))
    past = {"start": "Started", "stop": "Stopped", "restart": "Restarted"}[operation]
    return f"{past} VM {vm_name} on {machine_name}{force}"


# --- entry point --------------------------------------------------------------

def run_action(action, event, *, automation_id, automation_name, dry_run):
    """Run (or describe) one action; returns a message. Raises OperationError."""
    if not isinstance(action, dict):
        raise OperationError("action must be an object")
    kind = action.get("type")
    if kind in DEPLOYMENT_ACTIONS:
        handler, audit_action, verb = DEPLOYMENT_ACTIONS[kind]
        namespace, name = _target(action, event, ("namespace", "deployment"))
        if not name:
            raise OperationError("no deployment: choose one, or use a deployment trigger")
        namespace = namespace or "default"
        target_type, target_id = "deployment", f"{namespace}/{name}"
        description = f"{verb} deployment {name} in {namespace}"
        run = lambda: handler(namespace, name, action, dry_run)  # noqa: E731
    elif kind == "vm.power":
        machine_name, vm_name = _target(action, event, ("machine", "vm"))
        if not (machine_name and vm_name):
            raise OperationError("no VM: choose one, or use a VM trigger")
        operation = action.get("operation")
        if operation not in ("start", "stop", "restart"):
            raise OperationError("operation must be start, stop or restart")
        target_type, target_id = "vm", f"{machine_name}/{vm_name}"
        audit_action = {"start": "vm.started", "stop": "vm.stopped", "restart": "vm.restarted"}[operation]
        past = {"start": "Started", "stop": "Stopped", "restart": "Restarted"}[operation]
        description = f"{past} VM {vm_name} on machine {machine_name}"
        run = lambda: vm_power(machine_name, vm_name, action, dry_run)  # noqa: E731
    else:
        raise OperationError(f"the console does not run {kind!r} actions")

    if dry_run:
        return run()
    try:
        message = run()
    except OperationError as error:
        _audit(automation_id, automation_name, audit_action, description, target_type, target_id,
               AuditLog.OUTCOME_FAILURE, {"error": error.message})
        raise
    _audit(automation_id, automation_name, audit_action, description, target_type, target_id,
           AuditLog.OUTCOME_SUCCESS, {"result": message})
    return message


def _audit(automation_id, automation_name, action, description, target_type, target_id, outcome, extra):
    AuditLog.objects.create(
        actor=f"automation: {automation_name}"[:150],
        source=AuditLog.SOURCE_AUTOMATION,
        action=action[:64],
        description=f"{description} (automation “{automation_name}”)"[:512],
        target_type=target_type,
        target_id=target_id[:512],
        outcome=outcome,
        metadata={"automation_id": automation_id, **{k: str(v)[:500] for k, v in extra.items()}},
        ipaddr="automation-engine",
    )
