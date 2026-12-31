"""v1 JSON API. Every endpoint mirrors something the web console can do.

See frontend/API.md for the reference documentation.
"""

from django.conf import settings
from django.http import HttpResponse, StreamingHttpResponse
from django.utils.dateparse import parse_datetime

from .. import audit
from ..api_key_permissions import (
    AUDIT_LOG_READ_PERMISSION,
    RESTART_DEPLOYMENT_PERMISSION,
    VALID_PERMISSIONS,
)
from ..api_key_views import issue_api_key, revoke_key
from ..automation_views import (
    clear_automation_logs,
    create_automation_record,
    delete_automation_record,
    get_automation,
    list_automations,
    run_automation,
    set_automation_enabled,
    update_automation_record,
)
from ..cloudflare_views import apply_cloudflare_settings, cloudflare_settings_summary
from ..email_views import apply_email_settings, email_settings_summary
from ..k3_views import (
    _health_check,
    create_deployment,
    delete_deployment_and_service,
    deployment_details,
    metrics_response,
    parse_env,
    parse_port_mappings,
    restart_deployment_pods,
    set_health_check,
    start_deployment_replicas,
    stop_deployment_replicas,
    stream_pod_logs,
    update_deployment_spec,
)
from ..kubernetes_views import apply_kubernetes_settings, kubernetes_settings_summary
from ..machine_views import create_machine, delete_machine, fetch_machine_state, get_machine, shell_sessions
from ..models import APIKey, AuditLog, Machine, ProxySession
from ..ops import NotFound, OperationError
from .. import launch_views as launching, shared_folder_views as shared
from ..shell_views import create_shell_session, shell_proxy_url, shell_websocket_url
from ..tunnels_views import (
    _network_data_context,
    add_deployment_public_route,
    add_machine_public_route,
    link_tunnel,
    public_route_options,
    public_routes_for_deployment,
    remove_deployment_public_route,
    remove_machine_public_route,
    unlink_tunnel,
)
from ..image_inspect import inspect_image
from ..usage_history import deployment_history, machine_history
from ..views import _dashboard_deployments
from ..vm_views import (
    close_session,
    create_display_session,
    create_vm_on_machine,
    create_vm_session,
    delete_vm,
    get_vm,
    list_vms,
    display_url_for_vm,
    proxy_websocket_url,
    start_iso_download,
    vm_create_options,
    update_vm,
    vm_power_action,
    vm_session_urls,
    vm_sessions,
)
from .base import APIError, body_fields, endpoint, require_superuser, respond


# --- serializers ----------------------------------------------------------------

def _session(session):
    return {
        "session_id": session.session_id,
        "claimed": session.claimed,
        "claimed_by": session.claimed_by,
        "created_at": session.created_at,
    }


def _machine(machine):
    return {"name": machine.name, "hostport": machine.hostport, "tunnels": machine.cf_tunnels or []}


def _api_key(api_key):
    return {
        "id": api_key.id,
        "name": api_key.name,
        "key_prefix": api_key.key_prefix,
        "permissions": api_key.permissions,
        "created_at": api_key.created_at,
        "last_used_at": api_key.last_used_at,
        "revoked_at": api_key.revoked_at,
        # "oauth" for an app someone connected through the MCP server's OAuth.
        "kind": "oauth" if api_key.oauth_client_id else "key",
    }


def _audit_entry(entry):
    return {
        "id": entry.id,
        "timestamp": entry.timestamp,
        "action": entry.action,
        "description": entry.description,
        "outcome": entry.outcome,
        "source": entry.source,
        "actor": entry.actor or None,
        "user_id": entry.user_id,
        "api_key_id": entry.api_key_id,
        "target_type": entry.target_type or None,
        "target_id": entry.target_id or None,
        "status_code": entry.status_code,
        "ip_address": entry.ipaddr,
        "user_agent": entry.user_agent,
        "metadata": entry.metadata,
    }


def _bool(value, field):
    if value in (None, ""):
        return False
    if isinstance(value, bool):
        return value
    raise APIError(f"{field} must be true or false.")


# --- identity -----------------------------------------------------------------

def me(request):
    return respond({
        "user": {"username": request.api_user.get_username(), "is_superuser": request.api_user.is_superuser},
        "api_key": _api_key(request.api_key),
    })


# --- machines -------------------------------------------------------------------

def machines_list(request):
    return respond({"machines": [_machine(m) for m in Machine.objects.order_by("name")]})


