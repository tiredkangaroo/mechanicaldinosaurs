"""Recorded resource usage, for the charts, the API and the MCP server.

The automation engine writes the rows (automation-engine/usage.go); see
``ResourceUsage`` in models.py for what is kept and for how long.
"""

from datetime import datetime, timedelta, timezone as dt_timezone

from django.http import JsonResponse
from django.utils import timezone

from .machine_views import get_machine
from .models import DeploymentUsage, MachineUsage, ResourceUsage
from .ops import OperationError

DAY = 86400

# range: (how far back, which rows to read, seconds per returned point)
RANGES = {
    "1h": (timedelta(hours=1), ResourceUsage.MINUTE, 60),
    "24h": (timedelta(hours=24), ResourceUsage.MINUTE, 300),
    "7d": (timedelta(days=7), ResourceUsage.HOUR, 3600),
    "30d": (timedelta(days=30), ResourceUsage.HOUR, 3600),
    "1y": (timedelta(days=365), ResourceUsage.HOUR, DAY),
}
DEFAULT_RANGE = "24h"

DEPLOYMENT_FIELDS = (
    "pod_count", "cpu_millicores", "cpu_millicores_max", "memory_bytes", "memory_bytes_max",
    "cpu_request_millicores", "cpu_limit_millicores", "memory_request_bytes", "memory_limit_bytes",
)
MACHINE_FIELDS = (
    "cpu_percent", "cpu_percent_max", "cpu_temp", "cpu_temp_max", "memory_used_bytes",
    "memory_used_bytes_max", "memory_capacity_bytes", "storage_used_bytes", "storage_capacity_bytes",
)


def _combine(rows, field):
    """The field over several rows: the highest maximum, or the average weighted by readings."""
    known = [(row[field], row["samples"]) for row in rows if row[field] is not None]
    if not known:
        return None
    if field.endswith("_max"):
        value = max(value for value, _ in known)
    else:
        value = sum(value * samples for value, samples in known) / sum(samples for _, samples in known)
    return round(value) if field.removesuffix("_max").endswith("_bytes") else round(value, 2)


def _point(time, rows, fields):
    return {"time": time.isoformat(), **{field: _combine(rows, field) for field in fields}}


def usage_history(queryset, fields, range_name):
    if range_name not in RANGES:
        raise OperationError(f"range must be one of {', '.join(RANGES)}.")
    window, resolution, step = RANGES[range_name]
    until = timezone.now()
    since = until - window

    buckets = {}
    rows = queryset.filter(resolution=resolution, sampled_at__gte=since).order_by("sampled_at")
    for row in rows.values("sampled_at", "samples", *fields):
        start = int(row["sampled_at"].timestamp()) // step * step
        buckets.setdefault(start, []).append(row)
    latest = (
        queryset.filter(resolution=ResourceUsage.MINUTE).order_by("-sampled_at")
        .values("sampled_at", "samples", *fields).first()
    )
    return {
        "range": range_name,
        "resolution_seconds": step,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "latest": _point(latest["sampled_at"], [latest], fields) if latest else None,
        "points": [
            _point(datetime.fromtimestamp(start, dt_timezone.utc), bucket, fields)
            for start, bucket in buckets.items()
        ],
    }


def _respond(request, queryset, fields):
    return JsonResponse(usage_history(queryset, fields, request.GET.get("range") or DEFAULT_RANGE))


def deployment_history(request, namespace, deployment_name):
    # not checked against Kubernetes, so the history of a deleted deployment can still be read
    return _respond(
        request, DeploymentUsage.objects.filter(namespace=namespace, deployment=deployment_name), DEPLOYMENT_FIELDS,
    )


def machine_history(request, machine_name):
    machine = get_machine(machine_name)
    return _respond(request, MachineUsage.objects.filter(machine=machine.name), MACHINE_FIELDS)
