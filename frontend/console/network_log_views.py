"""The network log: which hosts the machines' services and deployments talk to.

The automation engine writes the entries (automation-engine/netlog.go); see
``NetworkLogEntry`` in models.py. Only for superusers, like the audit log: it shows
the addresses of people who connect and every host that the machines look up.
"""

from datetime import datetime, timedelta
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .errors import error_page
from .models import Machine, NetworkLogCollector, NetworkLogEntry
from .ops import OperationError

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


def superuser_page(view):
    @wraps(view)
    @login_required
    def wrapped(request, *args, **kwargs):
        if not request.user.is_superuser:
            return error_page(request, "Only superusers can see the network log.", status=403)
        return view(request, *args, **kwargs)
    return wrapped


def _source_value(kind, namespace="", name=""):
    return "/".join((kind, namespace, name)) if name else kind


@superuser_page
@require_GET
def network_log(request):
    names = {}
    sources = NetworkLogEntry.objects.exclude(kind="").order_by("namespace", "name")
    for kind, namespace, name in sources.values_list("kind", "namespace", "name").distinct():
        if name:
            label = f"{name} ({namespace})" if namespace not in ("", "default") else name
            names.setdefault(kind, []).append((_source_value(kind, namespace, name), label))
    # machines that were removed keep their entries
    machines = set(Machine.objects.values_list("name", flat=True))
    machines.update(NetworkLogEntry.objects.order_by().values_list("machine", flat=True).distinct())
    return render(request, "network_log.html", {
        "machines": sorted(machines),
        "sources": [(label, kind, any_label, names.get(kind, [])) for kind, label, any_label in KINDS],
        "protocols": PROTOCOLS,
    })


def _filtered(params):
    entries = NetworkLogEntry.objects.all()
    if params.get("local") != "1":
        entries = entries.filter(local=False)
    if machine := params.get("machine"):
        entries = entries.filter(machine=machine)
    if source := params.get("source"):
        kind, _, rest = source.partition("/")
        if source == "none":
            entries = entries.filter(kind="")
        elif kind not in {kind for kind, _, _ in KINDS}:
            raise OperationError("Unknown source.")
        else:
            entries = entries.filter(kind=kind)
            if rest:
                namespace, _, name = rest.partition("/")
                entries = entries.filter(namespace=namespace, name=name)
    if direction := params.get("direction"):
        if direction not in ("in", "out"):
            raise OperationError("direction must be in or out.")
        entries = entries.filter(incoming=direction == "in")
    if protocol := params.get("protocol"):
        entries = entries.filter(protocol=protocol)
    if search := params.get("q", "").strip():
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


def _links(entry, machines):
    """Where an entry's machine, source and direction lead. machines are those that still exist."""
    machine = source = ingress = ""
    if entry.machine in machines:
        machine = reverse("machine_detail", args=[entry.machine])
        if entry.kind == NetworkLogEntry.SERVICE:
            source = reverse("service_detail", args=[entry.machine, entry.name])
        # a pod's port is its own, not one of the machine's
        if entry.incoming and entry.port and entry.kind != NetworkLogEntry.POD:
            ingress = f"{reverse('tunnels')}?{urlencode({'machine': entry.machine, 'port': entry.port})}"
    if entry.kind == NetworkLogEntry.DEPLOYMENT:
        source = reverse("deployment_detail", args=[entry.namespace, entry.name])
        if entry.incoming:
            ingress = f"{reverse('tunnels')}?{urlencode({'highlight': entry.name, 'namespace': entry.namespace})}"
    return {"machine_url": machine, "source_url": source, "ingress_url": ingress}


def _entry(entry, machines):
    return {
        **_links(entry, machines),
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


@superuser_page
@never_cache
@require_GET
def network_log_data(request):
    # the page asks every few seconds; opening it is what's in the audit log
    request.audit_skip = True
    try:
        entries = list(_filtered(request.GET)[:PAGE_SIZE + 1])
    except OperationError as error:
        return JsonResponse({"error": error.message}, status=400)
    more = len(entries) > PAGE_SIZE
    entries = entries[:PAGE_SIZE]
    machines = set(Machine.objects.values_list("name", flat=True))
    return JsonResponse({
        "entries": [_entry(entry, machines) for entry in entries],
        "next": f"{entries[-1].first_seen.isoformat()},{entries[-1].id}" if more else None,
        "notices": _notices(timezone.now()),
    })