def machines_create(request):
    data = body_fields(request.api_data, ("name", "hostport", "secret_key"), required=("name", "hostport", "secret_key"))
    machine = create_machine(data["name"], data["hostport"], data["secret_key"])
    return respond(_machine(machine), status=201)


def machine_get(request, machine_name):
    machine = get_machine(machine_name)
    state = fetch_machine_state(machine)
    return respond({
        **_machine(machine),
        "info": state["info"],
        "vms_available": state["vms_available"],
        "vms": state["vms"],
        "account_tunnels": state["account_tunnels"],
        "shell_sessions": [_session(s) for s in shell_sessions(machine)],
    })


def machine_delete(request, machine_name):
    delete_machine(machine_name)
    return respond(status=204)


def machine_tunnel_link(request, machine_name):
    data = body_fields(request.api_data, ("tunnel_id", "name"), required=("tunnel_id",))
    machine = link_tunnel(machine_name, str(data["tunnel_id"]), data.get("name"))
    return respond(_machine(machine), status=201)


def machine_tunnel_unlink(request, machine_name, tunnel_id):
    unlink_tunnel(machine_name, tunnel_id)
    return respond(status=204)


def machine_iso_download(request, machine_name):
    data = body_fields(request.api_data, ("url",), required=("url",))
    start_iso_download(get_machine(machine_name), data["url"])
    return respond({"status": "downloading", "url": data["url"]}, status=202)


def shell_sessions_list(request, machine_name):
    machine = get_machine(machine_name)
    sessions = ProxySession.objects.filter(machine=machine, proxy_url=shell_proxy_url(machine))
    return respond({"sessions": [_session(s) for s in sessions]})


def shell_session_create(request, machine_name):
    body_fields(request.api_data, ())
    session = create_shell_session(get_machine(machine_name))
    audit.annotate(request, context={"session_id": session.session_id})
    return respond({
        **_session(session),
        "proxy_hostport": settings.PROXY_HOSTPORT,
        # shown once: the proxy only gives the shell to a client presenting it
        "claim_token": session.claim_token,
        "websocket_url": shell_websocket_url(session),
        "claim_within_seconds": settings.PROXY_SESSION_CLAIM_SECONDS,
    }, status=201)


def shell_session_close(request, machine_name, session_id):
    machine = get_machine(machine_name)
    close_session(machine, session_id, proxy_urls=(shell_proxy_url(machine),))
    return respond(status=204)


# --- virtual machines -------------------------------------------------------------

def vm_options(request, machine_name):
    return respond(vm_create_options(get_machine(machine_name)))


def vms_list(request, machine_name):
    return respond({"vms": list_vms(get_machine(machine_name)) or []})


def vms_create(request, machine_name):
    fields = ("name", "vcpus", "memory_mb", "disk_gb", "boot_file", "graphics_type")
    data = body_fields(request.api_data, fields, required=fields[:5])
    name = create_vm_on_machine(get_machine(machine_name), **{f: data.get(f) for f in fields})
    return respond({"machine": machine_name, "name": name}, status=201)


def _vm_sessions(machine, vm_name):
    browser_url = display_url_for_vm(machine, vm_name)
    return [{**_session(s), "browser": s.proxy_url == browser_url} for s in vm_sessions(machine, vm_name)]


def vm_get(request, machine_name, vm_name):
    machine = get_machine(machine_name)
    return respond({
        "vm": get_vm(machine, vm_name),
        "sessions": _vm_sessions(machine, vm_name),
    })


def vm_update(request, machine_name, vm_name):
    fields = ("vcpus", "memory_mib", "disk_gib", "boot_file", "graphics_type")
    data = body_fields(request.api_data, fields)
    machine = get_machine(machine_name)
    update_vm(machine, vm_name, **data)
    return respond({"vm": get_vm(machine, vm_name)})


def vm_delete(request, machine_name, vm_name):
    delete_vm(get_machine(machine_name), vm_name)
    return respond(status=204)


def _vm_power(action):
    def handler(request, machine_name, vm_name):
        data = body_fields(request.api_data, () if action == "start" else ("force",))
        force = _bool(data.get("force"), "force")
        vm_power_action(get_machine(machine_name), vm_name, action, force=force)
        return respond({"machine": machine_name, "name": vm_name, "action": action, "force": force})
    return handler


