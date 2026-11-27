from urllib.parse import urlparse

import requests
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

from .models import Deployment


def deployment_status(desired, ready, current, health_check_healthy=None):
    """Return a user-facing status, accounting for replicas being removed."""
    desired = desired or 0
    ready = ready or 0
    current = current or 0

    if desired == 0:
        status = "Stopped" if current == 0 and ready == 0 else "Stopping"
    elif current > desired or ready > desired:
        status = "Scaling Down"
    elif ready == desired:
        status = "Healthy"
    elif ready == 0:
        status = "Critical"
    elif ready < desired:
        status = "Scaling Up"
    else:
        status = "Unknown"

    # A deliberately stopped deployment remains stopped even though its
    # endpoint cannot respond while it has no replicas.
    if health_check_healthy is False and status not in {"Stopped", "Stopping"}:
        return "Critical"
    return status


def validate_health_check_url(value):
    """Validate an optional HTTP(S) health-check endpoint."""
    value = (value or "").strip()
    if not value:
        return ""
    URLValidator(schemes=("http", "https"))(value)
    parsed = urlparse(value)
    if parsed.username or parsed.password or parsed.fragment:
        raise ValidationError(
            "Health-check URLs must not contain credentials or a fragment."
        )
    return value


def check_http_health(url):
    """Return True for a 2xx response, False on failure, or None if disabled."""
    if not url:
        return None
    response = None
    try:
        response = requests.get(
            url,
            timeout=(1, 2),
            allow_redirects=False,
            stream=True,
        )
        return 200 <= response.status_code < 300
    except requests.RequestException:
        return False
    finally:
        if response is not None:
            response.close()


def service_for_deployment(deployment, services):
    """Find a Service selecting this Deployment's pods, if one exists."""
    metadata = getattr(deployment, "metadata", None)
    namespace = getattr(metadata, "namespace", None)
    template = getattr(getattr(deployment, "spec", None), "template", None)
    labels = getattr(getattr(template, "metadata", None), "labels", None) or {}

    for service in services:
        service_metadata = getattr(service, "metadata", None)
        service_spec = getattr(service, "spec", None)
        selector = getattr(service_spec, "selector", None) or {}
        if (
            getattr(service_metadata, "namespace", None) == namespace
            and selector
            and all(labels.get(key) == value for key, value in selector.items())
        ):
            return service_metadata.name
    return None


def deployment_for_service(service, deployments):
    """Find the Deployment whose pod-template labels satisfy a Service selector."""
    service_metadata = getattr(service, "metadata", None)
    selector = getattr(getattr(service, "spec", None), "selector", None) or {}
    if not selector:
        return None

    for deployment in deployments:
        metadata = getattr(deployment, "metadata", None)
        template = getattr(getattr(deployment, "spec", None), "template", None)
        labels = getattr(getattr(template, "metadata", None), "labels", None) or {}
        if (
            getattr(metadata, "namespace", None)
            == getattr(service_metadata, "namespace", None)
            and all(labels.get(key) == value for key, value in selector.items())
        ):
            return deployment
    return None


def sync_deployment_records(deployments, services):
    """Reconcile DB metadata with the current Kubernetes deployment snapshot."""
    seen = set()

    for deployment in deployments:
        namespace = deployment.metadata.namespace
        name = deployment.metadata.name
        replicas = deployment.spec.replicas or 0
        service_name = service_for_deployment(deployment, services)
        record, created = Deployment.objects.get_or_create(
            namespace=namespace,
            name=name,
            defaults={
                # A deployment already stopped when first discovered has no
                # saved target replica count to restore; use one as a useful
                # default, matching start_deployment's prior behavior.
                "replicas_desired": replicas or 1,
                "service_name": service_name,
            },
        )

        updates = []
        if not created:
            # A zero replica count is how this app represents a stopped
            # deployment. Keep the saved count so Start can restore it.
            if replicas:
                record.replicas_desired = replicas
                updates.append("replicas_desired")
            if record.service_name != service_name:
                record.service_name = service_name
                updates.append("service_name")
            if updates:
                record.save(update_fields=updates)

        seen.add((namespace, name))

    # Remove records for Kubernetes deployments that no longer exist. Only
    # called after both list requests succeeded, so this is a complete snapshot.
    for record in Deployment.objects.all():
        if (record.namespace, record.name) not in seen:
            record.delete()
