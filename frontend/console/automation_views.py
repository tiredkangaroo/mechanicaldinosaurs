import hmac
import json
import logging
import uuid
from os import environ

import requests
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import HttpResponse, redirect, render, reverse
from django.utils.safestring import mark_safe
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import audit
from .automation_actions import run_action
from .automation_schema import (
    ACTIONS,
    DEPLOYMENT_METRICS,
    DEPLOYMENT_STATUSES,
    MACHINE_METRICS,
    OPERATORS,
    TRIGGER_EVENTS,
    TRIGGERS,
    VM_STATUSES,
    _unix_seconds,
    clean_definition,
    describe,
    upgrade_v1,
)
from .automation_state import deployments_state
from .models import Automation, Deployment, Machine
from .ops import NotFound, OperationError

logger = logging.getLogger(__name__)

automation_engine_url = environ.get("AUTOMATION_ENGINE_URL")
automation_engine_secret = environ.get("AUTOMATION_ENGINE_SECRET")

MAX_WEBHOOK_BODY = 64 * 1024


# --- shared operations (used by the UI views below and the JSON API) -------
#
# Every state change goes through the automation engine, which writes the
# result to the database; reads come straight from the database.

def list_automations():
    return [automation.json_data for automation in Automation.objects.all()]


def get_automation(automation_id):
    try:
        return Automation.objects.get(automation_id=automation_id).json_data
    except Automation.DoesNotExist:
        raise NotFound(f"automation with id {automation_id} does not exist")


def automation_names():
    return {
        a.automation_id: (a.json_data or {}).get("name") or a.automation_id
        for a in Automation.objects.all()
    }


def _engine(method, path, action, *, json_body=None, ok_statuses=(200,)):
    if not automation_engine_url:
        raise OperationError("The automation engine is not configured (AUTOMATION_ENGINE_URL).", status=503)
    try:
        response = requests.request(
            method,
            f"{automation_engine_url}{path}",
            headers={"Authorization": f"Bearer {automation_engine_secret}"},
            json=json_body,
            timeout=(2, 120),
        )
    except Exception as e:
        raise OperationError(f"error {action} automation: {e}", status=503)
    if response.status_code not in ok_statuses:
        try:
            detail = response.json().get("error") or response.text
        except ValueError:
            detail = response.text
        raise OperationError(
            f"error {action} automation: {detail}",
            status=response.status_code if response.status_code >= 400 else 502,
        )
    try:
        return response.json()
    except ValueError:
        return {}


def definition_from_legacy(data):
    """Accept the version 1 API body ({trigger, condition, action}) too."""
    if "action" not in data or "actions" in data:
        return data
    trigger = dict(data.get("trigger") or {})
    if trigger.get("type") == "time":
        try:
            trigger["time"] = _unix_seconds(trigger.get("time"))
        except (TypeError, ValueError, OverflowError):
            raise OperationError("trigger.time must be Unix seconds or an ISO 8601 date and time")
    if trigger.get("type") not in ("time", "interval", "machines info refresh"):
        raise OperationError(f"trigger.type must be one of: {', '.join(TRIGGERS)}")
    upgraded = upgrade_v1({"id": "", "trigger": trigger, "condition": data.get("condition"), "action": data.get("action")})
    upgraded["name"] = data.get("name") or "Automation"
    return {k: upgraded[k] for k in ("name", "trigger", "conditions", "actions", "cooldown_seconds")}


def create_automation_record(definition, enabled=False):
    """Validate and create an automation; returns it as the engine stored it."""
    automation_id = str(uuid.uuid4())
    cleaned = clean_definition(
        definition_from_legacy(definition), automation_id=automation_id, known_ids=set(automation_names()),
    )
    created = _engine("POST", "/api/automations", "creating",
                      json_body={**cleaned, "enabled": bool(enabled), "runs": []}, ok_statuses=(201,))
    return {**cleaned, "enabled": bool(enabled), "runs": [], **(created or {}), "id": automation_id}