def vm_sessions_list(request, machine_name, vm_name):
    machine = get_machine(machine_name)
    return respond({"sessions": _vm_sessions(machine, vm_name)})


def vm_session_create(request, machine_name, vm_name):
    data = body_fields(request.api_data, ("browser",))
    browser = _bool(data.get("browser"), "browser")
    machine = get_machine(machine_name)
    session = create_display_session(machine, vm_name) if browser else create_vm_session(machine, vm_name)
    audit.annotate(request, context={"session_id": session.session_id})
    created = {
        **_session(session),
        "browser": browser,
        "proxy_hostport": settings.PROXY_HOSTPORT,
        "claim_within_seconds": settings.PROXY_SESSION_CLAIM_SECONDS,
    }
    if browser:
        # shown once, as for shell sessions
        created["websocket_url"] = proxy_websocket_url(session)
    return respond(created, status=201)


def vm_session_close(request, machine_name, vm_name, session_id):
    machine = get_machine(machine_name)
    close_session(machine, session_id, proxy_urls=vm_session_urls(machine, vm_name))
    return respond(status=204)


# --- deployments ----------------------------------------------------------------

DEPLOYMENT_CREATE_FIELDS = (
    "name", "image", "namespace", "replicas", "resources", "env", "ports",
    "expose_externally", "image_pull_policy", "persistent_storage", "health_check_url",
    "command", "args", "health_check",
)
DEPLOYMENT_UPDATE_FIELDS = (
    "replicas", "strategy", "image", "image_pull_policy", "resources", "ports", "env",
    "health_check_url", "command", "args", "health_check",
)


def _resources(value):
    if value in (None, ""):
        return None
    if not isinstance(value, dict) or set(value) - {"requests", "limits"}:
        raise APIError('resources must look like {"requests": {"cpu": "250m", "memory": "256Mi"}, "limits": {...}}')
    for section in value.values():
        if section is not None and (not isinstance(section, dict) or set(section) - {"cpu", "memory"}):
            raise APIError("resources.requests and resources.limits may only set cpu and memory.")
    return value


def deployments_list(request):
    by_namespace, warning = _dashboard_deployments()
    deployments = [d for namespace in sorted(by_namespace) for d in by_namespace[namespace]]
    if warning and not deployments and warning.startswith("Could not connect"):
        raise OperationError(warning, status=503)
    return respond({
        "deployments": [{k: v for k, v in d.items() if k != "display_name"} for d in deployments],
        "warning": warning,
    })


def image_get(request):
    image = request.GET.get("image", "").strip()
    if not image:
        raise APIError("image is required.")
    return respond(inspect_image(image))


def deployments_create(request):
    data = body_fields(request.api_data, DEPLOYMENT_CREATE_FIELDS, required=("name", "image"))
    storage = data.get("persistent_storage")
    if storage is not None and not isinstance(storage, dict):
        raise APIError('persistent_storage must look like {"size": "1Gi", "mount_path": "/data"}')
    namespace, name = create_deployment(
        name=data["name"],
        image=data["image"],
        namespace=data.get("namespace") or "default",
        replicas=data.get("replicas", 1),
        resources=_resources(data.get("resources")),
        env=parse_env(data.get("env")),
        ports=parse_port_mappings(data.get("ports") or []),
        expose_externally=_bool(data.get("expose_externally"), "expose_externally"),
        image_pull_policy=data.get("image_pull_policy"),
        persistent_storage=storage,
        health_check_url=data.get("health_check_url") or "",
        command=data.get("command"),
        args=data.get("args"),
        health_check=data.get("health_check"),
    )
    audit.annotate(request, context={"deployment_name": name, "namespace": namespace})
    return respond({"namespace": namespace, "name": name}, status=201)


def deployment_get(request, namespace, deployment_name):
    return respond(deployment_details(namespace, deployment_name))


def deployment_update(request, namespace, deployment_name):
    data = body_fields(request.api_data, DEPLOYMENT_UPDATE_FIELDS)
    if not data:
        raise APIError("Send at least one field to change.")
    changes = {}
    for field in ("replicas", "strategy", "image", "image_pull_policy", "command", "args", "health_check"):
        if field in data:
            changes[field] = data[field]
    if "resources" in data:
        changes["resources"] = _resources(data["resources"]) or {}
    if "ports" in data:
        changes["ports"] = parse_port_mappings(data["ports"] or [])
    if "env" in data:
        changes["env"] = parse_env(data["env"])

    record = None
    if "health_check_url" in data:
        # Validate before touching Kubernetes so a bad URL changes nothing.
        _health_check(data["health_check_url"] or "")
    if changes:
        record = update_deployment_spec(namespace, deployment_name, changes)
    if "health_check_url" in data:
        record = set_health_check(namespace, deployment_name, data["health_check_url"] or "")
    return respond({
        "namespace": namespace,
        "name": deployment_name,
        "replicas_desired": record.replicas_desired,
        "service_name": record.service_name,
        "health_check_url": record.health_check_url,
    })


