import re
import uuid

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import HttpResponse, redirect, render, reverse
from django.views.decorators.http import require_POST

from . import audit
from .access import redirect_if_allowed
from .api.base import respond, ui_endpoint
from .disconnect_session import disconnect_session
from .machine_views import get_machine
from .models import Machine, ProxySession
from .ops import NotFound, OperationError, daemon_request

GRAPHICS_TYPES = {"vnc", "spice", "none"}
# Must match the daemon's rule (daemon/vms/vmspec): letters, digits, '.' and '-',
# starting with a letter or digit, at most 32 characters.
VM_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,31}")


# --- shared operations (used by the UI views below and the JSON API) -------

def proxy_url_for_vm(machine, vm_name):
    return f"http://{machine.hostport}/api/vms/{vm_name}/proxy"


def display_url_for_vm(machine, vm_name):
    """The same display as a WebSocket, for the viewer on the VM page."""
    return f"http://{machine.hostport}/api/vms/{vm_name}/display"


def vm_session_urls(machine, vm_name):
    return (proxy_url_for_vm(machine, vm_name), display_url_for_vm(machine, vm_name))


def proxy_websocket_url(session):
    """Where a browser claims a session made with a claim token."""
    base = settings.PROXY_WEBSOCKET_URL or f"ws://{settings.PROXY_HOSTPORT}"
    return f"{base}/?token={session.claim_token}"


def _daemon_error(response):
    """The daemon's own words for what went wrong."""
    try:
        return response.json()["error"]
    except (ValueError, KeyError, TypeError):
        return response.text


def _daemon_json(machine, method, path, *, error_prefix, timeout=settings.DEFAULT_TIMEOUT, **kwargs):
    try:
        response = daemon_request(machine, method, path, timeout=timeout, **kwargs)
    except Exception as error:
        raise OperationError(f"{error_prefix}: {error}", status=503)
    if response.status_code != 200:
        raise OperationError(f"{error_prefix}: {_daemon_error(response)}", status=response.status_code if response.status_code >= 400 else 502)
    try:
        return response.json()
    except ValueError:
        return None


def machine_info(machine):
    return _daemon_json(machine, "GET", "/api/info", error_prefix="error fetching machine info")


def list_vms(machine):
    return _daemon_json(machine, "GET", "/api/vms/list", error_prefix="error listing VMs")


def get_vm(machine, vm_name):
    vm = _daemon_json(
        machine, "GET", "/api/vms/get", params={"name": vm_name},
        error_prefix="error fetching VM details",
    )
    if not isinstance(vm, dict):
        raise OperationError("error fetching VM details: unexpected response", status=502)
    if vm.get("error"):
        raise OperationError(f"error fetching VM details: {vm['error']}", status=503)
    return vm


def vm_create_options(machine):
    """Boot files and resource limits the create-VM form offers."""
    info = machine_info(machine) or {}
    boot_files = _daemon_json(
        machine, "GET", "/api/vms/boot-files", error_prefix="error fetching boot files",
    )
    return {
        "boot_files": boot_files or [],
        "max_memory_mb": info.get("memory", 0) // 1024 // 1024,
        "max_cpus": info.get("cpu_num", 0),
        "max_disk_gb": info.get("storage_capacity", 0) // 1024 // 1024 // 1024,
    }


def create_vm_on_machine(machine, *, name, vcpus, memory_mb, boot_file, disk_gb, graphics_type):
    name = (name or "").strip()
    if not VM_NAME_RE.fullmatch(name):
        raise OperationError(
            "VM names must start with a letter or digit, use only letters, digits, "
            "'.' and '-', and be at most 32 characters."
        )
    try:
        vcpus = int(vcpus)
        memory_mb = float(memory_mb)
        disk_gb = float(disk_gb)
    except (TypeError, ValueError):
        raise OperationError("vcpus, memory_mb and disk_gb must be numbers.")
    if vcpus < 1 or memory_mb <= 0 or disk_gb <= 0:
        raise OperationError("vcpus, memory_mb and disk_gb must be positive.")
    if not boot_file:
        raise OperationError("Choose a boot file.")
    _daemon_json(
        machine, "POST", "/api/vms/create", timeout=None,
        error_prefix="Failed to create VM",
        json={
            'name': name,
            'vcpus': vcpus,
            'memory_mib': round(memory_mb * 0.9536743),  # convert to MiB
            'boot_file': boot_file,
            'disk_gib': round(disk_gb * 0.9313226),  # convert to GiB
            'graphics_type': graphics_type,
        },
    )
    return name