def update_automation_record(automation_id, definition):
    existing = get_automation(automation_id)
    cleaned = clean_definition(
        definition, automation_id=automation_id, existing=existing,
        known_ids=set(automation_names()) - {automation_id},
    )
    updated = _engine("PUT", f"/api/automations/{automation_id}", "updating", json_body=cleaned)
    return {**existing, **cleaned, **(updated or {})}


def set_automation_enabled(automation_id, enabled):
    verb = "enable" if enabled else "disable"
    _engine("POST", f"/api/automations/{automation_id}/{verb}", f"{verb[:-1]}ing")


def clear_automation_logs(automation_id):
    _engine("POST", f"/api/automations/{automation_id}/clear-logs", "clearing the history of")


def delete_automation_record(automation_id):
    _engine("DELETE", f"/api/automations/{automation_id}", "deleting")


def run_automation(automation_id, dry_run=False):
    """Run now (in the background) or dry-run (answers with the run)."""
    get_automation(automation_id)
    return _engine("POST", f"/api/automations/{automation_id}/run", "running",
                   json_body={"dry_run": bool(dry_run)}, ok_statuses=(200, 202))


def automations_for(*, namespace=None, deployment=None, machine=None):
    """Automations whose trigger or actions concern this deployment or machine,
    including triggers that watch every deployment or machine."""
    def concerns(item, prefix):
        if deployment is not None:
            return (
                item.get("deployment") == deployment and (item.get("namespace") or "default") == namespace
            ) or (prefix and not item.get("deployment") and item.get("namespace") in ("", None, namespace))
        return item.get("machine") == machine or (prefix and not item.get("machine"))

    kind = "deployment." if deployment is not None else "machine."
    records = [a.json_data or {} for a in Automation.objects.all()]
    names = {r.get("id"): r.get("name") for r in records}
    matches = []
    for record in records:
        if record.get("version") != 2:
            continue
        trigger = record.get("trigger") or {}
        watches = trigger.get("type", "").startswith(kind) or (kind == "machine." and trigger.get("type") == "vm.status")
        acts = any(
            a.get("type", "").startswith(kind.rstrip(".")) and concerns(a, False)
            or (kind == "machine." and a.get("type") == "vm.power" and a.get("machine") == machine)
            for a in record.get("actions") or []
        )
        if (watches and concerns(trigger, True)) or acts:
            matches.append(describe(record, names))
    return sorted(matches, key=lambda a: (not a.get("enabled"), (a.get("name") or "").lower()))


# --- UI views ---------------------------------------------------------------

def _error_response(request, error):
    audit.annotate(request, error=error.message)
    return HttpResponse(error.message, status=error.status)


def form_options():
    """Everything the automation builder offers in its menus."""
    def grouped(items):
        groups = {}
        for key, (group, label) in items.items():
            groups.setdefault(group, []).append({"value": key, "label": label})
        return [{"group": group, "options": options} for group, options in groups.items()]

    deployments = sorted(
        {(d.namespace, d.name) for d in Deployment.objects.all()}
    )
    return {
        "triggers": grouped(TRIGGERS),
        "actions": grouped(ACTIONS),
        "trigger_events": TRIGGER_EVENTS,
        "deployment_statuses": DEPLOYMENT_STATUSES,
        "vm_statuses": VM_STATUSES,
        "deployment_metrics": [{"value": k, "label": v} for k, v in DEPLOYMENT_METRICS.items()],
        "machine_metrics": [{"value": k, "label": v} for k, v in MACHINE_METRICS.items()],
        "operators": OPERATORS,
        "machines": [m.name for m in Machine.objects.order_by("name")],
        "deployments": [{"namespace": ns, "name": name} for ns, name in deployments],
        "automations": [{"id": k, "name": v} for k, v in sorted(automation_names().items(), key=lambda kv: kv[1].lower())],
    }


