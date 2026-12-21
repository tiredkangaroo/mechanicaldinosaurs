"""The automation format (version 2): validation, plain-English summaries and the
conversion from version 1.

An automation reads: when <trigger> happens, if <conditions> hold, do <actions> in
order. The automation engine (automation-engine/model.go) runs this same format; keep
the two in step.
"""

import hashlib
import re
import secrets
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse
from zoneinfo import available_timezones

from dateutil import parser as date_parser
from kubernetes.utils.quantity import parse_quantity

from .ops import OperationError

SCHEMA_VERSION = 2

DEPLOYMENT_STATUSES = ["Healthy", "Scaling Up", "Scaling Down", "Critical", "Stopping", "Stopped"]
VM_STATUSES = ["running", "paused", "stopped", "unknown"]

DEPLOYMENT_METRICS = {
    "cpu_percent_of_limit": "CPU use, % of limit",
    "cpu_percent_of_request": "CPU use, % of request",
    "cpu_millicores": "CPU use (millicores)",
    "memory_percent_of_limit": "Memory use, % of limit",
    "memory_percent_of_request": "Memory use, % of request",
    "memory_mib": "Memory use (MiB)",
    "ready_replicas": "Ready replicas",
    "unavailable_replicas": "Unavailable replicas",
}
MACHINE_METRICS = {
    "cpu_usage": "CPU use (%)",
    "cpu_temp": "CPU temperature (°C)",
    "memory_percent": "Memory use (%)",
    "storage_percent": "Disk use (%)",
}

# type -> (group, label)
TRIGGERS = {
    "schedule.once": ("Schedule", "Once, at a date and time"),
    "schedule.interval": ("Schedule", "Every so often"),
    "schedule.cron": ("Schedule", "On a cron schedule"),
    "deployment.status": ("Deployments", "Status changes"),
    "deployment.metric": ("Deployments", "Resource use crosses a threshold"),
    "deployment.health": ("Deployments", "Health check fails or recovers"),
    "deployment.pods": ("Deployments", "A pod restarts, is OOM-killed or crash-loops"),
    "deployment.rollout": ("Deployments", "A rollout starts, completes or fails"),
    "deployment.lifecycle": ("Deployments", "A deployment is created or deleted"),
    "machine.connectivity": ("Machines", "Goes offline or comes back online"),
    "machine.metric": ("Machines", "A metric crosses a threshold"),
    "machine.rebooted": ("Machines", "Reboots"),
    "vm.status": ("VMs", "Status changes"),
    "webhook": ("Other", "A webhook URL is called"),
    "manual": ("Other", "Only when run by hand"),
    "automation.finished": ("Other", "Another automation finishes"),
}

ACTIONS = {
    "email": ("Notify", "Send an email"),
    "slack": ("Notify", "Post a Slack message"),
    "webhook": ("Notify", "Call a webhook"),
    "deployment.scale": ("Deployments", "Scale replicas"),
    "deployment.resources": ("Deployments", "Change CPU/memory requests and limits"),
    "deployment.restart": ("Deployments", "Restart"),
    "deployment.stop": ("Deployments", "Stop (scale to zero)"),
    "deployment.start": ("Deployments", "Start"),
    "deployment.rollback": ("Deployments", "Roll back to the previous image"),
    "deployment.set_env": ("Deployments", "Set an environment variable"),
    "vm.power": ("VMs", "Start, stop or restart a VM"),
    "wait": ("Flow", "Wait"),
    "automation.toggle": ("Flow", "Enable or disable another automation"),
}

OPERATORS = [
    "equals", "greater than", "less than", "greater than or equal", "less than or equal",
    "contains", "starts with", "ends with", "regex match",
]
OPERATOR_SYMBOLS = {
    "equals": "=", "greater than": ">", "less than": "<",
    "greater than or equal": "≥", "less than or equal": "≤",
}

TRIGGER_EVENTS = {
    "deployment.health": ["failing", "healthy"],
    "deployment.pods": ["", "restarted", "oom_killed", "crash_loop"],
    "deployment.rollout": ["", "started", "completed", "failed"],
    "deployment.lifecycle": ["", "created", "deleted"],
    "machine.connectivity": ["offline", "online"],
}
EVENT_LABELS = {
    "restarted": "a pod restarts", "oom_killed": "a pod is OOM-killed", "crash_loop": "a pod starts crash-looping",
    "started": "a rollout starts", "completed": "a rollout completes", "failed": "a rollout fails",
    "created": "is created", "deleted": "is deleted",
}

