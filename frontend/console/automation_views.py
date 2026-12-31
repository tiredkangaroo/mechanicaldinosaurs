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
from .access import redirect_if_allowed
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
    is_v1,
    public_automation,
    split_webhook_token,
    stored_token_hash,
    upgrade_v1,
    webhook_token_hash,
)
from .automation_state import deployments_state, network_workloads
from .automation_variables import variable_schema
from .models import Automation, Deployment, Machine
from .ops import NotFound, OperationError
from .permissions import request_permissions
from .tunnels_views import tunnel_routes

logger = logging.getLogger(__name__)

automation_engine_url = environ.get("AUTOMATION_ENGINE_URL")
automation_engine_secret = environ.get("AUTOMATION_ENGINE_SECRET")

MAX_WEBHOOK_BODY = 64 * 1024


# --- shared operations (used by the UI views below and the JSON API) -------
#
# Every state change goes through the automation engine, which writes the
# result to the database; reads come straight from the database.

def list_automations():
    return [public_automation(automation.json_data) for automation in Automation.objects.all()]


def _stored_automation(automation_id):
    """The automation as stored, including its webhook token hash (never return it)."""
    try:
        return Automation.objects.get(automation_id=automation_id).json_data
    except Automation.DoesNotExist:
        raise NotFound(f"automation with id {automation_id} does not exist")


def get_automation(automation_id):
    return public_automation(_stored_automation(automation_id))


# --- permissions for actions ---------------------------------------------------
#
# The automation engine runs deployment and VM actions with its own secret, so whoever
# creates, changes, enables or runs an automation must themselves hold the permissions
# those actions need, whether they are signed in or use an API key.

def _action_requirement(action_type):
    """The permission that one type of action needs, or None."""
    kind = str(action_type or "")
    if kind.startswith("deployment."):
        return "deployments:update"
    if kind.startswith("vm."):
        return "vms:update"
    return None


def _automation_actions(record):
    record = record or {}
    if is_v1(record):
        record = upgrade_v1(record)
    return record.get("actions") or []


def missing_action_permissions(automation, permissions):
    """What someone with ``permissions`` lacks to run this automation's actions,
    including those of automations it enables, as readable strings."""
    held = set(permissions or ())
    missing = {}
    seen = set()

    def visit(record, via=None):
        for action in _automation_actions(record):
            if not isinstance(action, dict):
                continue
            needed = _action_requirement(action.get("type"))
            if needed and needed not in held:
                label = str(action.get("type"))
                if via:
                    label = f"{label} in automation {via}"
                missing.setdefault(needed, []).append(label)
            if action.get("type") == "automation.toggle" and action.get("operation") == "enable":
                other_id = str(action.get("automation_id") or "")
                if other_id and other_id not in seen:
                    seen.add(other_id)
                    other = Automation.objects.filter(automation_id=other_id).first()
                    if other is not None:
                        visit(other.json_data, via=other_id)

    seen.add(str((automation or {}).get("id") or ""))
    visit(automation)
    return [f"{needed} (for {', '.join(dict.fromkeys(labels))})" for needed, labels in sorted(missing.items())]


def require_action_permissions(automation, permissions):
    """Raise a 403 OperationError if the caller cannot run this automation's actions."""
    missing = missing_action_permissions(automation, permissions)
    if missing:
        raise OperationError(
            "You don't have the permissions that this automation's actions need: " + "; ".join(missing) + ".",
            status=403,
        )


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


def _with_new_token(automation, token):
    """The public automation, plus a newly made webhook token (shown only this once)."""
    automation = public_automation(automation)
    if token:
        automation = {**automation, "trigger": {**automation["trigger"], "token": token}}
    return automation


def create_automation_record(definition, permissions, enabled=False):
    """Validate and create an automation; returns it as the engine stored it.

    ``permissions`` are the caller's. A new webhook token is returned in
    trigger.token, once.
    """
    automation_id = str(uuid.uuid4())
    cleaned = clean_definition(
        definition_from_legacy(definition), automation_id=automation_id, known_ids=set(automation_names()),
    )
    token = split_webhook_token(cleaned)
    require_action_permissions(cleaned, permissions)
    created = _engine("POST", "/api/automations", "creating",
                      json_body={**cleaned, "enabled": bool(enabled), "runs": []}, ok_statuses=(201,))
    return _with_new_token(
        {**cleaned, "enabled": bool(enabled), "runs": [], **(created or {}), "id": automation_id}, token,
    )


