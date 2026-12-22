"""Launching VMs whose system is already set up, with files downloaded into them.

The machine's daemon does the work (daemon/launch); the console picks the machine and
shows how it is going. The same handlers serve the launch page and the v1 API.
"""

from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from . import audit
from .api.base import APIError, body_fields, respond, ui_endpoint
from .machine_views import get_machine
from .models import Machine
from .ops import OperationError
from .shared_folder_views import daemon_json, daemon_call

FEATURE = "launching VMs"
LAUNCH_PATH = "/api/vms/launch"
LAUNCH_TIMEOUT = (2, 60)  # another VM may be being created on the machine

TEXT_FIELDS = ("os", "arch", "machine", "name")
NUMBER_FIELDS = ("vcpus", "memory_mib", "disk_gib")
FLAG_FIELDS = ("desktop", "accept_windows_license")


# --- shared operations --------------------------------------------------------------

def machine_launch_options(machine):
    """What one machine can launch, or why it can't."""
    try:
        options = daemon_json(machine, "GET", LAUNCH_PATH + "-options", feature=FEATURE)
        launches = daemon_json(machine, "GET", LAUNCH_PATH + "es", feature=FEATURE)
    except OperationError as error:
        return {"machine": machine.name, "error": error.message}
    return {
        "machine": machine.name, **options,
        # those that have no VM (yet); the others are in the list of VMs
        "launches": [launch for launch in launches or [] if not launch["has_vm"]],
    }


def launch_options():
    machines = list(Machine.objects.order_by("name"))
    if not machines:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(machines))) as executor:
        return list(executor.map(machine_launch_options, machines))


def choose_machine(options, system, arch, desktop):
    """The machine to use when none was asked for: preferably one that has the system ready."""
    candidates = []
    for machine in options:
        if arch and machine.get("arch") != arch:
            continue
        for candidate in machine.get("systems", ()):
            if candidate["id"] == system:
                ready = any(v["ready"] for v in candidate["variants"] if v["desktop"] == desktop or candidate["family"] == "windows")
                candidates.append((not ready, len(candidates), machine["machine"]))
    if not candidates:
        problems = "; ".join(f"{m['machine']}: {m['error']}" for m in options if m.get("error"))
        raise OperationError(
            f"No machine can launch {system}{f' on {arch}' if arch else ''}.{f' ({problems})' if problems else ''}",
            status=409,
        )
    return min(candidates)[2]


# --- handlers (request.api_data holds the JSON body) -----------------------------------

def _for_caller(request, launch):
    api_key = getattr(request, "api_key", None)
    if api_key is not None and "vms:write" not in api_key.permissions:
        # The part after the ? is often what gives access to a file.
        launch = {**launch, "files": [{**f, "url": f["url"].partition("?")[0]} for f in launch.get("files") or []]}
    return launch


def options_get(request):
    options = launch_options()
    for machine in options:
        if "launches" in machine:
            machine["launches"] = [_for_caller(request, launch) for launch in machine["launches"]]
    return respond({"machines": options, "browser_display": bool(settings.PROXY_HOSTPORT)})


def launch_create(request):
    data = body_fields(request.api_data, (*TEXT_FIELDS, *NUMBER_FIELDS, *FLAG_FIELDS, "urls"), required=("os",))
    for field in TEXT_FIELDS:
        if not isinstance(data.get(field, ""), str):
            raise APIError(f"{field} must be a string.")
    for field in NUMBER_FIELDS:
        value = data.get(field, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise APIError(f"{field} must be a whole number.")
    for field in FLAG_FIELDS:
        if not isinstance(data.get(field, False), bool):
            raise APIError(f"{field} must be true or false.")
    urls = data.get("urls", [])
    if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
        raise APIError("urls must be a list of strings.")
    arch = data.get("arch", "")
    if arch not in ("", "amd64", "arm64"):
        raise APIError('arch must be "amd64" or "arm64".')

    desktop = data.get("desktop", False)
    machine_name = data.get("machine", "")
    if machine_name:
        machine = get_machine(machine_name)
        if arch:
            actual = daemon_json(machine, "GET", LAUNCH_PATH + "-options", feature=FEATURE)["arch"]
            if actual != arch:
                raise OperationError(f"{machine_name} is {actual}, not {arch}.", status=409)
    else:
        machine = get_machine(choose_machine(launch_options(), data["os"], arch, desktop))
    # The URLs themselves aren't recorded: they can hold secrets.
    audit.annotate(request, metadata={"os": data["os"], "desktop": desktop, "url_count": len(urls), "machine": machine.name})
    launch = daemon_json(machine, "POST", LAUNCH_PATH, feature=FEATURE, timeout=LAUNCH_TIMEOUT, json={
        "system": data["os"], "urls": urls, "name": data.get("name", "").strip(),
        **{field: data.get(field, 0) for field in NUMBER_FIELDS},
        **{field: data.get(field, False) for field in FLAG_FIELDS},
    })
    audit.annotate(request, context={"vm_name": launch["name"], "machine_name": machine.name})
    return respond({"machine": machine.name, **launch}, status=202)


def launch_get(request, machine_name, vm_name):
    launch = daemon_json(get_machine(machine_name), "GET", LAUNCH_PATH, feature=FEATURE, params={"name": vm_name}, timeout=LAUNCH_TIMEOUT)
    return respond({"machine": machine_name, **_for_caller(request, launch)})


def launch_cancel(request, machine_name, vm_name):
    daemon_call(get_machine(machine_name), "POST", LAUNCH_PATH + "/cancel", feature=FEATURE, json={"name": vm_name}, timeout=LAUNCH_TIMEOUT)
    return respond(status=204)


@login_required
def launch_page(request):
    return render(request, "launch.html")


launch_options_data = ui_endpoint(GET=options_get)
launch_vms = ui_endpoint(POST=launch_create)
vm_launch = ui_endpoint(GET=launch_get, DELETE=launch_cancel)