MAX_ACTIONS = 20
MAX_CONDITIONS = 20
MAX_COOLDOWN = 7 * 24 * 3600
MAX_WAIT = 3600
MAX_REPLICAS = 100
VARIABLE = re.compile(r"^[A-Za-z0-9_./-]{1,200}$")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CRON_FIELD = re.compile(r"^(\*|\d+(-\d+)?)(/\d+)?(,(\*|\d+(-\d+)?)(/\d+)?)*$")
CRON_ALIASES = {"@hourly", "@daily", "@midnight", "@weekly", "@monthly", "@yearly", "@annually"}
_TIMEZONES = None


def _fail(message):
    raise OperationError(message)


def _text(data, key, *, required=False, max_length=200, label=None):
    value = data.get(key)
    if value is None:
        value = ""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        _fail(f"{label or key} must be text")
    value = str(value).strip()
    if required and not value:
        _fail(f"{label or key} is required")
    if len(value) > max_length:
        _fail(f"{label or key} must be at most {max_length} characters")
    return value


def _number(data, key, *, default=None, minimum=None, maximum=None, integer=False, label=None):
    value = data.get(key, default)
    if value in (None, ""):
        value = default
    if value is None:
        _fail(f"{label or key} is required")
    if isinstance(value, bool):
        _fail(f"{label or key} must be a number")
    try:
        value = int(value) if integer and float(value) == int(float(value)) else float(value)
    except (TypeError, ValueError, OverflowError):
        _fail(f"{label or key} must be a number")
    if integer and not isinstance(value, int):
        _fail(f"{label or key} must be a whole number")
    if value != value or value in (float("inf"), float("-inf")):
        _fail(f"{label or key} must be a number")
    if minimum is not None and value < minimum:
        _fail(f"{label or key} must be at least {minimum}")
    if maximum is not None and value > maximum:
        _fail(f"{label or key} must be at most {maximum}")
    return value


def _choice(data, key, choices, *, default=None, label=None):
    value = data.get(key, default)
    if value is None:
        value = default
    if value not in choices:
        shown = ", ".join(repr(c) if c else "any" for c in choices)
        _fail(f"{label or key} must be one of: {shown}")
    return value


def _list_of(data, key, choices, label=None):
    value = data.get(key) or []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or any(item not in choices for item in value):
        _fail(f"{label or key} must be a list of: {', '.join(choices)}")
    return list(dict.fromkeys(value))


def _timezone(data, key="timezone"):
    global _TIMEZONES
    value = _text(data, key, max_length=64) or "UTC"
    if _TIMEZONES is None:
        _TIMEZONES = available_timezones() | {"UTC"}
    if value not in _TIMEZONES:
        _fail(f"unknown time zone {value!r}")
    return value


def _unix_seconds(value):
    """Unix seconds (number or string) or an ISO 8601 date and time."""
    if isinstance(value, bool) or value in (None, ""):
        raise ValueError
    if isinstance(value, (int, float)):
        return int(value)
    value = str(value).strip()
    try:
        return int(float(value))
    except ValueError:
        parsed = date_parser.isoparse(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt_timezone.utc)
        return int(parsed.timestamp())


def validate_cron(expression):
    expression = (expression or "").strip()
    if expression.lower() in CRON_ALIASES:
        return expression.lower()
    fields = expression.split()
    limits = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    names = ["minute", "hour", "day of month", "month", "day of week"]
    if len(fields) != 5:
        _fail("cron needs 5 fields: minute hour day-of-month month day-of-week")
    for field, (low, high), name in zip(fields, limits, names):
        if not CRON_FIELD.match(field):
            _fail(f"cron {name} {field!r} is not valid")
        for number in re.findall(r"(?<![/\d])\d+", field):
            if not low <= int(number) <= high:
                _fail(f"cron {name} {number} is outside {low}-{high}")
        if re.search(r"/0+(?!\d)", field):
            _fail(f"cron {name} step must be at least 1")
    return " ".join(fields)