def _whole_number(value, field):
    try:
        number = int(value)
        if number != float(value) or number < 1:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise OperationError(f"{field} must be a whole number of at least 1.")
    return number


def update_vm(machine, vm_name, *, vcpus=None, memory_mib=None, disk_gib=None, boot_file=None, graphics_type=None):
    """Change a stopped VM's configuration. What is None stays as it is."""
    changes = {
        field: _whole_number(value, field)
        for field, value in (("vcpus", vcpus), ("memory_mib", memory_mib), ("disk_gib", disk_gib))
        if value is not None
    }
    if graphics_type:
        if graphics_type not in {"vnc", "spice"}:
            raise OperationError("graphics_type must be vnc or spice.")
        changes["graphics_type"] = graphics_type
    if boot_file:
        changes["boot_file"] = boot_file
    if not changes:
        raise OperationError("Nothing to change.")

    vm = get_vm(machine, vm_name)
    if vm.get("status") != "stopped":
        raise OperationError("Stop the VM to change its configuration.", status=409)
    current = vm["config"]
    if changes.get("disk_gib", current["disk_gib"]) < current["disk_gib"]:
        raise OperationError(f"The disk can't be made smaller than it is ({current['disk_gib']} GiB).")
    # Daemons from before VMs could be edited ignore fields they don't know, but fail
    # when they get a CPU count for a stopped VM. So send everything, not only what changes.
    config = {field: current[field] for field in ("vcpus", "memory_mib", "disk_gib", "boot_file", "graphics_type")}
    _daemon_json(
        machine, "PATCH", "/api/vms/update", timeout=None, error_prefix="Failed to update VM",
        json={"name": vm_name, **config, **changes},
    )


def vm_power_action(machine, vm_name, action, force=False):
    """Start, stop or restart a VM. ``force`` applies to stop and restart."""
    if action not in {"start", "stop", "restart"}:
        raise OperationError("Unknown VM action.")
    path = f"/api/vms/{action}"
    params = None if action == "start" else {"force": "true" if force else "false"}
    _daemon_json(
        machine, "POST", path, params=params, json={"name": vm_name}, timeout=None,
        error_prefix=f"Failed to {action} VM",
    )


def delete_vm(machine, vm_name):
    _daemon_json(
        machine, "POST", "/api/vms/delete", json={"name": vm_name}, timeout=None,
        error_prefix="Failed to delete VM",
    )


def vm_sessions(machine, vm_name):
    return list(ProxySession.objects.filter(
        proxy_url__in=vm_session_urls(machine, vm_name), machine=machine,
    ))


def create_vm_session(machine, vm_name):
    """Create a remote-display proxy session for a VM; returns it.

    VNC/SPICE clients can't present a token, so the proxy gives a raw session to
    the first raw connection within PROXY_SESSION_CLAIM_SECONDS. Allowing only one
    open raw session at a time keeps that unambiguous.
    """
    ProxySession.delete_expired_unclaimed()
    unclaimed = ProxySession.objects.filter(claimed=False, initial_req_is_http=False).select_related("machine").first()
    if unclaimed is not None:
        raise OperationError(
            f"There is an unclaimed session on machine {unclaimed.machine.name}. "
            f"Please claim or disconnect it first (it expires {settings.PROXY_SESSION_CLAIM_SECONDS} seconds after it was created).",
            status=409,
        )
    return ProxySession.objects.create(
        proxy_url=proxy_url_for_vm(machine, vm_name),
        machine=machine,
        session_id=str(uuid.uuid4()),
        initial_req_is_http=False,
    )


