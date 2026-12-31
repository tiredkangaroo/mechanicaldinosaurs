"""The network log: which hosts the machines' services and deployments talk to.

The automation engine writes the entries (automation-engine/netlog.go); see
``NetworkLogEntry`` in models.py. It has its own permission, like the audit log: it shows
the addresses of people who connect and every host that the machines look up.
"""

import json
from datetime import datetime, timedelta
from functools import reduce
from ipaddress import ip_address
from operator import and_, or_

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .models import Machine, NetworkLogCollector, NetworkLogEntry
from .ops import OperationError
from .permissions import permission_map, request_permissions

PAGE_SIZE = 100
# the engine checks every machine every 10 seconds
STALE_AFTER = timedelta(minutes=2)
SHOW_DROPPED_FOR = timedelta(hours=24)

KINDS = (
    (NetworkLogEntry.DEPLOYMENT, "Deployments", "Any deployment"),
    (NetworkLogEntry.SERVICE, "Services", "Any service"),
    (NetworkLogEntry.POD, "Other pods", "Any other pod"),
)
PROTOCOLS = ("tcp", "udp", "icmp")
MAX_CONDITIONS = 20
MAX_VALUES = 100

# Addresses that aren't on the internet: private, shared (such as Tailscale's), loopback,
# link-local, multicast and reserved ones. A pattern, as SQLite has no type for addresses.
INTERNAL_IP = (
    r"^((0|10|127|22[4-9]|2[345][0-9])[.]|192[.]168[.]|172[.](1[6-9]|2[0-9]|3[01])[.]|169[.]254[.]"
    r"|100[.](6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])[.]"
    r"|::1?$|f[cd][0-9a-f][0-9a-f]:|fe[89ab][0-9a-f]:|ff[0-9a-f][0-9a-f]:)"
)


def _option(value, label, group=""):
    return {"value": value, "label": label, "group": group}


@login_required
@require_GET
def network_log(request):
    names = {kind: [_option(kind, any_label, label)] for kind, label, any_label in KINDS}
    sources = NetworkLogEntry.objects.filter(kind__in=names).exclude(name="").order_by("namespace", "name")
    for kind, namespace, name in sources.values_list("kind", "namespace", "name").distinct():
        label = f"{name} ({namespace})" if namespace not in ("", "default") else name
        names[kind].append(_option(f"{kind}/{namespace}/{name}", label, names[kind][0]["group"]))
    # machines that were removed keep their entries
    machines = set(Machine.objects.values_list("name", flat=True))
    machines.update(NetworkLogEntry.objects.order_by().values_list("machine", flat=True).distinct())
    return render(request, "network_log.html", {"fields": [
        {"name": "source", "label": "Source", "options": [
            *(option for options in names.values() for option in options),
            _option("none", "No deployment or service", "Other"),
        ]},
        {"name": "machine", "label": "Machine", "options": [_option(name, name) for name in sorted(machines)]},
        {"name": "protocol", "label": "Protocol", "options": [_option(name, name.upper()) for name in PROTOCOLS]},
        {"name": "direction", "label": "Direction", "options": [_option("in", "Incoming"), _option("out", "Outgoing")]},
        {"name": "domain", "label": "Domain", "partial": True, "placeholder": "example.com"},
        {"name": "ip", "label": "IP address", "partial": True, "placeholder": "203.0.113.7"},
        {"name": "port", "label": "Port", "placeholder": "443"},
    ]})


def _source(value):
    kind, _, rest = value.partition("/")
    if value == "none":
        return Q(kind="")
    if kind not in {kind for kind, _, _ in KINDS}:
        raise OperationError("Unknown source.")
    if not rest:
        return Q(kind=kind)
    namespace, _, name = rest.partition("/")
    return Q(kind=kind, namespace=namespace, name=name)


def _direction(value):
    if value not in ("in", "out"):
        raise OperationError("A direction must be in or out.")
    return Q(incoming=value == "in")


