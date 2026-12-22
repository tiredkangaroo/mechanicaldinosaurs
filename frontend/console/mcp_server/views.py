"""An MCP (Model Context Protocol) server for the console, at ``/mcp``.

It speaks MCP's Streamable HTTP transport in its simplest, stateless form:
each JSON-RPC message is one POST, answered with one JSON response (no SSE
streams and no sessions), so it runs in the normal Django/gunicorn process.

Clients authenticate with a console API key (``Authorization: Bearer mdk_…``),
and every tool calls the matching v1 API endpoint, so a key can do exactly what
it could do through the API. Each tool call is written to the audit log as
that endpoint's event (``deployment.viewed`` and so on) with source ``mcp``.
"""

import io
import json
import logging
from urllib.parse import urlencode, urlsplit

from django.core.handlers.wsgi import WSGIRequest
from django.http import HttpResponse, JsonResponse
from django.urls import Resolver404, resolve
from django.views.decorators.csrf import csrf_exempt

from .. import audit
from ..api.base import authenticate_api_key, bearer_token
from ..oauth import authenticate_access_token, protected_resource_metadata_url
from ..api_key_permissions import AUDIT_LOG_READ_PERMISSION
from ..models import AuditLog
from .tools import AUDIT_LOG_TOOLS, TOOLS, TOOLS_BY_NAME

logger = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
SERVER_INFO = {
    "name": "mechanical-dinosaurs-console",
    "title": "Mechanical Dinosaurs console",
    "version": "1.0.0",
}
INSTRUCTIONS = (
    "Manage the Mechanical Dinosaurs console: machines and their VMs, Kubernetes deployments, "
    "public routes through Cloudflare tunnels, automations, settings and API keys. "
    "Only the tools this API key's permissions allow are listed. Deployment names usually end "
    "in -deployment; use list_deployments or list_machines to find names before acting."
)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

MAX_TEXT_LENGTH = 200_000
# Request headers an inner API call inherits from the MCP request.
_BODY_META = {"CONTENT_TYPE", "CONTENT_LENGTH", "QUERY_STRING", "wsgi.input"}


class RPCError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _rpc_result(message_id, result):
    return JsonResponse({"jsonrpc": "2.0", "id": message_id, "result": result})


def _rpc_error(message_id, code, message, status=200):
    return JsonResponse(
        {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}},
        status=status,
    )


def _with_cors(response):
    """Let browser-based MCP clients on any site call the server.

    Safe because the server never uses cookies: every request must carry an
    API key or OAuth access token, which another site's page doesn't have.
    """
    response["Access-Control-Allow-Origin"] = "*"
    response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    response["Access-Control-Allow-Headers"] = "Authorization, Content-Type, MCP-Protocol-Version, Mcp-Session-Id"
    response["Access-Control-Expose-Headers"] = "WWW-Authenticate, Mcp-Session-Id"
    return response


# --- tools -----------------------------------------------------------------------

def _view_for(tool):
    """The API view a tool calls (resolved with placeholder path values)."""
    path = tool.path
    for name in tool.path_params:
        path = path.replace("{%s}" % name, "1")
    return resolve(path).func


def _required_permissions(tool):
    permissions, _handler = _view_for(tool).api_methods[tool.method]
    return {permissions} if isinstance(permissions, str) else set(permissions)


def available_tools(api_key):
    """The tools this key can use: its permissions allow it (and, for the audit log, a superuser)."""
    granted = set(api_key.permissions)
    tools = []
    for tool in TOOLS:
        if tool.name in AUDIT_LOG_TOOLS and not (
            api_key.user.is_superuser and AUDIT_LOG_READ_PERMISSION in granted
        ):
            continue
        if _required_permissions(tool) & granted:
            tools.append(tool)
    return tools


def _check_arguments(tool, arguments):
    unknown = sorted(set(arguments) - set(tool.params))
    if unknown:
        return f"Unknown arguments: {', '.join(unknown)}."
    missing = [name for name in tool.required if arguments.get(name) in (None, "")]
    if missing:
        return f"Missing required arguments: {', '.join(missing)}."
    for name in tool.path_params:
        value = arguments[name]
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            return f"{name} must be a string."
        if "/" in str(value) or str(value) in (".", ".."):
            return f"{name} is not a valid name."
    return None