def create_display_session(machine, vm_name):
    """Create a session for the in-browser display of a VM.

    Like a shell session it carries a one-time ``claim_token``, so it can't be
    claimed by anyone else and any number can be open.
    """
    if not settings.PROXY_HOSTPORT:
        raise OperationError(
            "The proxy isn't set up in the console (PROXY_HOSTPORT), so displays can't be opened.", status=503,
        )
    vm = get_vm(machine, vm_name)
    if vm.get("status") != "running":
        raise OperationError("Start the VM to see its display.", status=409)
    if "browser_display" not in vm:
        raise OperationError(
            "This machine's daemon is too old to show displays in the browser. Update it to the latest release.",
            status=502,
        )
    if not vm["browser_display"]:
        raise OperationError(
            "This VM was started without a display that browsers can show. Stop it and start it again to add one.",
            status=409,
        )
    ProxySession.delete_expired_unclaimed()
    token, token_hash = ProxySession.new_claim_token()
    session = ProxySession.objects.create(
        proxy_url=display_url_for_vm(machine, vm_name),
        machine=machine,
        session_id=str(uuid.uuid4()),
        initial_req_is_http=True,
        claim_token_hash=token_hash,
    )
    session.claim_token = token
    return session


def close_session(machine, session_id, proxy_urls=None):
    """Delete a proxy session (VM or shell) and disconnect it if claimed."""
    sessions = ProxySession.objects.filter(machine=machine, session_id=session_id)
    if proxy_urls is not None:
        sessions = sessions.filter(proxy_url__in=proxy_urls)
    session = sessions.first()
    if session is None:
        raise NotFound("Session not found.")
    claimed = session.claimed
    session.delete()
    if claimed:
        disconnect_session(session_id)


def start_iso_download(machine, url):
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise OperationError("Enter an http(s) URL to download.")
    try:
        response = daemon_request(machine, "POST", "/api/vms/download-iso", json={"url": url}, timeout=None)
    except Exception as error:
        raise OperationError(f"error downloading ISO: {error}", status=503)
    if response.status_code != 200:
        raise OperationError(f"download iso error: {response.text}", status=504)


# --- UI views ---------------------------------------------------------------

def _error_response(request, error):
    audit.annotate(request, error=error.message)
    return HttpResponse(error.message, status=error.status)


@login_required
def create_vm(request, machine_name):
    try:
        machine = get_machine(machine_name)
        if request.method == 'POST':
            name = create_vm_on_machine(
                machine,
                name=request.POST.get('vm_name'),
                vcpus=request.POST.get('vcpus'),
                memory_mb=request.POST.get('memory_mb'),
                boot_file=request.POST.get('boot_file'),
                disk_gb=request.POST.get('disk_gb'),
                graphics_type=request.POST.get('graphics_type'),
            )
            return redirect_if_allowed(request, 'vm_detail', machine_name=machine_name, vm_name=name)
        options = vm_create_options(machine)
    except OperationError as error:
        return _error_response(request, error)
    return render(request, 'create_vm.html', {'machine_name': machine_name, **options})


@login_required
def vm_detail(request, machine_name, vm_name):
    try:
        machine = get_machine(machine_name)
        vm = get_vm(machine, vm_name)
    except OperationError as error:
        return _error_response(request, error)

    proxy_enabled = bool(settings.PROXY_HOSTPORT)
    return render(request, 'vm_detail.html', {
        'machine': machine,
        'vm': vm,
        'sessions': vm_sessions(machine, vm_name),
        'error': request.GET.get('error', ''),
        'proxy_enabled': proxy_enabled,
    })