def _port(value):
    if not (value.isascii() and value.isdigit() and int(value) <= 65535):
        raise OperationError(f"{value} is not a port.")
    return Q(port=int(value))


def _ip(value):
    try:
        return Q(remote_ip=str(ip_address(value)))
    except ValueError:
        raise OperationError(f"{value} is not an IP address. To match a part of one, use \u201ccontains\u201d.") from None


# What a filter's value matches, by field: exactly, and as a part of the text.
FIELDS = {
    "machine": (lambda value: Q(machine=value), None),
    "source": (_source, None),
    "direction": (_direction, None),
    "protocol": (lambda value: Q(protocol=value), None),
    "domain": (
        lambda value: Q(remote_host__iexact=value) | Q(public_host__iexact=value),
        lambda value: Q(remote_host__icontains=value) | Q(public_host__icontains=value),
    ),
    "ip": (_ip, lambda value: Q(remote_ip__icontains=value)),
    "port": (_port, None),
}
# whether it matches a part of the text, and whether it leaves out what matches
OPERATORS = {"any": (False, False), "none": (False, True), "contains": (True, False), "excludes": (True, True)}


def _condition(condition):
    if not isinstance(condition, dict):
        raise OperationError("A filter must be an object.")
    field, operator, values = condition.get("field"), condition.get("op"), condition.get("values")
    if not isinstance(field, str) or field not in FIELDS:
        raise OperationError("Unknown field in a filter.")
    if not isinstance(operator, str) or operator not in OPERATORS:
        raise OperationError("Unknown operator in a filter.")
    part, negated = OPERATORS[operator]
    match = FIELDS[field][part]
    if match is None:
        raise OperationError(f"{field} can't be filtered that way.")
    if not isinstance(values, list) or not 0 < len(values) <= MAX_VALUES \
            or not all(isinstance(value, str) and value and "\0" not in value for value in values):
        raise OperationError(f"A filter needs 1 to {MAX_VALUES} values.")
    matches = reduce(or_, map(match, values))
    return ~matches if negated else matches


def _conditions(params):
    try:
        conditions = json.loads(params.get("filters") or "[]")
    except (ValueError, RecursionError):
        raise OperationError("filters is not valid JSON.") from None
    if not isinstance(conditions, list) or len(conditions) > MAX_CONDITIONS:
        raise OperationError(f"filters must be a list of up to {MAX_CONDITIONS}.")
    if params.get("match", "all") not in ("all", "any"):
        raise OperationError("match must be all or any.")
    combine = or_ if params.get("match") == "any" else and_
    return reduce(combine, map(_condition, conditions), Q())


def _filtered(params):
    entries = NetworkLogEntry.objects.filter(_conditions(params))
    if params.get("internal") != "1":
        entries = entries.filter(local=False).exclude(remote_ip__regex=INTERNAL_IP)
    if search := params.get("q", "").strip().replace("\0", ""):
        match = Q(remote_host__icontains=search) | Q(remote_ip__icontains=search) | Q(public_host__icontains=search)
        if search.lstrip(":").isascii() and search.lstrip(":").isdigit() and int(search.lstrip(":")) <= 65535:
            match |= Q(port=int(search.lstrip(":")))
        entries = entries.filter(match)
    if before := params.get("before"):
        try:
            time, entry_id = before.split(",")
            time, entry_id = datetime.fromisoformat(time), int(entry_id)
            if timezone.is_naive(time):
                raise ValueError
        except ValueError:
            raise OperationError("before is not a position in the log.") from None
        entries = entries.filter(Q(first_seen__lt=time) | Q(first_seen=time, id__lt=entry_id))
    return entries.order_by("-first_seen", "-id")