def _inner_request(request, method, path, query, body):
    """A request for an API endpoint, with the MCP request's caller details."""
    # WSGI carries the path as UTF-8 bytes decoded as Latin-1.
    wsgi_path = path.encode("utf-8").decode("latin-1")
    data = json.dumps(body).encode() if body is not None else b""
    environ = {key: value for key, value in request.META.items() if key not in _BODY_META}
    environ.update({
        "REQUEST_METHOD": method,
        "SCRIPT_NAME": "",
        "PATH_INFO": wsgi_path,
        "QUERY_STRING": urlencode(query, doseq=True),
        "CONTENT_TYPE": "application/json" if body is not None else "",
        "CONTENT_LENGTH": str(len(data)),
        "wsgi.input": io.BytesIO(data),
    })
    return WSGIRequest(environ)


def _call_api(request, tool, arguments):
    path = tool.path
    for name in tool.path_params:
        path = path.replace("{%s}" % name, str(arguments[name]))
    rest = {k: v for k, v in arguments.items() if k not in tool.path_params}
    query = {}
    body = None
    if tool.method == "GET":
        query = {k: str(v).lower() if isinstance(v, bool) else v for k, v in rest.items() if v is not None}
    else:
        body = rest

    inner = _inner_request(request, tool.method, path, query, body)
    inner.preauthenticated_api_key = request.mcp_api_key
    try:
        match = resolve(path)
    except Resolver404:
        return HttpResponse(json.dumps({"error": "Not found."}), status=404, content_type="application/json")
    inner.resolver_match = match
    response = match.func(inner, *match.args, **match.kwargs)

    # Record the call as the endpoint's own event, marked as coming from MCP.
    inner.audit_source = AuditLog.SOURCE_MCP
    audit.annotate(inner, metadata={"mcp_tool": tool.name})
    try:
        audit.record_request(inner, response)
    except Exception:
        logger.exception("Could not write audit log entry for MCP tool %s", tool.name)
    return response


def _tool_result(response):
    status = response.status_code
    streaming = getattr(response, "streaming", False)
    if streaming:
        # A file can be any size: keep only its beginning.
        content = b""
        for chunk in response.streaming_content:
            content += chunk
            if len(content) > MAX_TEXT_LENGTH:
                content = content[:MAX_TEXT_LENGTH] + "\n…(truncated)".encode()
                break
        response.close()
    else:
        content = response.content
    content_type = response.get("Content-Type", "")

    data = None
    if content and content_type.startswith("application/json"):
        try:
            data = json.loads(content)
        except ValueError:
            pass

    if status >= 400:
        message = data.get("error") if isinstance(data, dict) else None
        message = message or content.decode("utf-8", "replace") or f"HTTP {status}"
        return {"content": [{"type": "text", "text": f"Error ({status}): {message}"}], "isError": True}

    if status == 204 or not content:
        data = {"ok": True}
    if data is None:
        text = content.decode("utf-8", "replace")
        if len(text) > MAX_TEXT_LENGTH and not streaming:
            text = "…(truncated)\n" + text[-MAX_TEXT_LENGTH:]
        return {"content": [{"type": "text", "text": text}]}

    result = {"content": [{"type": "text", "text": json.dumps(data, indent=2, default=str)}]}
    if isinstance(data, dict):
        result["structuredContent"] = data
    return result


# --- JSON-RPC methods ----------------------------------------------------------------

def _initialize(request, api_key, params):
    requested = params.get("protocolVersion")
    version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
    client = params.get("clientInfo") or {}
    client_name = str(client.get("name") or "an MCP client")
    audit.annotate(
        request,
        action="mcp.connected",
        description=f"Connected MCP client {client_name}"[:200],
        metadata={
            "client_name": client_name[:150],
            "client_version": str(client.get("version") or "")[:50],
            "protocol_version": version,
        },
    )
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": SERVER_INFO,
        "instructions": INSTRUCTIONS,
    }


def _list_tools(request, api_key, params):
    tools = available_tools(api_key)
    audit.annotate(
        request,
        action="mcp.tools_listed",
        description="Listed MCP tools",
        metadata={"tool_count": len(tools)},
    )
    return {"tools": [tool.definition() for tool in tools]}