def deployment_delete(request, namespace, deployment_name):
    delete_deployment_and_service(namespace, deployment_name)
    return respond(status=204)


def deployment_start(request, namespace, deployment_name):
    body_fields(request.api_data, ())
    replicas = start_deployment_replicas(namespace, deployment_name)
    return respond({"status": "starting", "namespace": namespace, "deployment": deployment_name, "replicas": replicas}, status=202)


def deployment_stop(request, namespace, deployment_name):
    body_fields(request.api_data, ())
    stop_deployment_replicas(namespace, deployment_name)
    return respond({"status": "stopping", "namespace": namespace, "deployment": deployment_name}, status=202)


def deployment_restart(request, namespace, deployment_name):
    body_fields(request.api_data, ())
    restart_deployment_pods(namespace, deployment_name)
    return respond({"status": "restarting", "namespace": namespace, "deployment": deployment_name}, status=202)


def deployment_metrics(request, namespace, deployment_name):
    return metrics_response(namespace, deployment_name)


def deployment_routes_list(request, namespace, deployment_name):
    routes, status = public_routes_for_deployment(None, namespace, deployment_name)
    return respond({"status": status, "routes_by_port": routes})


ROUTE_CREATE_FIELDS = ("machine_name", "tunnel_id", "zone_id", "subdomain", "protocol", "service_port", "path")
ROUTE_DELETE_FIELDS = ("machine_name", "tunnel_id", "hostname", "service_url", "service_port", "path")


def deployment_route_create(request, namespace, deployment_name):
    data = body_fields(request.api_data, ROUTE_CREATE_FIELDS, required=ROUTE_CREATE_FIELDS[:-1])
    hostname = add_deployment_public_route(namespace, deployment_name, data)
    audit.annotate(request, context={"hostname": hostname})
    return respond({"hostname": hostname, "url": f"https://{hostname}"}, status=201)


def deployment_route_delete(request, namespace, deployment_name):
    data = body_fields(request.api_data, ROUTE_DELETE_FIELDS, required=ROUTE_DELETE_FIELDS[:-1])
    remove_deployment_public_route(namespace, deployment_name, data)
    return respond(status=204)


def deployment_route_options(request, namespace, deployment_name):
    return respond(public_route_options())


def pod_logs(request, namespace, pod_name):
    try:
        tail_lines = int(request.GET.get("tail_lines", 100))
    except ValueError:
        raise APIError("tail_lines must be a whole number.")
    if not 1 <= tail_lines <= 10000:
        raise APIError("tail_lines must be between 1 and 10000.")
    follow = request.GET.get("follow", "false").lower() == "true"
    chunks = stream_pod_logs(namespace, pod_name, tail_lines=tail_lines, follow=follow)
    if follow:
        return StreamingHttpResponse(chunks, content_type="text/plain")
    body = b"".join(c if isinstance(c, bytes) else str(c).encode() for c in chunks)
    return HttpResponse(body, content_type="text/plain; charset=utf-8")


# --- automations --------------------------------------------------------------------

def automations_list(request):
    return respond({"automations": list_automations()})


AUTOMATION_DEFINITION_FIELDS = ("name", "description", "trigger", "conditions", "actions", "cooldown_seconds")


def automations_create(request):
    data = request.api_data
    if "action" in data and "actions" not in data:
        # version 1 body: {trigger, condition, action}
        data = body_fields(data, ("name", "trigger", "condition", "action", "enabled"), required=("trigger", "action"))
    else:
        data = body_fields(data, AUTOMATION_DEFINITION_FIELDS + ("enabled",), required=("name", "trigger", "actions"))
    definition = {k: v for k, v in data.items() if k != "enabled"}
    automation = create_automation_record(
        definition, enabled=bool(data.get("enabled")), permissions=request.api_key.permissions,
    )
    audit.annotate(request, context={"automation_id": automation["id"]})
    return respond(automation, status=201)


