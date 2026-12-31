from django.shortcuts import render, HttpResponse, redirect, reverse
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.views.decorators.cache import never_cache
from django.http import StreamingHttpResponse
from .models import Machine, ProxySession
import requests, math, uuid, socket
from dateutil import parser 
from django.contrib.auth.decorators import login_required
from django.contrib.auth import authenticate, login, logout
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from django.conf import settings
import resend
from django.views.decorators.clickjacking import xframe_options_exempt
from .cloudflare_credentials import get_cloudflare_credentials
from .credential_crypto import CredentialEncryptionError
from concurrent.futures import ThreadPoolExecutor
import re
from urllib.parse import urlencode
from django.views.decorators.http import require_POST
from . import audit
from .access import redirect_if_allowed
from .ops import NotFound, OperationError
from .permissions import permission_map, permissions_tag, request_permissions

MACHINE_NAME_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62})")
RESERVED_MACHINE_NAMES = {"add"}


# --- shared operations (used by the UI views below and the JSON API) -------

def get_machine(machine_name):
    try:
        return Machine.objects.get(name=machine_name)
    except Machine.DoesNotExist:
        raise NotFound("Machine not found.")


def create_machine(name, hostport, secret_key):
    name = (name or "").strip()
    hostport = (hostport or "").strip()
    secret_key = (secret_key or "").strip()
    if not MACHINE_NAME_PATTERN.fullmatch(name) or name.lower() in RESERVED_MACHINE_NAMES:
        raise OperationError(
            "Machine names must be 1-63 letters, digits, '.', '_' or '-' and can't be 'add'."
        )
    if not hostport or ":" not in hostport or any(c.isspace() for c in hostport):
        raise OperationError("Enter the machine daemon's host:port.")
    if not secret_key:
        raise OperationError("Enter the machine daemon's secret key.")
    if Machine.objects.filter(name=name).exists():
        raise OperationError(f"A machine named {name} already exists.", status=409)
    return Machine.objects.create(name=name, hostport=hostport, secret_key=secret_key)


def delete_machine(machine_name):
    get_machine(machine_name).delete()


def shell_sessions(machine):
    return list(ProxySession.objects.filter(
        machine=machine,
        proxy_url=f"http://{machine.hostport}/api/shell",
        claimed=True,
    ))


def fetch_machine_state(machine):
    """Query a machine daemon (and Cloudflare) for its current state.

    Each part is fetched concurrently and fails independently: a failed part
    is returned as ``{"error": "..."}``.
    """
    headers = {'Authorization': f'Bearer {machine.secret_key}'}

    def get_info():
        response = requests.get(
            f"http://{machine.hostport}/api/info",
            headers=headers,
            timeout=settings.DEFAULT_TIMEOUT,
        )
        response.raise_for_status()
        return response.json()

    def get_vm_availability():
        return requests.get(
            f"http://{machine.hostport}/api/vms/available",
            headers=headers,
            timeout=settings.DEFAULT_TIMEOUT,
        )

    def get_account_tunnels():
        cloudflare = get_cloudflare_credentials()
        if not cloudflare.get("account_id") or not cloudflare.get("api_token"):
            return {
                "error": "Cloudflare is not configured. Ask a staff member to add credentials in Linked APIs → Cloudflare."
            }
        response = requests.get(
            f"https://api.cloudflare.com/client/v4/accounts/{cloudflare['account_id']}/cfd_tunnel",
            headers={"Authorization": f"Bearer {cloudflare['api_token']}"},
            timeout=settings.DEFAULT_TIMEOUT,
        )
        if response.status_code == 200:
            return [
                {"id": tunnel["id"], "name": tunnel["name"]}
                for tunnel in response.json().get("result", [])
            ]
        return {"error": f"Cloudflare returned HTTP {response.status_code}."}

    state = {"info": {}, "vms_available": None, "vms": [], "account_tunnels": []}
    try:
        with ThreadPoolExecutor(max_workers=3) as executor:
            info_future = executor.submit(get_info)
            availability_future = executor.submit(get_vm_availability)
            tunnels_future = executor.submit(get_account_tunnels)

            try:
                state["info"] = info_future.result()
            except Exception as error:
                state["info"] = {"error": str(error)}

            try:
                availability = availability_future.result()
                state["vms_available"] = availability.status_code != 503
                if state["vms_available"]:
                    try:
                        response = requests.get(
                            f"http://{machine.hostport}/api/vms/list",
                            headers=headers,
                            timeout=settings.DEFAULT_TIMEOUT,
                        )
                        response.raise_for_status()
                        state["vms"] = response.json()
                    except Exception as error:
                        state["vms"] = {"error": str(error)}
            except Exception as error:
                state["vms_available"] = {"error": str(error)}

            try:
                state["account_tunnels"] = tunnels_future.result()
            except Exception as error:
                state["account_tunnels"] = {"error": str(error)}
    except Exception as error:
        state = {
            "info": {"error": str(error)},
            "vms_available": {"error": str(error)},
            "vms": [],
            "account_tunnels": {"error": str(error)},
        }
    return state