def _quantity(value, label):
    try:
        quantity = parse_quantity(str(value).strip())
    except (ValueError, TypeError, InvalidOperation):
        _fail(f"{label} {value!r} is not a valid quantity (e.g. 500m, 1, 256Mi, 2Gi)")
    if quantity <= 0:
        _fail(f"{label} must be more than zero")
    return str(value).strip()


# --- webhook tokens -------------------------------------------------------------
#
# A webhook trigger's token is the secret part of its public URL. Only its SHA-256
# hash is stored ("token_hash"); the token itself is shown once, when it is made.

def webhook_token_hash(token):
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def stored_token_hash(trigger):
    """The token hash of a stored webhook trigger (hashing a legacy plaintext token)."""
    trigger = trigger or {}
    if trigger.get("token_hash"):
        return str(trigger["token_hash"])
    if trigger.get("token"):
        return webhook_token_hash(trigger["token"])
    return ""


def split_webhook_token(cleaned):
    """Remove a newly made plaintext token from a cleaned definition; returns it (or None)."""
    trigger = cleaned.get("trigger") or {}
    return trigger.pop("token", None)


def public_automation(automation):
    """An automation without its webhook token or token hash (for every read)."""
    if not isinstance(automation, dict):
        return automation
    trigger = automation.get("trigger")
    if not isinstance(trigger, dict) or not ({"token", "token_hash"} & set(trigger)):
        return automation
    trigger = {k: v for k, v in trigger.items() if k not in ("token", "token_hash")}
    return {**automation, "trigger": trigger}


# --- triggers -----------------------------------------------------------------

def _clean_trigger(trigger, existing=None):
    if not isinstance(trigger, dict):
        _fail("trigger must be an object")
    kind = trigger.get("type")
    if kind not in TRIGGERS:
        _fail(f"trigger.type must be one of: {', '.join(TRIGGERS)}")
    out = {"type": kind}
    if kind == "schedule.once":
        try:
            out["at"] = _unix_seconds(trigger.get("at"))
        except (TypeError, ValueError, OverflowError):
            _fail("trigger.at must be Unix seconds or an ISO 8601 date and time")
    elif kind == "schedule.interval":
        out["every"] = _number(trigger, "every", minimum=10, maximum=30 * 24 * 3600, label="trigger.every (seconds)")
    elif kind == "schedule.cron":
        out["cron"] = validate_cron(trigger.get("cron"))
        out["timezone"] = _timezone(trigger)
    elif kind.startswith("deployment."):
        out["namespace"] = _text(trigger, "namespace", max_length=63)
        out["deployment"] = _text(trigger, "deployment", max_length=253)
        if out["deployment"] and not out["namespace"]:
            out["namespace"] = "default"
    elif kind.startswith("machine.") or kind == "vm.status":
        out["machine"] = _text(trigger, "machine", max_length=255)
        if kind == "vm.status":
            out["vm"] = _text(trigger, "vm", max_length=255)

    if kind == "deployment.status":
        out["from"] = _list_of(trigger, "from", DEPLOYMENT_STATUSES, "trigger.from")
        out["to"] = _list_of(trigger, "to", DEPLOYMENT_STATUSES, "trigger.to")
    if kind == "vm.status":
        out["from"] = _list_of(trigger, "from", VM_STATUSES, "trigger.from")
        out["to"] = _list_of(trigger, "to", VM_STATUSES, "trigger.to")
    if kind in TRIGGER_EVENTS:
        choices = TRIGGER_EVENTS[kind]
        out["event"] = _choice(trigger, "event", choices, default=choices[0], label="trigger.event")
    if kind in ("deployment.metric", "machine.metric"):
        metrics = DEPLOYMENT_METRICS if kind == "deployment.metric" else MACHINE_METRICS
        out["metric"] = _choice(trigger, "metric", list(metrics), label="trigger.metric")
        out["op"] = _choice(trigger, "op", ["above", "below"], default="above", label="trigger.op")
        out["threshold"] = _number(trigger, "threshold", label="trigger.threshold")
        out["repeat"] = bool(trigger.get("repeat"))
    if kind in ("deployment.metric", "machine.metric", "deployment.health", "machine.connectivity"):
        out["for_seconds"] = _number(trigger, "for_seconds", default=0, minimum=0, maximum=24 * 3600, label="trigger.for_seconds")
    if kind == "webhook":
        previous = existing if (existing or {}).get("type") == "webhook" else {}
        token_hash = stored_token_hash(previous)
        if trigger.get("regenerate_token") or not token_hash:
            # The plaintext token is returned to the caller once (under "token") and
            # must be removed before the automation is stored; see split_webhook_token.
            out["token"] = secrets.token_urlsafe(24)
            token_hash = webhook_token_hash(out["token"])
        out["token_hash"] = token_hash
    if kind == "automation.finished":
        out["automation_id"] = _text(trigger, "automation_id", required=True, max_length=36, label="trigger.automation_id")
        out["outcome"] = _choice(trigger, "outcome", ["", "succeeded", "failed"], default="", label="trigger.outcome")
    return out