def automation_update(request, automation_id):
    data = body_fields(request.api_data, AUTOMATION_DEFINITION_FIELDS, required=("name", "trigger", "actions"))
    return respond(update_automation_record(automation_id, data, permissions=request.api_key.permissions))


def automation_run(request, automation_id):
    data = body_fields(request.api_data, ("dry_run",))
    result = run_automation(
        automation_id, dry_run=bool(data.get("dry_run")), permissions=request.api_key.permissions,
    )
    if data.get("dry_run"):
        return respond(result)
    return respond({"id": automation_id, "status": "started"}, status=202)


def automation_get(request, automation_id):
    return respond(get_automation(automation_id))


def automation_delete(request, automation_id):
    delete_automation_record(automation_id)
    return respond(status=204)


def _automation_state(enabled):
    def handler(request, automation_id):
        body_fields(request.api_data, ())
        set_automation_enabled(automation_id, enabled, permissions=request.api_key.permissions)
        return respond({"id": automation_id, "enabled": enabled})
    return handler


def automation_clear_logs(request, automation_id):
    body_fields(request.api_data, ())
    clear_automation_logs(automation_id)
    return respond({"id": automation_id, "runs": []})


# --- network ---------------------------------------------------------------------

def network(request):
    try:
        context = _network_data_context(None)
    except Exception as error:
        raise OperationError(str(error), status=503)
    return respond(context)


def network_route_options(request):
    machine_name = request.GET.get("machine_name", "").strip()
    if not machine_name:
        raise APIError("Pass ?machine_name= to choose a registered machine.")
    get_machine(machine_name)
    return respond(public_route_options(machine_name=machine_name))


NETWORK_ROUTE_CREATE_FIELDS = ROUTE_CREATE_FIELDS + ("service_name", "namespace")


def network_route_create(request):
    data = body_fields(request.api_data, NETWORK_ROUTE_CREATE_FIELDS, required=ROUTE_CREATE_FIELDS[:-1])
    hostname = add_machine_public_route(data)
    audit.annotate(request, context={"hostname": hostname})
    return respond({"hostname": hostname, "url": f"https://{hostname}"}, status=201)


def network_route_delete(request):
    data = body_fields(request.api_data, ROUTE_DELETE_FIELDS, required=ROUTE_DELETE_FIELDS[:-1])
    remove_machine_public_route(data)
    return respond(status=204)


# --- settings -------------------------------------------------------------------

KUBERNETES_FIELDS = ("api_server", "token", "ca_cert", "client_cert", "client_key", "clear_saved_credentials")
CLOUDFLARE_FIELDS = ("account_id", "api_token", "clear_saved_credentials")
EMAIL_FIELDS = ("email_address", "domain", "api_key", "clear_saved_credentials")


def settings_all(request):
    return respond({
        "kubernetes": kubernetes_settings_summary(),
        "cloudflare": cloudflare_settings_summary(),
        "email": email_settings_summary(),
    })


def _settings_handlers(summary, apply, fields, extra_test_fields=()):
    def get(request):
        return respond(summary())

    def put(request):
        data = body_fields(request.api_data, fields)
        result = apply(data, test=False)
        message = result[0] if isinstance(result, tuple) else result
        return respond({"message": message, **summary()})

    def test(request):
        data = body_fields(request.api_data, fields + extra_test_fields)
        result = apply(data, test=True)
        message = result[0] if isinstance(result, tuple) else result
        return respond({"message": message})

    return get, put, test


k8s_get, k8s_put, k8s_test = _settings_handlers(kubernetes_settings_summary, apply_kubernetes_settings, KUBERNETES_FIELDS)
cf_get, cf_put, cf_test = _settings_handlers(cloudflare_settings_summary, apply_cloudflare_settings, CLOUDFLARE_FIELDS)
email_get, email_put, email_test = _settings_handlers(
    email_settings_summary, apply_email_settings, EMAIL_FIELDS, extra_test_fields=("test_email",),
)


# --- API keys ----------------------------------------------------------------------

def api_keys_list(request):
    keys = APIKey.objects.filter(user=request.api_user).order_by("-created_at")
    return respond({"api_keys": [_api_key(k) for k in keys]})