def _call_tool(request, api_key, params):
    name = params.get("name")
    arguments = params.get("arguments") or {}
    tool = TOOLS_BY_NAME.get(name) if isinstance(name, str) else None
    if tool is None:
        audit.annotate(
            request, action="mcp.tool_call_rejected", description=f"Called unknown MCP tool {name}"[:200],
            error="Unknown tool.",
        )
        raise RPCError(INVALID_PARAMS, f"Unknown tool: {name}")
    if not isinstance(arguments, dict):
        problem = "arguments must be an object."
    else:
        problem = _check_arguments(tool, arguments)
    if problem:
        audit.annotate(
            request, action="mcp.tool_call_rejected", description=f"Called MCP tool {name} with invalid arguments",
            error=problem, metadata={"mcp_tool": name},
        )
        return {"content": [{"type": "text", "text": problem}], "isError": True}

    response = _call_api(request, tool, arguments)
    # The API call recorded its own, more specific event.
    request.audit_skip = True
    return _tool_result(response)


def _ping(request, api_key, params):
    request.audit_skip = True  # Keep-alives aren't user activity.
    return {}


METHODS = {
    "initialize": _initialize,
    "ping": _ping,
    "tools/list": _list_tools,
    "tools/call": _call_tool,
}


# --- HTTP endpoint ----------------------------------------------------------------

@csrf_exempt
def mcp_endpoint(request):
    return _with_cors(_handle(request))


def _handle(request):
    request.audit_source = AuditLog.SOURCE_MCP
    audit.annotate(request, action="mcp.request", description="Sent an MCP request")

    if request.method == "OPTIONS":
        request.audit_skip = True  # CORS preflight, not activity
        return HttpResponse(status=204)

    if request.method != "POST":
        # No server-initiated SSE stream and no sessions to delete.
        audit.annotate(request, description=f"Sent a {request.method} request to the MCP endpoint"[:200])
        response = JsonResponse({"error": "Send MCP messages with POST."}, status=405)
        response["Allow"] = "POST, OPTIONS"
        return response

    # A console API key, or an access token from a person's OAuth connection.
    token = bearer_token(request)
    api_key = authenticate_api_key(request) or (token and authenticate_access_token(request, token)) or None
    audit.set_api_identity(request, api_key)
    request.audit_source = AuditLog.SOURCE_MCP
    request.mcp_api_key = api_key
    if api_key is None:
        audit.annotate(
            request, error="Missing or invalid API key or access token.", outcome=AuditLog.OUTCOME_DENIED,
        )
        response = _rpc_error(None, INVALID_REQUEST, "Sign in with OAuth or send a console API key.", status=401)
        # Points clients at the OAuth discovery documents (MCP authorization spec).
        challenge = f'Bearer resource_metadata="{protected_resource_metadata_url(request)}"'
        if token:
            challenge += ', error="invalid_token"'
        response["WWW-Authenticate"] = challenge
        return response

    header_version = request.headers.get("MCP-Protocol-Version")
    if header_version and header_version not in SUPPORTED_PROTOCOL_VERSIONS:
        audit.annotate(request, error=f"Unsupported protocol version {header_version[:30]}.")
        return _rpc_error(None, INVALID_REQUEST, f"Unsupported MCP-Protocol-Version: {header_version}", status=400)

    try:
        message = json.loads(request.body)
    except ValueError:
        audit.annotate(request, error="The request body is not JSON.")
        return _rpc_error(None, PARSE_ERROR, "Parse error", status=400)

    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        audit.annotate(request, error="Not a single JSON-RPC 2.0 message.")
        return _rpc_error(None, INVALID_REQUEST, "Send one JSON-RPC 2.0 message per request.", status=400)

    method = message.get("method")
    if "id" not in message or message.get("id") is None:
        # Notifications (and client responses) need no answer.
        request.audit_skip = True
        return HttpResponse(status=202)

    message_id = message["id"]
    if not isinstance(method, str):
        audit.annotate(request, error="Missing method.")
        return _rpc_error(message_id, INVALID_REQUEST, "Missing method.")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        audit.annotate(request, error="params must be an object.")
        return _rpc_error(message_id, INVALID_PARAMS, "params must be an object.")

    handler = METHODS.get(method)
    if handler is None:
        audit.annotate(
            request, description=f"Sent unsupported MCP request {method}"[:200], error="Method not found.",
        )
        return _rpc_error(message_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    try:
        return _rpc_result(message_id, handler(request, api_key, params))
    except RPCError as error:
        return _rpc_error(message_id, error.code, error.message)
    except Exception as error:
        logger.exception("MCP %s failed", method)
        audit.annotate(request, error=f"{type(error).__name__}: {error}")
        return _rpc_error(message_id, -32603, "Internal error.")
