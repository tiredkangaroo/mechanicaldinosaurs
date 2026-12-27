"""A machine's systemd services: see, control, make, edit and delete them.

The daemon does the work (daemon/services); the console stores nothing. Only for
superusers: whoever can write a service can run anything on the machine as root, and
service files often have secrets in them.
"""

from functools import wraps

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET

from . import audit
from .api.base import APIError, body_fields, respond, ui_endpoint
from .errors import error_page
from .machine_views import get_machine
from .ops import OperationError
from .shared_folder_views import daemon_call, daemon_json, whole_number

PATH = "/api/services"
ACTIONS = {
    "start": "started", "stop": "stopped", "restart": "restarted", "enable": "enabled", "disable": "disabled",
}
# (connect, read): the daemon waits up to 20 seconds for a service to start or stop
CHANGE_TIMEOUT = (2, 60)


def _daemon(call, machine_name, method, path, **kwargs):
    return call(get_machine(machine_name), method, PATH + path, feature="managing services", **kwargs)


# --- data for the pages (request.api_data holds the JSON body) ---------------------------

def _superuser(handler):
    @wraps(handler)
    def wrapped(request, **kwargs):
        if not request.user.is_superuser:
            raise APIError("Only superusers can manage services.", status=403)
        return handler(request, **kwargs)
    return wrapped


def _refreshing(request):
    # pages ask again every few seconds; opening them is what's in the audit log
    if request.GET.get("refresh") == "1":
        request.audit_skip = True


def _text(data, field):
    if not isinstance(data[field], str):
        raise APIError(f"{field} must be a string.")
    return data[field]


@_superuser
def services_list(request, machine_name):
    _refreshing(request)
    return respond({"services": _daemon(daemon_json, machine_name, "GET", "/list")})


def _save(machine_name, service_name, content, revision):
    return _daemon(
        daemon_json, machine_name, "POST", "/save", timeout=CHANGE_TIMEOUT,
        json={"name": service_name, "content": content, "revision": revision},
    )


@_superuser
def service_create(request, machine_name):
    data = body_fields(request.api_data, ("name", "content"), required=("name", "content"))
    name = _text(data, "name")
    audit.annotate(request, context={"service_name": name[:255]})
    return respond(_save(machine_name, name, _text(data, "content"), ""), status=201)


@_superuser
def service_get(request, machine_name, service_name):
    _refreshing(request)
    return respond(_daemon(daemon_json, machine_name, "GET", "/get", params={"name": service_name}))


@_superuser
def service_save(request, machine_name, service_name):
    data = body_fields(request.api_data, ("content", "revision"), required=("content", "revision"))
    return respond(_save(machine_name, service_name, _text(data, "content"), _text(data, "revision")))


@_superuser
def service_delete(request, machine_name, service_name):
    _daemon(daemon_call, machine_name, "POST", "/delete", json={"name": service_name}, timeout=CHANGE_TIMEOUT)
    return respond(status=204)


@_superuser
def service_act(request, machine_name, service_name):
    data = body_fields(request.api_data, ("action",), required=("action",))
    action = _text(data, "action")
    if action not in ACTIONS:
        raise APIError(f"action must be one of {', '.join(ACTIONS)}.")
    return respond(_daemon(
        daemon_json, machine_name, "POST", "/action", json={"name": service_name, "action": action},
        timeout=CHANGE_TIMEOUT,
    ))


@_superuser
def service_logs(request, machine_name, service_name):
    _refreshing(request)
    return respond(_daemon(
        daemon_json, machine_name, "GET", "/logs", timeout=(2, 20),
        params={"name": service_name, "lines": whole_number(request, "lines", 200)},
    ))


services_data = never_cache(ui_endpoint(GET=services_list, POST=service_create))
service_data = never_cache(ui_endpoint(GET=service_get, PUT=service_save, DELETE=service_delete))
service_action = ui_endpoint(POST=service_act)
service_logs_data = never_cache(ui_endpoint(GET=service_logs))


# --- pages -------------------------------------------------------------------------------

def _page(view):
    @wraps(view)
    @login_required
    @require_GET
    @ensure_csrf_cookie
    def wrapped(request, machine_name, **kwargs):
        if not request.user.is_superuser:
            return error_page(request, "Only superusers can manage services.", status=403)
        try:
            machine = get_machine(machine_name)
        except OperationError as error:
            return error_page(request, error.message, status=error.status)
        return view(request, machine, **kwargs)
    return wrapped


@_page
def services(request, machine):
    return render(request, "services.html", {"machine": machine})


@_page
def create_service(request, machine):
    return render(request, "service_editor.html", {"machine": machine})


@_page
def service_detail(request, machine, service_name):
    kwargs = {"machine_name": machine.name, "service_name": service_name}
    return render(request, "service_editor.html", {
        "machine": machine,
        "service_name": service_name,
        "data_url": reverse("service_data", kwargs=kwargs),
        "action_url": reverse("service_action", kwargs=kwargs),
        "logs_url": reverse("service_logs", kwargs=kwargs),
    })