def api_keys_create(request):
    data = body_fields(request.api_data, ("name", "permissions"), required=("name", "permissions"))
    # A key can only hand out permissions it holds itself.
    api_key, raw_key = issue_api_key(
        request.api_user, data["name"], data["permissions"], allowed=request.api_key.permissions,
    )
    audit.annotate(request, context={"key_id": api_key.id}, metadata={"key_prefix": api_key.key_prefix})
    return respond({**_api_key(api_key), "key": raw_key}, status=201)


def _own_key(request, key_id):
    api_key = APIKey.objects.filter(id=key_id, user=request.api_user).first()
    if api_key is None:
        raise NotFound("API key not found.")
    audit.annotate(request, context={"key_name": api_key.name})
    return api_key


def api_key_get(request, key_id):
    return respond(_api_key(_own_key(request, key_id)))


def api_key_revoke(request, key_id):
    _own_key(request, key_id)
    revoke_key(request.api_user, key_id)
    return respond(status=204)


# --- audit log (read-only, superusers) ---------------------------------------------

AUDIT_FILTERS = ("action", "action_prefix", "actor", "source", "outcome", "target_type", "target_id", "api_key_id")


def audit_log_list(request):
    require_superuser(request)
    entries = AuditLog.objects.all().order_by("-id")
    params = request.GET
    unknown = set(params) - set(AUDIT_FILTERS) - {"since", "until", "before", "limit"}
    if unknown:
        raise APIError(f"Unknown query parameters: {', '.join(sorted(unknown))}.")

    filters = {
        "action": "action",
        "action_prefix": "action__startswith",
        "actor": "actor",
        "source": "source",
        "outcome": "outcome",
        "target_type": "target_type",
        "target_id": "target_id",
        "api_key_id": "api_key_id",
    }
    for param, lookup in filters.items():
        if params.get(param):
            entries = entries.filter(**{lookup: params[param]})
    for param, lookup in (("since", "timestamp__gte"), ("until", "timestamp__lt")):
        if params.get(param):
            value = parse_datetime(params[param])
            if value is None:
                raise APIError(f"{param} must be an ISO 8601 date and time.")
            entries = entries.filter(**{lookup: value})
    if params.get("before"):
        try:
            entries = entries.filter(id__lt=int(params["before"]))
        except ValueError:
            raise APIError("before must be an entry ID.")
    try:
        limit = int(params.get("limit", 100))
    except ValueError:
        raise APIError("limit must be a whole number.")
    if not 1 <= limit <= 500:
        raise APIError("limit must be between 1 and 500.")

    page = list(entries.select_related(None)[: limit + 1])
    has_more = len(page) > limit
    page = page[:limit]
    audit.annotate(request, metadata={"filters": {k: params[k] for k in params}, "returned": len(page)})
    return respond({
        "entries": [_audit_entry(e) for e in page],
        "next_before": page[-1].id if has_more else None,
    })


def audit_log_get(request, entry_id):
    require_superuser(request)
    entry = AuditLog.objects.filter(id=entry_id).first()
    if entry is None:
        raise NotFound("Audit log entry not found.")
    return respond(_audit_entry(entry))


# --- endpoint table --------------------------------------------------------------

M_R, M_W = "machines:read", "machines:write"
V_R, V_W = "vms:read", "vms:write"
D_R, D_W = "deployments:read", "deployments:write"
A_R, A_W = "automations:read", "automations:write"
N_R, N_W = "network:read", "network:write"
S_R, S_W = "settings:read", "settings:write"
K_R, K_W = "api_keys:read", "api_keys:write"
ANY = tuple(sorted(VALID_PERMISSIONS))  # /me works with any key