# --- conditions ---------------------------------------------------------------

def _clean_conditions(conditions):
    if conditions is None:
        return {"match": "all", "items": []}
    if isinstance(conditions, list):
        conditions = {"match": "all", "items": conditions}
    if not isinstance(conditions, dict):
        _fail("conditions must be an object with match and items")
    items = conditions.get("items") or []
    if not isinstance(items, list) or len(items) > MAX_CONDITIONS:
        _fail(f"conditions.items must be a list of at most {MAX_CONDITIONS} conditions")
    cleaned = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            _fail(f"condition {i} must be an object")
        kind = item.get("type") or "compare"
        if kind == "time_window":
            start, end = _text(item, "from", max_length=5), _text(item, "to", max_length=5)
            if (start or end) and not (CLOCK.match(start) and CLOCK.match(end)):
                _fail(f"condition {i}: from and to must both look like 09:30")
            weekdays = item.get("weekdays") or []
            if not isinstance(weekdays, list) or any(isinstance(d, bool) or d not in range(1, 8) for d in weekdays):
                _fail(f"condition {i}: weekdays must be numbers from 1 (Monday) to 7 (Sunday)")
            if not (start or weekdays):
                _fail(f"condition {i}: choose times, weekdays or both")
            cleaned.append({
                "type": "time_window", "from": start, "to": end,
                "weekdays": sorted(set(weekdays)), "timezone": _timezone(item),
                "not": bool(item.get("not")), "value": None,
            })
        elif kind == "compare":
            variable = _text(item, "variable", required=True, label=f"condition {i} variable")
            if not VARIABLE.match(variable):
                _fail(f"condition {i}: variable may only use letters, numbers, _ . / -")
            value = item.get("value")
            if not isinstance(value, (str, int, float, bool)):
                _fail(f"condition {i}: value must be a string, number or boolean")
            cleaned.append({
                "type": "compare", "variable": variable,
                "op": _choice(item, "op", OPERATORS, label=f"condition {i} op"),
                "value": value, "not": bool(item.get("not")),
            })
        else:
            _fail(f"condition {i}: type must be compare or time_window")
    return {"match": _choice(conditions, "match", ["all", "any"], default="all", label="conditions.match"), "items": cleaned}


# --- actions ------------------------------------------------------------------