def update_automation_record(automation_id, definition, permissions):
    """Validate and replace a definition. A new webhook token (the trigger became a
    webhook, or trigger.regenerate_token was set) is returned in trigger.token, once."""
    existing = _stored_automation(automation_id)
    cleaned = clean_definition(
        definition, automation_id=automation_id, existing=existing,
        known_ids=set(automation_names()) - {automation_id},
    )
    token = split_webhook_token(cleaned)
    require_action_permissions(cleaned, permissions)
    updated = _engine("PUT", f"/api/automations/{automation_id}", "updating", json_body=cleaned)
    return _with_new_token({**existing, **cleaned, **(updated or {})}, token)


def regenerate_webhook_token(automation_id, permissions):
    """Give a webhook automation a new URL token (the old URL stops working); returns it."""
    existing = _stored_automation(automation_id)
    if (existing.get("trigger") or {}).get("type") != "webhook":
        raise OperationError("only automations with a webhook trigger have a webhook URL")
    definition = {k: existing.get(k) for k in ("name", "description", "trigger", "conditions", "actions", "cooldown_seconds")}
    definition["trigger"] = {**existing["trigger"], "regenerate_token": True}
    return update_automation_record(automation_id, definition, permissions)["trigger"]["token"]


def set_automation_enabled(automation_id, enabled, permissions):
    if enabled:
        require_action_permissions(_stored_automation(automation_id), permissions)
    verb = "enable" if enabled else "disable"
    _engine("POST", f"/api/automations/{automation_id}/{verb}", f"{verb[:-1]}ing")


def clear_automation_logs(automation_id):
    _engine("POST", f"/api/automations/{automation_id}/clear-logs", "clearing the history of")


def delete_automation_record(automation_id):
    _engine("DELETE", f"/api/automations/{automation_id}", "deleting")


def run_automation(automation_id, permissions, dry_run=False):
    """Run now (in the background) or dry-run (answers with the run)."""
    automation = _stored_automation(automation_id)
    require_action_permissions(automation, permissions)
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
    records = [public_automation(a.json_data or {}) for a in Automation.objects.all()]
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


def form_options(permissions, in_use=()):
    """Everything the automation builder offers in its menus: only the actions that the
    person may use, and those that the automation already has."""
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
        "actions": grouped({
            kind: item for kind, item in ACTIONS.items()
            if _action_requirement(kind) in (None, *permissions) or kind in in_use
        }),
        "trigger_events": TRIGGER_EVENTS,
        "deployment_statuses": DEPLOYMENT_STATUSES,
        "vm_statuses": VM_STATUSES,
        "deployment_metrics": [{"value": k, "label": v} for k, v in DEPLOYMENT_METRICS.items()],
        "machine_metrics": [{"value": k, "label": v} for k, v in MACHINE_METRICS.items()],
        "operators": OPERATORS,
        "variables": variable_schema(),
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
    actions = definition.get("actions")
    in_use = {a.get("type") for a in actions if isinstance(a, dict)} if isinstance(actions, list) else ()
    options = form_options(request_permissions(request), in_use)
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


NEW_WEBHOOK_TOKEN_SESSION_KEY = "automation_webhook_token:{}"


def _remember_new_token(request, automation):
    """Keep a newly made webhook token for the next detail page, which shows it once."""
    token = (automation.get("trigger") or {}).get("token")
    if token:
        request.session[NEW_WEBHOOK_TOKEN_SESSION_KEY.format(automation["id"])] = token