api_me = endpoint(GET=(ANY, me))
api_machines = endpoint(GET=(M_R, machines_list), POST=(M_W, machines_create))
api_machine = endpoint(GET=(M_R, machine_get), DELETE=(M_W, machine_delete))
api_machine_metrics_history = endpoint(GET=(M_R, machine_history))
api_machine_tunnels = endpoint(POST=(M_W, machine_tunnel_link))
api_machine_tunnel = endpoint(DELETE=(M_W, machine_tunnel_unlink))
api_machine_isos = endpoint(POST=(V_W, machine_iso_download))
api_machine_shell_sessions = endpoint(GET=("shell", shell_sessions_list), POST=("shell", shell_session_create))
api_machine_shell_session = endpoint(DELETE=("shell", shell_session_close))
api_vm_options = endpoint(GET=(V_R, vm_options))
api_vms = endpoint(GET=(V_R, vms_list), POST=(V_W, vms_create))
api_vm = endpoint(GET=(V_R, vm_get), PATCH=(V_W, vm_update), DELETE=(V_W, vm_delete))
api_vm_start = endpoint(POST=(V_W, _vm_power("start")))
api_vm_stop = endpoint(POST=(V_W, _vm_power("stop")))
api_vm_restart = endpoint(POST=(V_W, _vm_power("restart")))
api_vm_sessions = endpoint(GET=(V_R, vm_sessions_list), POST=(V_W, vm_session_create))
api_vm_session = endpoint(DELETE=(V_W, vm_session_close))
api_launch_options = endpoint(GET=(V_R, launching.options_get))
api_launches = endpoint(POST=(V_W, launching.launch_create))
api_vm_launch = endpoint(GET=(V_R, launching.launch_get), DELETE=(V_W, launching.launch_cancel))
api_vm_launch_content = endpoint(PUT=(V_W, launching.launch_upload))
api_vm_shared_folder = endpoint(
    GET=(V_R, shared.folder_get), PUT=(V_W, shared.folder_set), DELETE=(V_W, shared.folder_delete),
)
api_vm_shared_files = endpoint(
    GET=(V_R, shared.files_list), POST=(V_W, shared.files_create),
    PATCH=(V_W, shared.files_move), DELETE=(V_W, shared.files_delete),
)
api_vm_shared_content = endpoint(GET=(V_R, shared.content_get), PUT=(V_W, shared.content_put))
api_image = endpoint(GET=(D_R, image_get))
api_deployments = endpoint(GET=(D_R, deployments_list), POST=(D_W, deployments_create))
api_deployment = endpoint(GET=(D_R, deployment_get), PATCH=(D_W, deployment_update), DELETE=(D_W, deployment_delete))
api_deployment_start = endpoint(POST=(D_W, deployment_start))
api_deployment_stop = endpoint(POST=(D_W, deployment_stop))
api_restart_deployment = endpoint(POST=((D_W, RESTART_DEPLOYMENT_PERMISSION), deployment_restart))
api_deployment_metrics = endpoint(GET=(D_R, deployment_metrics))
api_deployment_metrics_history = endpoint(GET=(D_R, deployment_history))
api_deployment_public_routes = endpoint(
    GET=((D_R, N_R), deployment_routes_list),
    POST=(N_W, deployment_route_create),
    DELETE=(N_W, deployment_route_delete),
)
api_deployment_public_route_options = endpoint(GET=((D_R, N_R), deployment_route_options))
api_pod_logs = endpoint(GET=(D_R, pod_logs))
api_automations = endpoint(GET=(A_R, automations_list), POST=(A_W, automations_create))
api_automation = endpoint(GET=(A_R, automation_get), PUT=(A_W, automation_update), DELETE=(A_W, automation_delete))
api_automation_run = endpoint(POST=(A_W, automation_run))
api_automation_enable = endpoint(POST=(A_W, _automation_state(True)))
api_automation_disable = endpoint(POST=(A_W, _automation_state(False)))
api_automation_clear_error_logs = endpoint(POST=(A_W, automation_clear_logs))
api_network = endpoint(GET=(N_R, network))
api_network_public_route_options = endpoint(GET=(N_R, network_route_options))
api_network_public_routes = endpoint(POST=(N_W, network_route_create), DELETE=(N_W, network_route_delete))
api_settings = endpoint(GET=(S_R, settings_all))
api_settings_kubernetes = endpoint(GET=(S_R, k8s_get), PUT=(S_W, k8s_put))
api_settings_kubernetes_test = endpoint(POST=(S_W, k8s_test))
api_settings_cloudflare = endpoint(GET=(S_R, cf_get), PUT=(S_W, cf_put))
api_settings_cloudflare_test = endpoint(POST=(S_W, cf_test))
api_settings_email = endpoint(GET=(S_R, email_get), PUT=(S_W, email_put))
api_settings_email_test = endpoint(POST=(S_W, email_test))
api_api_keys = endpoint(GET=(K_R, api_keys_list), POST=(K_W, api_keys_create))
api_api_key = endpoint(GET=(K_R, api_key_get), DELETE=(K_W, api_key_revoke))
# Read-only on purpose: there is no endpoint that changes the audit log.
api_audit_log = endpoint(GET=(AUDIT_LOG_READ_PERMISSION, audit_log_list))
api_audit_log_entry = endpoint(GET=(AUDIT_LOG_READ_PERMISSION, audit_log_get))