@login_required
def vm_edit(request, machine_name, vm_name):
    error = None
    try:
        machine = get_machine(machine_name)
        if request.method == 'POST':
            values = {
                field: request.POST.get(field, '')
                for field in ('vcpus', 'memory_mib', 'disk_gib', 'boot_file', 'graphics_type')
            }
            try:
                update_vm(machine, vm_name, **values)
                return redirect_if_allowed(request, 'vm_detail', machine_name=machine_name, vm_name=vm_name)
            except OperationError as failure:
                error = failure
                audit.annotate(request, error=error.message)
        vm = get_vm(machine, vm_name)
        if vm.get('status') != 'stopped' and error is None:
            return redirect_if_allowed(request, 'vm_detail', machine_name=machine_name, vm_name=vm_name)
        options = vm_create_options(machine)
    except OperationError as failure:
        return _error_response(request, failure)

    config = vm['config']
    # What the VM has now can always be kept, such as a launched VM's own boot image.
    boot_files = options['boot_files']
    if config['boot_file'] not in boot_files:
        boot_files = [config['boot_file'], *boot_files]
    return render(request, 'edit_vm.html', {
        'machine': machine,
        'vm': vm,
        'vm_name': vm_name,
        'values': values if error else config,
        'error': error.message if error else '',
        'boot_files': boot_files,
        'max_cpus': max(options['max_cpus'], config['vcpus']),
        'max_memory_mib': max(options['max_memory_mb'], config['memory_mib']),
        'max_disk_gib': max(options['max_disk_gb'], config['disk_gib']),
    }, status=error.status if error else 200)


def _power_view(action):
    @login_required
    @require_POST
    def view(request, machine_name, vm_name):
        try:
            machine = get_machine(machine_name)
            vm_power_action(machine, vm_name, action, force=request.POST.get('force') == 'true')
        except OperationError as error:
            return _error_response(request, error)
        return redirect_if_allowed(request, 'vm_detail', machine_name=machine_name, vm_name=vm_name)
    view.__name__ = f"vm_{action}"
    return view


vm_start = _power_view("start")
vm_stop = _power_view("stop")
vm_restart = _power_view("restart")


@login_required
@require_POST
def vm_delete(request, machine_name, vm_name):
    try:
        delete_vm(get_machine(machine_name), vm_name)
    except OperationError as error:
        return _error_response(request, error)
    return redirect_if_allowed(request, 'machine_detail', machine_name=machine_name)


@login_required
@require_POST
def vm_connect(request, machine_name, vm_name):
    try:
        machine = get_machine(machine_name)
        session = create_vm_session(machine, vm_name)
    except OperationError as error:
        if error.status == 409:
            audit.annotate(request, error=error.message)
            return redirect(
                reverse('vm_detail', kwargs={'machine_name': machine_name, 'vm_name': vm_name})
                + f"?error={error.message}"
            )
        return _error_response(request, error)
    audit.annotate(request, metadata={"session_id": session.session_id})
    return redirect_if_allowed(request, 'vm_detail', machine_name=machine_name, vm_name=vm_name)


def _open_display(request, machine_name, vm_name):
    session = create_display_session(get_machine(machine_name), vm_name)
    audit.annotate(request, metadata={"session_id": session.session_id})
    return respond({"websocket_url": proxy_websocket_url(session)}, status=201)


vm_display = ui_endpoint(POST=_open_display)


@login_required
@require_POST
def vm_disconnect(request, machine_name, vm_name, session_id):
    try:
        machine = get_machine(machine_name)
        close_session(machine, session_id, proxy_urls=vm_session_urls(machine, vm_name))
    except OperationError as error:
        return _error_response(request, error)
    return redirect_if_allowed(request, 'vm_detail', machine_name=machine_name, vm_name=vm_name)


@login_required
def download_iso(request, machine_name):
    try:
        machine = get_machine(machine_name)
        if request.method == 'POST':
            start_iso_download(machine, request.POST.get('url'))
    except OperationError as error:
        return _error_response(request, error)
    return render(request, 'download_iso.html', {"machine": machine})