def _links(entry, machines, can):
    """Where an entry's machine, source and direction lead. machines are those that still
    exist, and can is what the person may do."""
    machine = source = ingress = ""
    if entry.machine in machines:
        if can["machines"]["read"]:
            machine = reverse("machine_detail", args=[entry.machine])
        if entry.kind == NetworkLogEntry.SERVICE and can["machines"]["update"]:
            source = reverse("service_detail", args=[entry.machine, entry.name])
        # a pod's port is its own, not one of the machine's
        if entry.incoming and entry.port and entry.kind != NetworkLogEntry.POD and can["networks"]["read"]:
            ingress = f"{reverse('tunnels')}?{urlencode({'machine': entry.machine, 'port': entry.port})}"
    if entry.kind == NetworkLogEntry.DEPLOYMENT:
        if can["deployments"]["read"]:
            source = reverse("deployment_detail", args=[entry.namespace, entry.name])
        if entry.incoming and can["networks"]["read"]:
            ingress = f"{reverse('tunnels')}?{urlencode({'highlight': entry.name, 'namespace': entry.namespace})}"
    return {"machine_url": machine, "source_url": source, "ingress_url": ingress}


def _entry(entry):
    return {
        "id": entry.id,
        "time": entry.first_seen.isoformat(),
        "last_seen": entry.last_seen.isoformat(),
        "machine": entry.machine,
        "kind": entry.kind,
        "namespace": entry.namespace,
        "name": entry.name,
        "detail": entry.detail,
        "direction": "in" if entry.incoming else "out",
        "protocol": entry.protocol,
        "host": entry.remote_host,
        "ip": entry.remote_ip,
        "port": entry.port,
        "tunnel": entry.tunnel,
        "public_host": entry.public_host,
        "ongoing": entry.ongoing,
        "connections": entry.connections,
        "sent": entry.bytes_sent,
        "received": entry.bytes_received,
    }


def _notices(now):
    """Why entries may be missing, one sentence each."""
    collectors = {collector.machine: collector for collector in NetworkLogCollector.objects.all()}
    machines = list(Machine.objects.order_by("name").values_list("name", flat=True))
    checked = [collectors[name].checked_at for name in machines if name in collectors]
    if machines and (not checked or now - max(checked) > STALE_AFTER):
        return ["Nothing is being recorded: the automation engine isn't running, or is from before the network log."]
    notices = []
    for name in machines:
        collector = collectors.get(name)
        if collector is None:
            continue  # just added
        if collector.status == NetworkLogCollector.OFFLINE:
            notices.append(f"{name} can't be reached. If its daemon is still running, its traffic is added later.")
        elif collector.status == NetworkLogCollector.OUTDATED:
            notices.append(f"{name} isn't recorded: its daemon needs an update.")
        elif collector.status == NetworkLogCollector.UNSUPPORTED:
            notices.append(f"{name} can't record traffic: {collector.error}")
        if collector.dropped_at and now - collector.dropped_at < SHOW_DROPPED_FOR:
            notices.append(f"Some of {name}'s traffic in the last day is missing, because it couldn't be collected in time.")
    return notices


def _data(request):
    entries = list(_filtered(request.GET)[:PAGE_SIZE + 1])
    more = len(entries) > PAGE_SIZE
    entries = entries[:PAGE_SIZE]
    return entries, {
        "entries": [_entry(entry) for entry in entries],
        "next": f"{entries[-1].first_seen.isoformat()},{entries[-1].id}" if more else None,
        "notices": _notices(timezone.now()),
    }


@login_required
@never_cache
@require_GET
def network_log_data(request):
    # the page asks every few seconds; opening it is what's in the audit log
    request.audit_skip = True
    try:
        entries, data = _data(request)
    except OperationError as error:
        return JsonResponse({"error": error.message}, status=400)
    machines = set(Machine.objects.values_list("name", flat=True))
    can = permission_map(request_permissions(request))
    data["entries"] = [
        {**shown, **_links(entry, machines, can)} for entry, shown in zip(entries, data["entries"])
    ]
    return JsonResponse(data)


# for the JSON API
def network_log_get(request):
    return JsonResponse(_data(request)[1])
