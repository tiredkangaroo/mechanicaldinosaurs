"""Audit logging.

Every request that reaches the console (UI or API) is recorded as a semantic
*event* such as ``deployment.viewed`` ("Viewed deployment web in production")
rather than as a raw method/URL/body. Events are looked up by URL name and HTTP
method in ``audit_events.EVENTS``; views can add detail (the outcome, an error
message, a generated ID) with :func:`annotate`.

Request bodies, headers and credentials are never stored. Only fields that an
event explicitly lists, and that aren't secret, are copied into ``metadata``.
"""

import logging
from collections import defaultdict
from ipaddress import ip_address

from django.contrib.auth.models import User
from django.urls import Resolver404, resolve

from .models import AuditLog

logger = logging.getLogger(__name__)

# Field names that must never be written to the audit log, even if an event
# lists them by mistake.
SECRET_FIELD_NAMES = {
    "password", "secret_key", "token", "api_token", "api_key", "ca_cert",
    "client_cert", "client_key", "authorization", "key", "raw_key",
    "csrfmiddlewaretoken", "env_vars", "env",
    # OAuth
    "code", "code_verifier", "code_challenge", "refresh_token", "access_token",
    "client_secret", "state",
}

# Routes that are not user activity: load-balancer health probes, and the
# public OAuth discovery documents that MCP clients fetch before connecting.
SKIPPED_URL_NAMES = {"health", "oauth_protected_resource", "oauth_authorization_server"}

MAX_VALUE_LENGTH = 500


class Event:
    """Describes how one route + method is written to the audit log."""

    def __init__(self, action, description, target_type="", target_id="", fields=()):
        self.action = action
        self.description = description
        self.target_type = target_type
        self.target_id = target_id
        self.fields = tuple(fields)


def annotate(request, *, outcome=None, error=None, context=None, metadata=None,
             target_id=None, action=None, description=None, actor=None):
    """Attach extra audit detail to the current request.

    ``context`` values are available to the event's description template and
    ``metadata`` values are stored with the entry. Both must be non-secret.
    """
    audit = request.__dict__.setdefault("_audit", {"context": {}, "metadata": {}})
    if outcome is not None:
        audit["outcome"] = outcome
    if error:
        # A 4xx/5xx response already reads as a failure; this also marks views
        # that report an error on a 200 page (e.g. settings forms) as failed.
        audit["metadata"]["error"] = _clip(str(error))
    if context:
        audit["context"].update(context)
    if metadata:
        audit["metadata"].update(metadata)
    if target_id is not None:
        audit["target_id"] = target_id
    if action is not None:
        audit["action"] = action
    if description is not None:
        audit["description"] = description
    if actor is not None:
        audit["actor"] = actor


def set_api_identity(request, api_key):
    """Mark the request as an API call made with ``api_key`` (may be None)."""
    request.audit_source = AuditLog.SOURCE_API
    request.audit_api_key = api_key
    if api_key is not None:
        request.audit_actor = api_key.user


def _clip(value):
    value = str(value)
    return value if len(value) <= MAX_VALUE_LENGTH else value[: MAX_VALUE_LENGTH - 1] + "…"


def _parse_ip(value):
    try:
        address = ip_address(value.strip())
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _client_ip(request):
    """The visitor's address, from the one header that visitors can't set themselves.

    Cloudflare overwrites CF-Connecting-IP, and its tunnel connects from this machine. Anyone
    who connects from elsewhere could have made the header up. X-Forwarded-For is never used:
    Cloudflare only adds to what the visitor sent.
    """
    peer = request.META.get("REMOTE_ADDR") or ""
    peer_ip = _parse_ip(peer)
    if peer_ip is not None and peer_ip.is_loopback:
        visitor = _parse_ip(request.META.get("HTTP_CF_CONNECTING_IP", ""))
        if visitor is not None:
            return str(visitor)
    return peer


def _request_data(request):
    """Return the parsed request body (JSON for the API, form data for the UI)."""
    data = getattr(request, "api_data", None)
    if isinstance(data, dict):
        return data
    try:
        return request.POST if request.method == "POST" else request.GET
    except Exception:
        return {}