@login_required
def create_automation(request):
    if request.method == "POST":
        definition = None
        try:
            definition = _posted_definition(request)
            automation = create_automation_record(
                definition, request_permissions(request), enabled=request.POST.get("enable") == "on",
            )
        except OperationError as error:
            return _render_form(request, definition=definition, error=error.message, status=error.status)
        automation_id = automation["id"]
        _remember_new_token(request, automation)
        audit.annotate(request, context={"automation_id": automation_id, "name": definition.get("name", "")})
        return redirect_if_allowed(request, "automation_detail", automation_id=automation_id)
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
            _remember_new_token(request, update_automation_record(
                automation_id, definition, request_permissions(request),
            ))
        except OperationError as error:
            return _render_form(request, automation=automation, definition=definition, error=error.message, status=error.status)
        return redirect_if_allowed(request, "automation_detail", automation_id=automation_id)
    return _render_form(request, automation=automation)


@login_required
def automation_detail(request, automation_id):
    try:
        automation = get_automation(automation_id)
    except OperationError as error:
        return _error_response(request, error)
    names = automation_names()
    automation = describe(automation, names)
    # Only a token hash is stored, so the URL can be shown just once: right after
    # the token is made (on creation, or when it is regenerated).
    is_webhook = automation.get("trigger", {}).get("type") == "webhook"
    token = request.session.pop(NEW_WEBHOOK_TOKEN_SESSION_KEY.format(automation_id), None) if is_webhook else None
    webhook_url = request.build_absolute_uri(reverse("automation_webhook", args=[token])) if token else None
    return render(request, "automation_detail.html", {
        "automation": automation,
        "runs": automation.get("runs") or [],
        "is_webhook": is_webhook,
        "webhook_url": webhook_url,
        "notice": request.GET.get("notice", ""),
        "engine_configured": bool(automation_engine_url),
    })


def _state_view(operation, notice=None):
    @login_required
    @require_POST
    def view(request, automation_id):
        try:
            operation(automation_id, request_permissions(request))
        except OperationError as error:
            return _error_response(request, error)
        response = redirect_if_allowed(request, "automation_detail", automation_id=automation_id)
        if notice:
            response["Location"] += f"?notice={notice}"
        return response
    return view


enable_automation = _state_view(lambda automation_id, held: set_automation_enabled(automation_id, True, held))
disable_automation = _state_view(lambda automation_id, held: set_automation_enabled(automation_id, False, held))
clear_automation_error_logs = _state_view(lambda automation_id, held: clear_automation_logs(automation_id))
run_automation_now = _state_view(run_automation, notice="started")
dry_run_automation = _state_view(
    lambda automation_id, held: run_automation(automation_id, held, dry_run=True), notice="dry-run",
)


@login_required
@require_POST
def regenerate_automation_webhook(request, automation_id):
    try:
        token = regenerate_webhook_token(automation_id, request_permissions(request))
    except OperationError as error:
        return _error_response(request, error)
    request.session[NEW_WEBHOOK_TOKEN_SESSION_KEY.format(automation_id)] = token
    return redirect_if_allowed(request, "automation_detail", automation_id=automation_id)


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

    The token in the URL is the secret (only its SHA-256 hash is stored); the
    request body (JSON or text, up to 64 KB) is available to conditions and
    templates as event.payload.
    """
    presented = webhook_token_hash(token)
    match = None
    for automation in Automation.objects.all():
        trigger = (automation.json_data or {}).get("trigger") or {}
        stored = stored_token_hash(trigger) if trigger.get("type") == "webhook" else ""
        if stored and hmac.compare_digest(stored.encode(), presented.encode()):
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


@_engine_only
@require_GET
def engine_network_workloads(request):
    try:
        return JsonResponse(network_workloads())
    except OperationError:
        raise
    except Exception as error:
        logger.warning("could not read pods for the network log: %s", error)
        return JsonResponse({"error": f"could not read pods: {error}"}, status=503)


@_engine_only
@require_GET
def engine_network_routes(request):
    try:
        return JsonResponse({"routes": tunnel_routes()})
    except OperationError:
        raise
    except Exception as error:
        logger.warning("could not read tunnel routes for the network log: %s", error)
        return JsonResponse({"error": f"could not read tunnel routes: {error}"}, status=503)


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