def _json_script(value):
    # safe inside <script type="application/json">
    return mark_safe(json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def _render_form(request, *, automation=None, definition=None, error=None, status=200):
    if definition is None:
        definition = automation or {
            "name": "", "description": "", "cooldown_seconds": 0,
            "trigger": {"type": "deployment.status", "to": ["Critical"]},
            "conditions": {"match": "all", "items": []},
            "actions": [{"type": "slack", "conversation_id": "", "message": "{{ event.namespace }}/{{ event.deployment }} is {{ event.to }}"}],
        }
        # "Create automation" on a deployment or machine page starts with it chosen
        target = request.GET.get("deployment", "")
        if not automation and "/" in target:
            namespace, name = target.split("/", 1)
            definition["trigger"].update({"namespace": namespace, "deployment": name})
        elif not automation and request.GET.get("machine"):
            definition["trigger"] = {"type": "machine.connectivity", "machine": request.GET["machine"], "event": "offline", "for_seconds": 120}
            definition["actions"] = [{"type": "slack", "conversation_id": "", "message": "{{ event.machine }} is offline"}]
    if error:
        audit.annotate(request, error=error)
    options = form_options()
    if automation:
        options["automations"] = [a for a in options["automations"] if a["id"] != automation["id"]]
    return render(request, "automation_form.html", {
        "automation": automation,
        "definition_json": _json_script(definition),
        "options_json": _json_script(options),
        "error": error,
    }, status=status)


def _posted_definition(request):
    try:
        definition = json.loads(request.POST.get("definition") or "")
    except ValueError:
        raise OperationError("The form did not send a valid automation; reload the page and try again.")
    if not isinstance(definition, dict):
        raise OperationError("The form did not send a valid automation.")
    definition.pop("enabled", None)
    return definition


@login_required
def create_automation(request):
    if request.method == "POST":
        definition = None
        try:
            definition = _posted_definition(request)
            automation_id = create_automation_record(definition, enabled=request.POST.get("enable") == "on")["id"]
        except OperationError as error:
            return _render_form(request, definition=definition, error=error.message, status=error.status)
        audit.annotate(request, context={"automation_id": automation_id, "name": definition.get("name", "")})
        return redirect(reverse("automation_detail", args=[automation_id]))
    return _render_form(request)


@login_required
def edit_automation(request, automation_id):
    try:
        automation = get_automation(automation_id)
    except OperationError as error:
        return _error_response(request, error)
    if request.method == "POST":
        definition = None
        try:
            definition = _posted_definition(request)
            update_automation_record(automation_id, definition)
        except OperationError as error:
            return _render_form(request, automation=automation, definition=definition, error=error.message, status=error.status)
        return redirect(reverse("automation_detail", args=[automation_id]))
    return _render_form(request, automation=automation)


@login_required
def automation_detail(request, automation_id):
    try:
        automation = get_automation(automation_id)
    except OperationError as error:
        return _error_response(request, error)
    names = automation_names()
    automation = describe(automation, names)
    webhook_url = None
    if automation.get("trigger", {}).get("type") == "webhook" and automation["trigger"].get("token"):
        webhook_url = request.build_absolute_uri(reverse("automation_webhook", args=[automation["trigger"]["token"]]))
    return render(request, "automation_detail.html", {
        "automation": automation,
        "runs": automation.get("runs") or [],
        "webhook_url": webhook_url,
        "notice": request.GET.get("notice", ""),
        "engine_configured": bool(automation_engine_url),
    })


def _state_view(operation, notice=None):
    @login_required
    @require_POST
    def view(request, automation_id):
        try:
            operation(automation_id)
        except OperationError as error:
            return _error_response(request, error)
        url = reverse("automation_detail", args=[automation_id])
        return redirect(f"{url}?notice={notice}" if notice else url)
    return view


enable_automation = _state_view(lambda automation_id: set_automation_enabled(automation_id, True))
disable_automation = _state_view(lambda automation_id: set_automation_enabled(automation_id, False))
clear_automation_error_logs = _state_view(clear_automation_logs)
run_automation_now = _state_view(lambda automation_id: run_automation(automation_id), notice="started")
dry_run_automation = _state_view(lambda automation_id: run_automation(automation_id, dry_run=True), notice="dry-run")


@login_required
@require_POST
def delete_automation(request, automation_id):
    try:
        delete_automation_record(automation_id)
    except OperationError as error:
        return _error_response(request, error)
    return redirect("index")


# --- webhook trigger --------------------------------------------------------

@csrf_exempt
@require_POST
def automation_webhook(request, token):
    """Public URL that fires an automation with a webhook trigger.

    The token in the URL is the secret; the request body (JSON or text, up to
    64 KB) is available to conditions and templates as event.payload.
    """
    match = None
    for automation in Automation.objects.all():
        trigger = (automation.json_data or {}).get("trigger") or {}
        if trigger.get("type") == "webhook" and hmac.compare_digest(str(trigger.get("token") or ""), token):
            match = automation
            break
    if match is None:
        audit.annotate(request, outcome="denied")
        return JsonResponse({"error": "Unknown webhook."}, status=404)
    audit.annotate(request, target_id=match.automation_id, context={"automation_id": match.automation_id})
    body = request.body[:MAX_WEBHOOK_BODY + 1]
    if len(body) > MAX_WEBHOOK_BODY:
        return JsonResponse({"error": "The request body is too large (64 KB at most)."}, status=413)
    try:
        payload = json.loads(body) if body else None
    except ValueError:
        payload = body.decode("utf-8", errors="replace")
    try:
        _engine("POST", f"/api/automations/{match.automation_id}/webhook", "triggering",
                json_body={"payload": payload}, ok_statuses=(202,))
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return JsonResponse({"error": error.message}, status=error.status)
    return JsonResponse({"status": "triggered"}, status=202)


# --- endpoints for the automation engine --------------------------------------

def _engine_only(view):
    """Only the automation engine (holding AUTOMATION_ENGINE_SECRET) may call these."""
    @csrf_exempt
    def wrapped(request):
        expected = f"Bearer {automation_engine_secret}"
        given = request.headers.get("Authorization", "")
        if not automation_engine_secret or not hmac.compare_digest(given.encode(), expected.encode()):
            audit.annotate(request, outcome="denied")
            return JsonResponse({"error": "unauthorized"}, status=401)
        # polled every few seconds and audited per action, so not as requests
        request.audit_skip = True
        try:
            return view(request)
        except OperationError as error:
            return JsonResponse({"error": error.message}, status=error.status)
    return wrapped


@_engine_only
@require_GET
def engine_state(request):
    try:
        return JsonResponse({"deployments": deployments_state()})
    except OperationError:
        raise
    except Exception as error:
        logger.warning("could not read deployments for the automation engine: %s", error)
        return JsonResponse({"error": f"could not read deployments: {error}"}, status=503)


def _refuse_engine_action(data):
    """Why the engine may not run this action now, or None.

    The engine checks too, but a run can be queued or in progress when the
    automation is disabled or deleted, so the console (which does the actual
    deployment and VM changes) checks the stored automation as well. Dry runs
    only describe actions and are always allowed; runs started by hand may act
    for a disabled automation, but never for a deleted one.
    """
    if data.get("dry_run"):
        return None
    automation_id = str(data.get("automation_id") or "")
    record = Automation.objects.filter(automation_id=automation_id).first() if automation_id else None
    if record is None:
        return "the automation was deleted"
    if not data.get("manual") and not (record.json_data or {}).get("enabled"):
        return "the automation is disabled"
    return None


@_engine_only
@require_POST
def engine_action(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "invalid JSON"}, status=400)
    refusal = _refuse_engine_action(data)
    if refusal:
        return JsonResponse({"error": refusal}, status=409)
    try:
        message = run_action(
            data.get("action"), data.get("event") or {},
            automation_id=str(data.get("automation_id") or ""),
            automation_name=str(data.get("automation_name") or "automation"),
            dry_run=bool(data.get("dry_run")),
        )
    except OperationError:
        raise
    except Exception as error:
        logger.exception("automation action failed")
        return JsonResponse({"error": str(error)}, status=500)
    return JsonResponse({"message": message})
