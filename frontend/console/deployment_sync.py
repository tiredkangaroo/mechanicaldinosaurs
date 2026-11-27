from .models import Deployment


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
