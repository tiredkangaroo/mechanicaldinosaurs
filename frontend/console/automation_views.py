import json
import uuid
from os import environ

import requests
from dateutil import parser
from django.contrib.auth.decorators import login_required
from django.shortcuts import HttpResponse, redirect, render, reverse
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_POST

from . import audit
from .models import Automation, Machine
from .ops import NotFound, OperationError

automation_engine_url = environ.get("AUTOMATION_ENGINE_URL")
automation_engine_secret = environ.get("AUTOMATION_ENGINE_SECRET")

TRIGGER_TYPES = {"time", "interval", "machines info refresh"}
CONDITION_OPERATORS = {
    "equals", "greater than", "less than", "greater than or equal", "less than or equal",
    "contains", "starts with", "ends with", "regex match",
}


def _unix_seconds(value):
    """The engine wants Unix seconds; accept those (number or string) or ISO 8601."""
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, (int, float)):
        return int(value)
    value = str(value).strip()
    try:
        return int(float(value))
    except ValueError:
        return int(parser.isoparse(value).timestamp())
ACTION_TYPES = {"email", "slack"}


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


def _engine_post(path, action, *, json_body=None, ok_statuses=(200,)):
    try:
        response = requests.post(
            f"{automation_engine_url}{path}",
            headers={"Authorization": f"Bearer {automation_engine_secret}"},
            json=json_body,
            timeout=(2, 30),
        )
    except Exception as e:
        raise OperationError(f"error {action} automation: {e}", status=503)
    if response.status_code not in ok_statuses:
        raise OperationError(
            f"error {action} automation: {response.status_code} - {response.text}",
            status=response.status_code if response.status_code >= 400 else 502,
        )
    return response


def validate_automation(trigger, condition, action):
    """Check the shape the automation engine expects; returns the cleaned parts."""
    if not isinstance(trigger, dict) or trigger.get("type") not in TRIGGER_TYPES:
        raise OperationError(f"trigger.type must be one of: {', '.join(sorted(TRIGGER_TYPES))}")
    trigger = {"type": trigger["type"], **{k: v for k, v in trigger.items() if k in {"time", "every"}}}
    if trigger["type"] == "time":
        try:
            trigger["time"] = _unix_seconds(trigger.get("time"))
        except (TypeError, ValueError, OverflowError):
            raise OperationError("trigger.time must be Unix seconds or an ISO 8601 date and time")
    elif trigger["type"] == "interval":
        try:
            trigger["every"] = float(trigger.get("every"))
        except (TypeError, ValueError):
            raise OperationError("trigger.every must be a number of seconds")
        if trigger["every"] <= 0:
            raise OperationError("trigger.every must be positive")

    if condition is not None:
        if not isinstance(condition, dict):
            raise OperationError("condition must be an object or null")
        if not condition.get("variable") or condition.get("op") not in CONDITION_OPERATORS:
            raise OperationError(
                "condition needs a variable and an op: " + ", ".join(sorted(CONDITION_OPERATORS))
            )
        if not isinstance(condition.get("value"), (str, int, float, bool)):
            raise OperationError("condition.value must be a string, number or boolean")
        condition = {
            "variable": condition["variable"],
            "op": condition["op"],
            "not": bool(condition.get("not")),
            "value": condition["value"],
        }

    if not isinstance(action, dict) or action.get("type") not in ACTION_TYPES:
        raise OperationError("action.type must be email or slack")
    if action["type"] == "email":
        email = action.get("email") or {}
        if not email.get("to"):
            raise OperationError("action.email.to is required")
        action = {"type": "email", "email": {
            "to": email.get("to"), "subject": email.get("subject"), "body": email.get("body"),
        }}
    else:
        slack = action.get("slack") or {}
        if not slack.get("conversation_id"):
            raise OperationError("action.slack.conversation_id is required")
        action = {"type": "slack", "slack": {
            "conversation_id": slack.get("conversation_id"), "message": slack.get("message"),
        }}
    return trigger, condition, action


def create_automation_record(trigger, condition, action):
    """Create a (disabled) automation via the engine; returns its ID."""
    trigger, condition, action = validate_automation(trigger, condition, action)
    automation_data = {
        "id": str(uuid.uuid4()),
        "enabled": False,
        "trigger": trigger,
        "condition": condition,
        "action": action,
    }
    _engine_post("/api/automations", "creating", json_body=automation_data, ok_statuses=(201,))
    return automation_data["id"]


def set_automation_enabled(automation_id, enabled):
    verb = "enable" if enabled else "disable"
    _engine_post(f"/api/automations/{automation_id}/{verb}", f"{verb[:-1]}ing")