def _clean_action(action, i, trigger, automation_id):
    if not isinstance(action, dict):
        _fail(f"action {i} must be an object")
    kind = action.get("type")
    if kind not in ACTIONS:
        _fail(f"action {i}: type must be one of: {', '.join(ACTIONS)}")
    label = f"action {i}"
    out = {"type": kind}
    if kind == "email":
        out["to"] = _text(action, "to", required=True, max_length=254, label=f"{label} to")
        if not EMAIL.match(out["to"]):
            _fail(f"{label}: {out['to']!r} is not an email address")
        out["subject"] = _text(action, "subject", max_length=300)
        out["body"] = _text(action, "body", max_length=10000)
    elif kind == "slack":
        out["conversation_id"] = _text(action, "conversation_id", required=True, max_length=40, label=f"{label} conversation_id")
        out["message"] = _text(action, "message", required=True, max_length=10000, label=f"{label} message")
    elif kind == "webhook":
        out["url"] = _text(action, "url", required=True, max_length=2000, label=f"{label} url")
        parsed = urlparse(out["url"])
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            _fail(f"{label}: url must start with http:// or https://")
        out["method"] = _choice(action, "method", ["POST", "PUT", "PATCH", "GET", "DELETE"], default="POST", label=f"{label} method")
        out["body"] = _text(action, "body", max_length=10000)
    elif kind.startswith("deployment."):
        out["namespace"] = _text(action, "namespace", max_length=63)
        out["deployment"] = _text(action, "deployment", max_length=253)
        if out["deployment"] and not out["namespace"]:
            out["namespace"] = "default"
        if not out["deployment"] and not trigger["type"].startswith("deployment."):
            _fail(f"{label}: choose a deployment (only deployment triggers can supply one)")
        if kind == "deployment.scale":
            out["mode"] = _choice(action, "mode", ["set", "increase", "decrease"], default="increase", label=f"{label} mode")
            out["amount"] = _number(action, "amount", default=1, minimum=0, maximum=MAX_REPLICAS, integer=True, label=f"{label} amount")
            default_min = 0 if out["mode"] == "set" else 1
            out["min"] = _number(action, "min", default=default_min, minimum=0, maximum=MAX_REPLICAS, integer=True, label=f"{label} min")
            out["max"] = _number(action, "max", default=10, minimum=1, maximum=MAX_REPLICAS, integer=True, label=f"{label} max")
            if out["min"] > out["max"]:
                _fail(f"{label}: min must not be more than max")
        elif kind == "deployment.resources":
            changes = action.get("resources") or []
            if not isinstance(changes, list) or not 1 <= len(changes) <= 4:
                _fail(f"{label}: resources must list 1 to 4 changes")
            out["resources"] = []
            seen = set()
            for change in changes:
                if not isinstance(change, dict):
                    _fail(f"{label}: each resource change must be an object")
                c = {
                    "resource": _choice(change, "resource", ["cpu", "memory"], label=f"{label} resource"),
                    "kind": _choice(change, "kind", ["requests", "limits"], label=f"{label} kind"),
                    "mode": _choice(change, "mode", ["set", "multiply"], default="set", label=f"{label} mode"),
                }
                if (c["resource"], c["kind"]) in seen:
                    _fail(f"{label}: {c['resource']} {c['kind']} is listed twice")
                seen.add((c["resource"], c["kind"]))
                if c["mode"] == "set":
                    c["value"] = _quantity(change.get("value", ""), f"{label} value")
                    c["max"] = ""
                else:
                    c["value"] = str(_number(change, "value", minimum=0.1, maximum=10, label=f"{label} factor"))
                    c["max"] = _quantity(change["max"], f"{label} max") if str(change.get("max") or "").strip() else ""
                out["resources"].append(c)
        elif kind == "deployment.set_env":
            out["name"] = _text(action, "name", required=True, max_length=200, label=f"{label} name")
            if not ENV_NAME.match(out["name"]):
                _fail(f"{label}: {out['name']!r} is not a valid environment variable name")
            out["value"] = _text(action, "value", max_length=10000)
    elif kind == "vm.power":
        out["machine"] = _text(action, "machine", max_length=255)
        out["vm"] = _text(action, "vm", max_length=255)
        if not (out["machine"] and out["vm"]) and trigger["type"] != "vm.status":
            _fail(f"{label}: choose a machine and VM (only VM triggers can supply them)")
        out["operation"] = _choice(action, "operation", ["start", "stop", "restart"], label=f"{label} operation")
        out["force"] = bool(action.get("force"))
    elif kind == "wait":
        out["seconds"] = _number(action, "seconds", minimum=1, maximum=MAX_WAIT, label=f"{label} seconds")
    elif kind == "automation.toggle":
        out["automation_id"] = _text(action, "automation_id", required=True, max_length=36, label=f"{label} automation_id")
        if out["automation_id"] == automation_id:
            _fail(f"{label}: an automation cannot enable or disable itself")
        out["operation"] = _choice(action, "operation", ["enable", "disable"], label=f"{label} operation")
    return out