# --- UI views ---------------------------------------------------------------

@login_required
def machines(request):
    return redirect('index')

@login_required
def add_machine(request):
    if request.method == 'POST':
        try:
            machine = create_machine(
                request.POST.get('name'),
                request.POST.get('hostport'),
                request.POST.get('secret_key'),
            )
        except OperationError as error:
            audit.annotate(request, error=error.message)
            return HttpResponse(error.message, status=error.status)
        return redirect_if_allowed(request, 'machine_detail', machine_name=machine.name)
    return render(request, 'add_machine.html')

@login_required
def machine_detail(request, machine_name):
    try:
        machine = Machine.objects.get(name=machine_name)
    except Machine.DoesNotExist:
        return HttpResponse("Machine not found", status=404)
    machine.tunnels = machine.cf_tunnels if machine.cf_tunnels else []
    from .automation_views import automations_for  # here: automation_views imports this module

    can = permission_map(request_permissions(request))
    proxy_enabled = settings.PROXY_HOSTPORT is not None and len(settings.PROXY_HOSTPORT) > 0
    return render(request, 'machine_detail.html', {
        'machine': machine,
        'proxy_enabled': proxy_enabled,
        'data_url': reverse("machine_detail_data", kwargs={"machine_name": machine.name}),
        'metrics_history_url': reverse("machine_metrics_history", kwargs={"machine_name": machine.name}),
        'cache_key': f"machine:{request.user.pk}:{permissions_tag(request)}:{machine.pk}",
        'related_automations': automations_for(machine=machine.name) if can["automations"]["read"] else [],
        'automation_target_query': urlencode({"machine": machine.name}),
    })


@login_required
@never_cache
def machine_detail_data(request, machine_name):
    try:
        machine = Machine.objects.get(name=machine_name)
    except Machine.DoesNotExist:
        return JsonResponse({"error": "Machine not found."}, status=404)

    state = fetch_machine_state(machine)

    info = dict(state["info"])
    if "error" not in info:
        try:
            info["uptime"] = format_seconds(info.get("uptime", 0))
            memory = float(info.get("memory", 1) or 1)
            storage = float(info.get("storage_capacity", 1) or 1)
            info["memory_util"] = f"{(float(info.get('memory_used', 0)) / memory) * 100:.2f}%"
            info["storage_util"] = f"{(float(info.get('storage_used', 0)) / storage) * 100:.2f}%"
            info["memory_used"] = format_bytes(info.get("memory_used", 0))
            info["memory"] = format_bytes(info.get("memory", 0))
            info["storage_used"] = format_bytes(info.get("storage_used", 0))
            info["storage_capacity"] = format_bytes(info.get("storage_capacity", 0))
        except Exception as error:
            info = {"error": str(error)}

    available = state["vms_available"]
    if isinstance(available, dict):
        vm_status = available
    else:
        vm_status = "available ✅" if available else "not available ❌"

    context = {
        "machine": machine,
        "info": info,
        "vm_status": vm_status,
        "vms": state["vms"],
        "sessions": shell_sessions(machine),
        "account_tunnels": state["account_tunnels"],
    }
    can = permission_map(request_permissions(request))
    parts = {
        "status": ("machine_status", True),
        "daemon_version": ("machine_daemon_version", True),
        "info": ("machine_info", True),
        "vms": ("machine_vms", can["vms"]["read"]),
        "sessions": ("machine_sessions", can["machines"]["update"]),
        "account_tunnels": ("machine_account_tunnels", can["networks"]["update"]),
    }
    return JsonResponse({
        name: render_to_string(f"partials/{template}.html", context, request=request)
        for name, (template, visible) in parts.items() if visible
    })


@login_required
@require_POST
def machine_delete(request, machine_name):
    try:
        delete_machine(machine_name)
    except OperationError as error:
        return HttpResponse(error.message, status=error.status)
    return redirect('index')

# util funcs
def format_bytes(bytes):
    if bytes == 0:
        return "0 Bytes"
    size_name = ("Bytes", "KB", "MB", "GB", "TB")
    i = int(math.floor(math.log(bytes, 1024)))
    p = math.pow(1024, i)
    s = round(bytes / p, 2)
    return f"{s} {size_name[i]}"

def format_seconds(seconds):
    # x days, y hours, z minutes, w seconds
    # x hours, y minutes, z seconds
    # x minutes, y seconds
    # x seconds
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if days > 0:
        return f"{days} days, {hours} hours, {minutes} minutes, {seconds} seconds"
    elif hours > 0:
        return f"{hours} hours, {minutes} minutes, {seconds} seconds"
    elif minutes > 0:
        return f"{minutes} minutes, {seconds} seconds"
    else:
        return f"{seconds} seconds"
