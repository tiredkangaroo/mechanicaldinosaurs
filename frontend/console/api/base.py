"""Authentication, permissions and JSON plumbing for the v1 API."""

import hashlib
import json
import logging
from datetime import date, datetime
from decimal import Decimal

from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from kubernetes import client

from .. import audit
from ..models import APIKey
from ..ops import OperationError
from ..permissions import key_permissions

logger = logging.getLogger(__name__)

BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
FORM_CONTENT_TYPES = {"multipart/form-data", "application/x-www-form-urlencoded"}


class APIError(OperationError):
    pass


def bearer_token(request):
    authorization = request.headers.get("Authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token or " " in token:
        return None
    return token


def authenticate_api_key(request):
    """Return the active, unrevoked APIKey of an active user, or None.

    Only keys people created work here; OAuth connections use access tokens,
    which are only accepted by the MCP endpoint.
    """
    token = bearer_token(request)
    if token is None:
        return None

    key_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    api_key = APIKey.objects.select_related("user").filter(
        key_hash=key_hash,
        revoked_at__isnull=True,
        user__is_active=True,
        oauth_client__isnull=True,
    ).first()
    if api_key:
        APIKey.objects.filter(pk=api_key.pk).update(last_used_at=timezone.now())
    return api_key


def _presented_key_prefix(request):
    token = request.headers.get("Authorization", "").partition(" ")[2].strip()
    return token[:12] if token.startswith("mdk_") else None


def to_json(value):
    """Turn Kubernetes models, datetimes and Decimals into JSON-safe values."""
    if isinstance(value, dict):
        return {str(k): to_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_json(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if hasattr(value, "openapi_types"):
        return client.ApiClient().sanitize_for_serialization(value)
    return value


def respond(data=None, status=200):
    if status == 204:
        return HttpResponse(status=204)
    return JsonResponse(to_json(data), status=status, safe=False)


def error_response(message, status, headers=None):
    return JsonResponse({"error": message}, status=status, headers=headers)


def body_fields(data, allowed, required=()):
    """Reject unknown keys (typos would otherwise be ignored silently)."""
    unknown = set(data) - set(allowed)
    if unknown:
        raise APIError(f"Unknown fields: {', '.join(sorted(unknown))}.")
    missing = [field for field in required if data.get(field) in (None, "")]
    if missing:
        raise APIError(f"Missing required fields: {', '.join(missing)}.")
    return data


def _read_json_body(request, handler):
    """Set ``request.api_data`` from the JSON body; returns an error response if it can't.

    A handler with a true ``raw_body`` attribute reads the request itself.
    """
    request.api_data = {}
    if request.method not in BODY_METHODS or getattr(handler, "raw_body", False):
        return None
    if request.content_type in FORM_CONTENT_TYPES:
        # Some clients send an empty form for a body-less POST.
        if request.POST:
            return error_response("The request body must be JSON.", 415)
    elif request.body.strip():
        try:
            data = json.loads(request.body)
        except ValueError:
            return error_response("The request body must be JSON.", 400)
        if not isinstance(data, dict):
            return error_response("The request body must be a JSON object.", 400)
        request.api_data = data
    return None


def _run(request, handler, kwargs):
    try:
        return handler(request, **kwargs)
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return error_response(error.message, error.status)
    except Exception as error:
        logger.exception("Unhandled API error on %s", request.path)
        audit.annotate(request, error=f"{type(error).__name__}: {error}")
        return error_response("An unexpected error occurred.", 500)


def _method_not_allowed(request, allowed):
    response = error_response(f"Method {request.method} is not allowed here.", 405)
    response["Allow"] = ", ".join(allowed)
    return response


def ui_endpoint(**methods):
    """Build a JSON view for the console's own pages from ``METHOD=handler`` pairs.

    Handlers are the same as :func:`endpoint`'s, but the caller is the signed-in
    user, and Django's CSRF check applies. What they may do is checked by
    ``access.AccessMiddleware``.
    """
    allowed = sorted(methods)

    def view(request, **kwargs):
        if not request.user.is_authenticated:
            return error_response("Sign in again to continue.", 401)
        handler = methods.get(request.method)
        if handler is None:
            return _method_not_allowed(request, allowed)
        return _read_json_body(request, handler) or _run(request, handler, kwargs)

    view.answers_json = True
    return view


def endpoint(**methods):
    """Build an API view from ``METHOD=(permissions, handler)`` pairs.

    ``permissions`` is a permission name or a tuple of alternatives (any one is
    enough, and an empty tuple allows every key). Handlers receive ``(request, **url_kwargs)`` and return a
    response; ``request.api_data`` holds the parsed JSON body (``{}`` when
    empty), ``request.api_key`` and ``request.api_user`` the caller, and
    ``request.permissions`` what the caller can do.
    Every call is written to the audit log by ``AuditLoggerMiddleware``.
    """
    allowed = sorted(set(methods) | ({"HEAD"} if "GET" in methods else set()))

    @csrf_exempt
    def view(request, **kwargs):
        # The MCP server authenticates its caller (API key or OAuth token)
        # before calling an endpoint on its behalf.
        api_key = getattr(request, "preauthenticated_api_key", None) or authenticate_api_key(request)
        audit.set_api_identity(request, api_key)
        if api_key is None:
            prefix = _presented_key_prefix(request)
            audit.annotate(
                request,
                metadata={"presented_key_prefix": prefix} if prefix else None,
                error="Missing or invalid API key.",
                outcome="denied",
            )
            return error_response(
                "A valid API key is required.", 401, headers={"WWW-Authenticate": "Bearer"},
            )

        method = "GET" if request.method == "HEAD" else request.method
        if method not in methods:
            return _method_not_allowed(request, allowed)

        permissions, handler = methods[method]
        if isinstance(permissions, str):
            permissions = (permissions,)
        request.permissions = key_permissions(api_key)
        if permissions and not set(permissions) & request.permissions:
            audit.annotate(request, metadata={"required_permission": " or ".join(permissions)})
            return error_response(
                f"This API key lacks the required permission: {' or '.join(permissions)}.", 403,
            )

        request.api_key = api_key
        request.api_user = api_key.user
        return _read_json_body(request, handler) or _run(request, handler, kwargs)

    # Read by the MCP server to show each key only the tools it can use.
    view.api_methods = methods
    return view