def _safe_fields(data, field_names):
    recorded = {}
    for name in field_names:
        if name.lower() in SECRET_FIELD_NAMES or name not in data:
            continue
        if hasattr(data, "getlist"):
            values = data.getlist(name)
            value = values[0] if len(values) == 1 else values
        else:
            value = data.get(name)
        if isinstance(value, (list, tuple)):
            value = [_clip(item) if isinstance(item, str) else item for item in value]
        elif isinstance(value, str):
            value = _clip(value.strip())
        elif not isinstance(value, (int, float, bool, type(None))):
            value = _clip(value)
        recorded[name] = value
    return recorded


def _outcome_for_status(status_code):
    if status_code in (401, 403):
        return AuditLog.OUTCOME_DENIED
    if status_code >= 400:
        return AuditLog.OUTCOME_FAILURE
    return AuditLog.OUTCOME_SUCCESS


def _event_for(match, request):
    from .audit_events import EVENTS, fallback_event

    if match is None:
        return Event(
            "page.not_found",
            "Requested a page that does not exist",
            fields=(),
        )

    spec = EVENTS.get(match.url_name)
    if spec is None:
        return fallback_event(match, request)
    if isinstance(spec, dict):
        method = "GET" if request.method == "HEAD" else request.method
        spec = spec.get(method) or spec.get("*")
        if spec is None:
            return Event(
                "request.method_not_allowed",
                f"Sent an unsupported {request.method} request to {match.url_name}",
            )
    if callable(spec) and not isinstance(spec, Event):
        spec = spec(request, _request_data(request))
    return spec


def record_request(request, response):
    if getattr(request, "audit_skip", False):
        # Already recorded as a more specific event (an MCP tool call).
        return None
    try:
        match = resolve(request.path_info)
    except Resolver404:
        match = None
    if match is not None and match.url_name in SKIPPED_URL_NAMES:
        return None

    audit = getattr(request, "_audit", {"context": {}, "metadata": {}})
    event = _event_for(match, request)
    data = _request_data(request)

    recorded_fields = _safe_fields(data, event.fields)
    template_values = defaultdict(lambda: "?")
    template_values.update({"path": request.path})
    if match is not None:
        template_values.update(match.kwargs)
    template_values.update({k: v for k, v in recorded_fields.items() if v not in ("", None)})
    template_values.update(audit["context"])

    def render(template):
        try:
            return template.format_map(template_values)
        except (ValueError, IndexError, AttributeError):
            return template

    actor = audit.get("actor") or getattr(request, "audit_actor", None)
    if actor is None:
        user = getattr(request, "user", None)
        if isinstance(user, User) and user.is_authenticated:
            actor = user
    actor_name = ""
    if isinstance(actor, User):
        actor_name = actor.get_username()
    elif isinstance(actor, str):
        actor_name, actor = actor, None

    metadata = {**recorded_fields, **audit["metadata"]}
    if match is None:
        metadata["path"] = _clip(request.path)
    if request.method not in ("GET", "HEAD"):
        metadata.setdefault("method", request.method)

    status_code = getattr(response, "status_code", None)
    if status_code == 405 and not audit.get("action"):
        event = Event(
            "request.method_not_allowed",
            f"Sent a {request.method} request to {{path}}, which doesn't accept it",
            event.target_type,
            event.target_id,
        )
    outcome = audit.get("outcome") or _outcome_for_status(status_code or 200)
    if outcome == AuditLog.OUTCOME_SUCCESS and "error" in audit["metadata"]:
        outcome = AuditLog.OUTCOME_FAILURE

    api_key = getattr(request, "audit_api_key", None)
    return AuditLog.objects.create(
        user=actor if isinstance(actor, User) else None,
        actor=actor_name[:150],
        api_key=api_key,
        api_key_name=str(api_key or "")[:150],
        source=getattr(request, "audit_source", AuditLog.SOURCE_UI),
        action=(audit.get("action") or event.action)[:64],
        description=_clip(audit.get("description") or render(event.description))[:512],
        target_type=event.target_type,
        target_id=_clip(audit.get("target_id") or render(event.target_id))[:512],
        outcome=outcome,
        status_code=status_code,
        metadata=metadata,
        ipaddr=_client_ip(request),
        user_agent=_clip(request.META.get("HTTP_USER_AGENT", ""))[:512],
    )


class AuditLoggerMiddleware:
    """Record one audit event per request, after the view has run."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        try:
            record_request(request, response)
        except Exception:
            # Auditing must never take the console down, but a failure to
            # record should be loud in the server logs.
            logger.exception("Could not write audit log entry for %s", request.path)
        return response