def clean_definition(data, *, automation_id, existing=None, known_ids=()):
    """Validate a definition and return it in the stored shape (without history).

    ``existing`` is the stored automation when editing (it keeps the webhook token hash;
    a newly made token is returned under trigger.token, see split_webhook_token);
    ``known_ids`` are the IDs of other automations, for chaining.
    """
    if not isinstance(data, dict):
        _fail("the automation must be an object")
    allowed = {"name", "description", "trigger", "conditions", "actions", "cooldown_seconds", "enabled"}
    unknown = set(data) - allowed
    if unknown:
        _fail(f"Unknown fields: {', '.join(sorted(unknown))}.")
    trigger = _clean_trigger(data.get("trigger"), (existing or {}).get("trigger"))
    if trigger["type"] == "automation.finished":
        if trigger["automation_id"] == automation_id:
            _fail("an automation cannot be triggered by itself finishing")
        if trigger["automation_id"] not in known_ids:
            _fail(f"automation {trigger['automation_id']} does not exist")
    actions = data.get("actions")
    if not isinstance(actions, list) or not 1 <= len(actions) <= MAX_ACTIONS:
        _fail(f"actions must be a list of 1 to {MAX_ACTIONS} actions")
    cleaned_actions = [_clean_action(action, i, trigger, automation_id) for i, action in enumerate(actions, 1)]
    for action in cleaned_actions:
        if action["type"] == "automation.toggle" and action["automation_id"] not in known_ids:
            _fail(f"automation {action['automation_id']} does not exist")
    return {
        "id": automation_id,
        "version": SCHEMA_VERSION,
        "name": _text(data, "name", required=True, max_length=100),
        "description": _text(data, "description", max_length=500),
        "trigger": trigger,
        "conditions": _clean_conditions(data.get("conditions")),
        "actions": cleaned_actions,
        "cooldown_seconds": _number(data, "cooldown_seconds", default=0, minimum=0, maximum=MAX_COOLDOWN, label="cooldown_seconds"),
    }


# --- version 1 -----------------------------------------------------------------

_V1_METRIC_OPS = {
    "greater than": "above", "greater than or equal": "above",
    "less than": "below", "less than or equal": "below",
}


def is_v1(data):
    return isinstance(data, dict) and data.get("version") != SCHEMA_VERSION


def _go_time(value):
    """Version 1 stored Go's zero time for "never"."""
    if not value or str(value).startswith("0001-"):
        return None
    return value


def upgrade_v1(data):
    """Convert a version 1 automation (one trigger, condition and action) to version 2."""
    automation_id = data.get("id") or ""
    old_trigger = data.get("trigger") or {}
    condition = data.get("condition") or None
    items = []
    kind = old_trigger.get("type")
    if kind == "time":
        trigger = {"type": "schedule.once", "at": int(old_trigger.get("time") or 0)}
    elif kind == "interval":
        trigger = {"type": "schedule.interval", "every": float(old_trigger.get("every") or 60)}
    else:  # "machines info refresh": every minute, for every machine
        trigger = {"type": "schedule.interval", "every": 60.0}
        variable = (condition or {}).get("variable", "")
        parts = variable.split(".")
        op = (condition or {}).get("op")
        value = (condition or {}).get("value")
        if (
            len(parts) == 3 and parts[0] == "machines_info" and parts[2] in MACHINE_METRICS
            and op in _V1_METRIC_OPS and not condition.get("not")
            and isinstance(value, (int, float)) and not isinstance(value, bool)
        ):
            # the usual case: "machine X's metric is over a value" is now its own trigger
            trigger = {
                "type": "machine.metric", "machine": parts[1], "metric": parts[2],
                "op": _V1_METRIC_OPS[op], "threshold": value, "for_seconds": 0, "repeat": False,
            }
            condition = None
    if condition:
        items.append({
            "type": "compare", "variable": condition.get("variable", ""), "op": condition.get("op", "equals"),
            "value": condition.get("value"), "not": bool(condition.get("not")),
        })

    old_action = data.get("action") or {}
    if old_action.get("type") == "slack":
        slack = old_action.get("slack") or {}
        action = {"type": "slack", "conversation_id": slack.get("conversation_id", ""), "message": slack.get("message", "")}
    else:
        email = old_action.get("email") or {}
        action = {"type": "email", "to": email.get("to", ""), "subject": email.get("subject", ""), "body": email.get("body", "")}

    runs = []
    for i, error in enumerate(reversed(data.get("error_logs") or [])):
        when = error.get("timestamp")
        runs.append({
            "id": f"v1-{i}", "started_at": when, "finished_at": when, "cause": "Before the upgrade",
            "outcome": "failed", "steps": [{"type": action["type"], "outcome": "failed", "message": error.get("message", "")}],
        })

    upgraded = {
        "id": automation_id,
        "version": SCHEMA_VERSION,
        "name": f"Automation {automation_id[:8]}",
        "description": "",
        "enabled": bool(data.get("enabled")),
        "trigger": trigger,
        "conditions": {"match": "all", "items": items},
        "actions": [action],
        "cooldown_seconds": 0,
        "runs": runs[:50],
    }
    if _go_time(data.get("last_triggered")):
        upgraded["last_triggered"] = data["last_triggered"]
    if _go_time(data.get("last_action_done")):
        upgraded["last_run"] = data["last_action_done"]
    return upgraded