def clear_automation_logs(automation_id):
    _engine_post(f"/api/automations/{automation_id}/clear-logs", "clearing logs for")


def delete_automation_record(automation_id):
    _engine_post("/api/automations/delete", "deleting", json_body={"id": automation_id})


def _automation_from_form(post):
    trigger = {"type": post.get("trigger_type")}
    if trigger["type"] == "time":
        trigger["time"] = post.get("trigger_time")
    elif trigger["type"] == "interval":
        trigger["every"] = post.get("trigger_interval")

    condition = None
    if post.get("enable_condition") == "on":
        condition = {
            "variable": post.get("condition_variable_name"),
            "op": post.get("condition_operator"),
            "not": post.get("condition_negate") == "on",
        }
        value_type = post.get("condition_value_type")
        raw_value = post.get("condition_value") or ""
        if value_type == "number":
            try:
                condition["value"] = float(raw_value)
            except ValueError:
                raise OperationError("condition value must be a number")
        elif value_type == "boolean":
            condition["value"] = raw_value.lower() == "true"
        else:
            condition["value"] = raw_value

    action = {"type": post.get("action_type")}
    if action["type"] == "email":
        action["email"] = {
            "to": post.get("action_email_to"),
            "subject": post.get("action_email_subject"),
            "body": post.get("action_email_body"),
        }
    if action["type"] == "slack":
        action["slack"] = {
            "conversation_id": post.get("action_slack_conversation_id"),
            "message": post.get("action_slack_message"),
        }
    return trigger, condition, action


# --- UI views ---------------------------------------------------------------

def _error_response(request, error):
    audit.annotate(request, error=error.message)
    return HttpResponse(error.message, status=error.status)


@login_required
def automation_detail(request, automation_id):
    try:
        automation = get_automation(automation_id)
    except OperationError as error:
        return _error_response(request, error)

    trigger = automation.get("trigger", {})
    if trigger.get("type") == "time":
        try:
            human_readable_time = parser.parse(trigger["time"]).strftime("%Y-%m-%d %H:%M:%S")
            trigger["name"] = mark_safe(f"at {human_readable_time}")
        except Exception:
            trigger["name"] = mark_safe(f"at {trigger.get('time')}")
    elif trigger.get("type") == "interval":
        trigger["name"] = mark_safe(f"every {trigger.get('every')} seconds")
    elif trigger.get("type") == "machines info refresh":
        trigger["name"] = mark_safe("on machine info refresh")

    operation_to_symbol = {
        "greater than": ">",
        "less than": "<",
        "equals": "==",
        "greater than or equal": ">=",
        "less than or equal": "<=",
    }
    condition = automation.get("condition", {})
    if condition:
        not_prefix = "NOT " if condition.get("not") else ""
        op_symbol = operation_to_symbol.get(condition.get("op"), condition.get("op", ""))
        condition["name"] = mark_safe(
            f"{not_prefix}<pre style='margin:0; padding:2px 6px;'>{condition.get('variable')} "
            f"{op_symbol} {condition.get('value')}</pre></div>"
        )

    action = automation.get("action", {})
    if action.get("type") == "email":
        action["name"] = mark_safe(f"send email to {action.get('email', {}).get('to')}")
    if action.get("type") == "slack":
        action["name"] = mark_safe(f"send slack message to {action.get('slack', {}).get('conversation_id')}")

    if automation.get("error_logs"):
        automation["error_logs"] = list(reversed(automation["error_logs"]))  # most recent first

    return render(request, "automation_detail.html", {"automation": automation})


def _state_view(operation):
    @login_required
    @require_POST
    def view(request, automation_id):
        try:
            operation(automation_id)
        except OperationError as error:
            return _error_response(request, error)
        return redirect(reverse("automation_detail", args=[automation_id]))
    return view


enable_automation = _state_view(lambda automation_id: set_automation_enabled(automation_id, True))
disable_automation = _state_view(lambda automation_id: set_automation_enabled(automation_id, False))
clear_automation_error_logs = _state_view(clear_automation_logs)


@login_required
@require_POST
def delete_automation(request, automation_id):
    try:
        delete_automation_record(automation_id)
    except OperationError as error:
        return _error_response(request, error)
    return redirect("index")


@login_required
def create_automation(request):
    if request.method == "POST":
        try:
            automation_id = create_automation_record(*_automation_from_form(request.POST))
        except OperationError as error:
            return _error_response(request, error)
        audit.annotate(request, context={"automation_id": automation_id})
        return redirect(reverse("automation_detail", args=[automation_id]))

    machine_names = [machine.name for machine in Machine.objects.all()]
    return render(request, "create_automation.html", {"machine_names": mark_safe(json.dumps(machine_names))})