# --- summaries ----------------------------------------------------------------

def _deployment_target(item, fallback="any deployment"):
    if item.get("deployment"):
        return f"{item.get('namespace') or 'default'}/{item['deployment']}"
    if item.get("namespace"):
        return f"any deployment in {item['namespace']}"
    return fallback


def _duration(seconds):
    seconds = float(seconds or 0)
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size and seconds % size == 0:
            n = int(seconds // size)
            return f"{n} {unit}{'s' if n != 1 else ''}"
    n = int(seconds) if seconds == int(seconds) else seconds
    return f"{n} second{'s' if n != 1 else ''}"


def _number_text(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(value)) if value == int(value) else f"{value:g}"


def format_timestamp(value):
    try:
        return datetime.fromtimestamp(int(value), tz=dt_timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)


def _list_text(values, word="or"):
    values = list(values)
    if len(values) <= 1:
        return "".join(values)
    return f"{', '.join(values[:-1])} {word} {values[-1]}"


def trigger_summary(trigger, names=None):
    t = trigger or {}
    kind = t.get("type")
    hold = f" for {_duration(t['for_seconds'])}" if t.get("for_seconds") else ""
    if kind == "schedule.once":
        return f"Once, at {format_timestamp(t.get('at'))}"
    if kind == "schedule.interval":
        return f"Every {_duration(t.get('every'))}"
    if kind == "schedule.cron":
        return f"On schedule {t.get('cron')} ({t.get('timezone') or 'UTC'})"
    if kind == "deployment.status":
        text = f"When {_deployment_target(t)} changes status"
        if t.get("from"):
            text += f" from {_list_text(t['from'])}"
        if t.get("to"):
            text += f" to {_list_text(t['to'])}"
        return text
    if kind == "deployment.metric":
        label = DEPLOYMENT_METRICS.get(t.get("metric"), t.get("metric"))
        text = f"When {_deployment_target(t)}: {label} is {t.get('op')} {_number_text(t.get('threshold'))}{hold}"
        return text + (" (repeats while it stays there)" if t.get("repeat") else "")
    if kind == "deployment.health":
        return f"When {_deployment_target(t)}'s health check is {t.get('event')}{hold}"
    if kind in ("deployment.pods", "deployment.rollout"):
        event = EVENT_LABELS.get(t.get("event")) or ("a pod restarts or fails" if kind == "deployment.pods" else "a rollout starts, completes or fails")
        return f"When {event} in {_deployment_target(t)}"
    if kind == "deployment.lifecycle":
        event = EVENT_LABELS.get(t.get("event")) or "is created or deleted"
        return f"When {_deployment_target(t, 'a deployment')} {event}"
    machine = f"machine {t['machine']}" if t.get("machine") else "any machine"
    if kind == "machine.connectivity":
        return f"When {machine} goes {t.get('event')}{hold}" if t.get("event") == "offline" else f"When {machine} comes back online{hold}"
    if kind == "machine.metric":
        label = MACHINE_METRICS.get(t.get("metric"), t.get("metric"))
        text = f"When {machine}: {label} is {t.get('op')} {_number_text(t.get('threshold'))}{hold}"
        return text + (" (repeats while it stays there)" if t.get("repeat") else "")
    if kind == "machine.rebooted":
        return f"When {machine} reboots"
    if kind == "vm.status":
        vm = f"VM {t['vm']}" if t.get("vm") else "any VM"
        text = f"When {vm} on {machine} changes status"
        if t.get("from"):
            text += f" from {_list_text(t['from'])}"
        if t.get("to"):
            text += f" to {_list_text(t['to'])}"
        return text
    if kind == "webhook":
        return "When its webhook URL is called"
    if kind == "manual":
        return "Only when run by hand"
    if kind == "automation.finished":
        other = (names or {}).get(t.get("automation_id"), t.get("automation_id"))
        outcome = {"succeeded": " successfully", "failed": " with a failure"}.get(t.get("outcome"), "")
        return f"When automation “{other}” finishes{outcome}"
    return str(kind)


def condition_summary(condition):
    c = condition or {}
    if c.get("type") == "time_window":
        days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        parts = []
        if c.get("from"):
            parts.append(f"between {c['from']} and {c['to']}")
        if c.get("weekdays"):
            parts.append("on " + ", ".join(days[d - 1] for d in c["weekdays"]))
        text = "Time is " + " ".join(parts) + f" ({c.get('timezone') or 'UTC'})"
    else:
        op = OPERATOR_SYMBOLS.get(c.get("op"), c.get("op"))
        value = c.get("value")
        value = f"“{value}”" if isinstance(value, str) else str(value).lower() if isinstance(value, bool) else _number_text(value)
        text = f"{c.get('variable')} {op} {value}"
    return f"NOT ({text})" if c.get("not") else text


def conditions_summary(conditions):
    items = (conditions or {}).get("items") or []
    if not items:
        return ""
    joiner = " or " if (conditions or {}).get("match") == "any" else " and "
    return "If " + joiner.join(condition_summary(c) for c in items)


def action_summary(action, names=None):
    a = action or {}
    kind = a.get("type")
    target = _deployment_target(a, "the deployment that triggered it")
    if kind == "email":
        return f"Email {a.get('to')}"
    if kind == "slack":
        return f"Post to Slack {a.get('conversation_id')}"
    if kind == "webhook":
        return f"{a.get('method') or 'POST'} {a.get('url')}"
    if kind == "deployment.scale":
        bounds = f" (between {a.get('min')} and {a.get('max')})"
        if a.get("mode") == "set":
            return f"Scale {target} to {a.get('amount')} replicas{bounds}"
        verb = "Add" if a.get("mode") == "increase" else "Remove"
        n = a.get("amount")
        return f"{verb} {n} replica{'s' if n != 1 else ''} {'to' if verb == 'Add' else 'from'} {target}{bounds}"
    if kind == "deployment.resources":
        parts = []
        for c in a.get("resources") or []:
            name = f"{c.get('resource')} {'request' if c.get('kind') == 'requests' else 'limit'}"
            if c.get("mode") == "multiply":
                cap = f" (at most {c['max']})" if c.get("max") else ""
                parts.append(f"{name} ×{_number_text(c.get('value'))}{cap}")
            else:
                parts.append(f"{name} = {c.get('value')}")
        return f"Set {', '.join(parts)} on {target}"
    if kind == "deployment.restart":
        return f"Restart {target}"
    if kind == "deployment.stop":
        return f"Stop {target}"
    if kind == "deployment.start":
        return f"Start {target}"
    if kind == "deployment.rollback":
        return f"Roll {target} back to its previous image"
    if kind == "deployment.set_env":
        return f"Set {a.get('name')} on {target}"
    if kind == "vm.power":
        vm = f"VM {a['vm']} on {a['machine']}" if a.get("vm") else "the VM that triggered it"
        return f"{(a.get('operation') or '').capitalize()} {vm}" + (" (forced)" if a.get("force") else "")
    if kind == "wait":
        return f"Wait {_duration(a.get('seconds'))}"
    if kind == "automation.toggle":
        other = (names or {}).get(a.get("automation_id"), a.get("automation_id"))
        return f"{(a.get('operation') or '').capitalize()} automation “{other}”"
    return str(kind)


def describe(automation, names=None):
    """Add plain-English summaries to an automation (for templates)."""
    automation = dict(automation)
    automation["trigger_summary"] = trigger_summary(automation.get("trigger"), names)
    automation["conditions_summary"] = conditions_summary(automation.get("conditions"))
    automation["action_summaries"] = [action_summary(a, names) for a in automation.get("actions") or []]
    automation["condition_summaries"] = [condition_summary(c) for c in (automation.get("conditions") or {}).get("items") or []]
    if automation.get("cooldown_seconds"):
        automation["cooldown_summary"] = f"At most once every {_duration(automation['cooldown_seconds'])}"
    return automation
