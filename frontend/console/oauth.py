"""OAuth 2.1 for the MCP server: each person connects an app with their own account.

The console is both the authorization server and the resource server (the
MCP endpoint at ``/mcp``), following the MCP authorization spec:

- ``/.well-known/oauth-protected-resource[/mcp]`` (RFC 9728) and
  ``/.well-known/oauth-authorization-server`` (RFC 8414) let clients discover
  the endpoints below from the MCP endpoint's ``401``.
- ``/oauth/register`` is open dynamic client registration (RFC 7591).
- ``/oauth/authorize`` signs the person in and shows a consent screen where
  they pick the permissions to grant. Authorization code + PKCE (S256) only.
- ``/oauth/token`` exchanges codes and rotates refresh tokens.
- ``/oauth/revoke`` revokes tokens (RFC 7009).

A connection is stored as an :class:`APIKey` with ``oauth_client`` set, so it
has the same permissions, audit trail and revocation as a key; the app gets
short-lived access tokens (``mdo_…``) that only work on the MCP endpoint.
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
from datetime import timedelta
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.db import transaction
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import audit
from .api_key_permissions import VALID_PERMISSIONS, permissions_for_user
from .models import APIKey, AuditLog, OAuthAuthorizationCode, OAuthClient, OAuthToken

ACCESS_TOKEN_LIFETIME = timedelta(hours=1)
REFRESH_TOKEN_LIFETIME = timedelta(days=30)
CODE_LIFETIME = timedelta(minutes=10)

ACCESS_TOKEN_PREFIX = "mdo_"
REFRESH_TOKEN_PREFIX = "mdr_"
CODE_PREFIX = "mdc_"
OAUTH_KEY_PREFIX = "oauth"

# Pre-selected on the consent screen when the app doesn't ask for anything.
DEFAULT_PERMISSIONS = frozenset(p for p in VALID_PERMISSIONS if p.endswith(":read")) - {"audit_log:read"}

MAX_REDIRECT_URIS = 10
MAX_URI_LENGTH = 2000
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# --- URLs ------------------------------------------------------------------------

def issuer(request):
    return f"{request.scheme}://{request.get_host()}"


def mcp_resource(request):
    """The MCP endpoint's canonical URL, which tokens are issued for."""
    return issuer(request) + "/mcp"


def protected_resource_metadata_url(request):
    return issuer(request) + "/.well-known/oauth-protected-resource/mcp"


def _resource_matches(request, resource):
    return resource.rstrip("/") == mcp_resource(request)


def _cors(response):
    # Discovery, registration and token requests carry no cookies, so any
    # origin may make them (browser-based MCP clients need this).
    response["Access-Control-Allow-Origin"] = "*"
    response["Access-Control-Allow-Headers"] = "Authorization, Content-Type, MCP-Protocol-Version"
    response["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


def _json(data, status=200):
    response = JsonResponse(data, status=status)
    response["Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    return _cors(response)


def _oauth_error(error, description, status=400):
    response = _json({"error": error, "error_description": description}, status=status)
    if status == 401:
        response["WWW-Authenticate"] = 'Basic realm="oauth"'
    return response


# --- discovery -------------------------------------------------------------------

def protected_resource_metadata(request):
    if request.method == "OPTIONS":
        return _cors(HttpResponse())
    return _cors(JsonResponse({
        "resource": mcp_resource(request),
        "resource_name": "Mechanical Dinosaurs console",
        "authorization_servers": [issuer(request)],
        "scopes_supported": sorted(VALID_PERMISSIONS),
        "bearer_methods_supported": ["header"],
    }))


def authorization_server_metadata(request):
    if request.method == "OPTIONS":
        return _cors(HttpResponse())
    base = issuer(request)
    auth_methods = [method for method, _ in OAuthClient.AUTH_METHOD_CHOICES]
    return _cors(JsonResponse({
        "issuer": base,
        "authorization_endpoint": base + reverse("oauth_authorize"),
        "token_endpoint": base + reverse("oauth_token"),
        "registration_endpoint": base + reverse("oauth_register"),
        "revocation_endpoint": base + reverse("oauth_revoke"),
        "scopes_supported": sorted(VALID_PERMISSIONS),
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": auth_methods,
        "revocation_endpoint_auth_methods_supported": auth_methods,
        "authorization_response_iss_parameter_supported": True,
    }))


# --- dynamic client registration ---------------------------------------------------

def _valid_redirect_uri(uri):
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI_LENGTH:
        return False
    parts = urlsplit(uri)
    if parts.fragment or not parts.netloc or parts.username or parts.password:
        return False
    if parts.scheme == "https":
        return True
    # Plain http only back to the person's own computer (native and CLI apps).
    return parts.scheme == "http" and (parts.hostname or "") in LOOPBACK_HOSTS


def _is_loopback(parts):
    host = parts.hostname or ""
    if host in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def redirect_uri_registered(client, redirect_uri):
    """Exact match, except that loopback redirects may use any port (RFC 8252)."""
    if not isinstance(redirect_uri, str) or not redirect_uri:
        return False
    if redirect_uri in client.redirect_uris:
        return True
    given = urlsplit(redirect_uri)
    if given.scheme != "http" or not _is_loopback(given):
        return False
    for registered in client.redirect_uris:
        parts = urlsplit(registered)
        if (parts.scheme, parts.hostname, parts.path, parts.query) == (
            given.scheme, given.hostname, given.path, given.query,
        ):
            return True
    return False


@csrf_exempt
def register(request):
    request.audit_source = AuditLog.SOURCE_MCP
    if request.method == "OPTIONS":
        request.audit_skip = True
        return _cors(HttpResponse())
    if request.method != "POST":
        response = _oauth_error("invalid_request", "Register with POST.", status=405)
        response["Allow"] = "POST, OPTIONS"
        return response

    def reject(description, error="invalid_client_metadata"):
        audit.annotate(request, error=description)
        return _oauth_error(error, description)

    limit = settings.OAUTH_MAX_REGISTERED_APPS
    if OAuthClient.objects.count() >= limit:
        audit.annotate(
            request,
            outcome=AuditLog.OUTCOME_DENIED,
            error=f"The limit of {limit} registered OAuth apps was reached.",
            description="Tried to register an OAuth app, but the registration limit was reached",
        )
        return _oauth_error(
            "registration_limit_reached",
            "This console isn't accepting new apps right now. Ask an administrator to remove unused ones.",
            status=403,
        )

    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return reject("The body must be JSON.")
    if not isinstance(data, dict):
        return reject("The body must be a JSON object.")

    redirect_uris = data.get("redirect_uris")
    if not isinstance(redirect_uris, list) or not redirect_uris or len(redirect_uris) > MAX_REDIRECT_URIS:
        return reject(f"redirect_uris must list 1 to {MAX_REDIRECT_URIS} URIs.", "invalid_redirect_uri")
    bad = [uri for uri in redirect_uris if not _valid_redirect_uri(uri)]
    if bad:
        return reject(
            "Redirect URIs must be https, or http to localhost, without a fragment.", "invalid_redirect_uri",
        )

    auth_method = data.get("token_endpoint_auth_method") or OAuthClient.AUTH_SECRET_BASIC
    if auth_method not in dict(OAuthClient.AUTH_METHOD_CHOICES):
        return reject("token_endpoint_auth_method must be none, client_secret_post or client_secret_basic.")
    grant_types = data.get("grant_types") or ["authorization_code"]
    if not isinstance(grant_types, list) or set(grant_types) - {"authorization_code", "refresh_token"}:
        return reject("Only the authorization_code and refresh_token grant types are supported.")
    response_types = data.get("response_types") or ["code"]
    if response_types != ["code"]:
        return reject('Only the "code" response type is supported.')

    name = str(data.get("client_name") or "").strip()[:100] or "Unnamed app"
    client_uri = data.get("client_uri")
    client_uri = client_uri if isinstance(client_uri, str) and client_uri.startswith("https://") else ""

    client_secret = None
    if auth_method != OAuthClient.AUTH_NONE:
        client_secret = secrets.token_urlsafe(32)
    client = OAuthClient.objects.create(
        client_id=secrets.token_urlsafe(24),
        client_secret_hash=_hash(client_secret) if client_secret else "",
        name=name,
        client_uri=client_uri[:512],
        redirect_uris=redirect_uris,
        token_endpoint_auth_method=auth_method,
    )
    audit.annotate(
        request,
        context={"client_name": name, "client_id": client.client_id},
        metadata={"redirect_uris": [uri[:200] for uri in redirect_uris], "auth_method": auth_method},
    )

    body = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.timestamp()),
        "client_name": name,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": auth_method,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    if client_uri:
        body["client_uri"] = client_uri
    if client_secret:
        body["client_secret"] = client_secret
        body["client_secret_expires_at"] = 0
    return _json(body, status=201)


# --- authorization (consent screen) ---------------------------------------------------

AUTHORIZE_PARAMS = (
    "response_type", "client_id", "redirect_uri", "state", "scope",
    "code_challenge", "code_challenge_method", "resource",
)


def _redirect_with(redirect_uri, **params):
    """Redirect to the app with ``params`` added to the redirect URI's query."""
    parts = urlsplit(redirect_uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query += [(key, value) for key, value in params.items() if value is not None]
    response = HttpResponseRedirect(urlunsplit(parts._replace(query=urlencode(query))))
    response["Cache-Control"] = "no-store"
    return response


def _requested_permissions(scope):
    return [p for p in (scope or "").split() if p in VALID_PERMISSIONS]


def _validate_authorization(request, params):
    """Return ``(client, error_response)`` for an authorization request.

    Problems with the client or redirect URI are shown on a page (never
    redirected, so an attacker can't bounce people to their site); other
    problems are sent back to the app as OAuth errors.
    """
    client = OAuthClient.objects.filter(client_id=params.get("client_id") or "").first()
    if client is None:
        return None, _error_page(request, "This app isn't registered with the console.")
    redirect_uri = params.get("redirect_uri") or ""
    if not redirect_uri and len(client.redirect_uris) == 1:
        redirect_uri = params["redirect_uri"] = client.redirect_uris[0]
    if not redirect_uri_registered(client, redirect_uri):
        return None, _error_page(request, "The app sent a redirect address it didn't register.")

    state = params.get("state")
    iss = issuer(request)

    def fail(error, description):
        audit.annotate(request, error=description)
        return client, _redirect_with(
            redirect_uri, error=error, error_description=description, state=state, iss=iss,
        )

    if params.get("response_type") != "code":
        return fail("unsupported_response_type", 'response_type must be "code".')
    if not params.get("code_challenge") or params.get("code_challenge_method") != "S256":
        return fail("invalid_request", "PKCE with code_challenge_method S256 is required.")
    if not 43 <= len(params["code_challenge"]) <= 128:
        return fail("invalid_request", "code_challenge is not a valid S256 challenge.")
    resource = params.get("resource")
    if resource and not _resource_matches(request, resource):
        return fail("invalid_target", f"This server only issues tokens for {mcp_resource(request)}.")
    return client, None


def _error_page(request, message, status=400):
    audit.annotate(request, error=message)
    return render(request, "oauth_authorize.html", {"fatal_error": message}, status=status)


@never_cache
def authorize(request):
    source = request.POST if request.method == "POST" else request.GET
    params = {name: source.get(name) for name in AUTHORIZE_PARAMS}
    client, error = _validate_authorization(request, params)
    if client is not None:
        audit.annotate(request, context={"client_name": client.name, "client_id": client.client_id})
    if error is not None:
        return error
    if not request.user.is_authenticated:
        audit.annotate(request, description=f"Was asked to sign in to connect {client.name}"[:200])
        return redirect_to_login(request.get_full_path())

    grantable = dict(permissions_for_user(request.user))
    redirect_host = urlsplit(params["redirect_uri"]).netloc

    if request.method == "GET":
        requested = set(_requested_permissions(params.get("scope"))) or DEFAULT_PERMISSIONS
        existing = APIKey.objects.filter(
            user=request.user, oauth_client=client, revoked_at__isnull=True,
        ).first()
        return render(request, "oauth_authorize.html", {
            "client": client,
            "params": params,
            "redirect_host": redirect_host,
            "permissions": [(value, label, value in requested) for value, label in grantable.items()],
            "already_connected": existing is not None,
        })

    if request.method != "POST":
        return HttpResponse(status=405, headers={"Allow": "GET, POST"})

    if request.POST.get("decision") != "approve":
        audit.annotate(request, action="oauth.denied", description=f"Declined to connect {client.name}"[:200])
        return _redirect_with(
            params["redirect_uri"], error="access_denied",
            error_description="The person declined the connection.", state=params.get("state"),
            iss=issuer(request),
        )

    chosen = sorted(set(request.POST.getlist("permissions")) & set(grantable))
    if not chosen:
        audit.annotate(request, action="oauth.consent_viewed", error="No permissions were selected.")
        return render(request, "oauth_authorize.html", {
            "client": client,
            "params": params,
            "redirect_host": redirect_host,
            "permissions": [(value, label, False) for value, label in grantable.items()],
            "error": "Choose at least one permission, or cancel.",
        }, status=400)

    code = CODE_PREFIX + secrets.token_urlsafe(32)
    OAuthAuthorizationCode.objects.create(
        code_hash=_hash(code),
        client=client,
        user=request.user,
        redirect_uri=params["redirect_uri"],
        code_challenge=params["code_challenge"],
        resource=(params.get("resource") or mcp_resource(request)).rstrip("/"),
        permissions=chosen,
        expires_at=timezone.now() + CODE_LIFETIME,
    )
    audit.annotate(request, metadata={"permissions": chosen})
    return _redirect_with(params["redirect_uri"], code=code, state=params.get("state"), iss=issuer(request))


# --- token endpoint -------------------------------------------------------------------

def _authenticate_client(request):
    """Return ``(client, error_response)`` using the client's registered auth method."""
    client_id = request.POST.get("client_id")
    secret = request.POST.get("client_secret")
    method = None
    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(authorization[6:].strip(), validate=True).decode("utf-8")
            basic_id, _, basic_secret = decoded.partition(":")
        except (ValueError, UnicodeDecodeError):
            return None, _oauth_error("invalid_client", "Malformed Basic credentials.", status=401)
        basic_id, basic_secret = unquote(basic_id), unquote(basic_secret)
        if client_id and client_id != basic_id:
            return None, _oauth_error("invalid_client", "client_id doesn't match the credentials.", status=401)
        client_id, secret, method = basic_id, basic_secret, OAuthClient.AUTH_SECRET_BASIC
    elif secret:
        method = OAuthClient.AUTH_SECRET_POST

    client = OAuthClient.objects.filter(client_id=client_id or "").first()
    if client is None:
        return None, _oauth_error("invalid_client", "Unknown client.", status=401)
    if client.token_endpoint_auth_method == OAuthClient.AUTH_NONE:
        return client, None
    if not secret or not hmac.compare_digest(_hash(secret), client.client_secret_hash):
        return None, _oauth_error("invalid_client", "Client authentication failed.", status=401)
    # Accept either secret method: clients disagree on which one they registered.
    if method is None:
        return None, _oauth_error("invalid_client", "Client authentication failed.", status=401)
    return client, None


def _issue_tokens(api_key, resource):
    access_token = ACCESS_TOKEN_PREFIX + secrets.token_urlsafe(32)
    refresh_token = REFRESH_TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = timezone.now()
    token = OAuthToken.objects.create(
        api_key=api_key,
        access_token_hash=_hash(access_token),
        refresh_token_hash=_hash(refresh_token),
        resource=resource,
        access_expires_at=now + ACCESS_TOKEN_LIFETIME,
        refresh_expires_at=now + REFRESH_TOKEN_LIFETIME,
    )
    body = {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_TOKEN_LIFETIME.total_seconds()),
        "refresh_token": refresh_token,
        "scope": " ".join(api_key.permissions),
    }
    return token, body


def _connection_for(user, client, permissions):
    """The person's connection to this app (reused if they connect again)."""
    api_key = APIKey.objects.filter(user=user, oauth_client=client, revoked_at__isnull=True).first()
    if api_key is None:
        return APIKey.objects.create(
            user=user,
            name=client.name,
            key_prefix=OAUTH_KEY_PREFIX,
            key_hash=_hash(secrets.token_urlsafe(32)),  # never handed out
            permissions=permissions,
            oauth_client=client,
        )
    if api_key.permissions != permissions:
        api_key.permissions = permissions
        api_key.save(update_fields=["permissions"])
    return api_key


def _revoke_tokens(api_key, now=None):
    OAuthToken.objects.filter(api_key=api_key, revoked_at__isnull=True).update(revoked_at=now or timezone.now())


def _exchange_code(request, client):
    code_value = request.POST.get("code") or ""
    now = timezone.now()
    code = OAuthAuthorizationCode.objects.select_for_update().select_related("user").filter(
        code_hash=_hash(code_value), client=client,
    ).first()
    if code is None:
        return _oauth_error("invalid_grant", "Unknown authorization code.")
    audit.annotate(request, actor=code.user)
    if code.used_at is not None:
        # A replayed code may be stolen: revoke what it was exchanged for.
        if code.token_id:
            OAuthToken.objects.filter(pk=code.token_id).update(revoked_at=now)
        return _oauth_error("invalid_grant", "This authorization code was already used.")
    code.used_at = now
    code.save(update_fields=["used_at"])
    if code.expires_at <= now:
        return _oauth_error("invalid_grant", "The authorization code expired.")
    if not code.user.is_active:
        return _oauth_error("invalid_grant", "The account is deactivated.")
    if request.POST.get("redirect_uri", code.redirect_uri) != code.redirect_uri:
        return _oauth_error("invalid_grant", "redirect_uri doesn't match the authorization request.")
    verifier = request.POST.get("code_verifier") or ""
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii", "replace")).digest())
    if not 43 <= len(verifier) <= 128 or not hmac.compare_digest(challenge.rstrip(b"=").decode(), code.code_challenge):
        return _oauth_error("invalid_grant", "code_verifier doesn't match the code challenge.")
    resource = request.POST.get("resource")
    if resource and resource.rstrip("/") != code.resource:
        return _oauth_error("invalid_target", "resource doesn't match the authorization request.")

    api_key = _connection_for(code.user, client, code.permissions)
    token, body = _issue_tokens(api_key, code.resource)
    code.token = token
    code.save(update_fields=["token"])
    request.audit_api_key = api_key
    audit.annotate(
        request,
        action="oauth.connected",
        description=f"Connected {client.name} to the console"[:200],
        target_id=str(api_key.id),
        metadata={"permissions": api_key.permissions},
    )
    return _json(body)


def _refresh(request, client):
    now = timezone.now()
    token = OAuthToken.objects.select_for_update().select_related("api_key__user").filter(
        refresh_token_hash=_hash(request.POST.get("refresh_token") or ""),
        api_key__oauth_client=client,
    ).first()
    if token is None:
        return _oauth_error("invalid_grant", "Unknown refresh token.")
    api_key = token.api_key
    request.audit_api_key = api_key
    audit.annotate(request, actor=api_key.user, target_id=str(api_key.id))
    if token.refreshed_at is not None:
        # Refresh tokens are single-use; a second use means one leaked.
        _revoke_tokens(api_key, now)
        audit.annotate(request, metadata={"reused_refresh_token": True})
        return _oauth_error("invalid_grant", "This refresh token was already used; sign in again.")
    if token.revoked_at or api_key.revoked_at or not api_key.user.is_active:
        return _oauth_error("invalid_grant", "This connection was revoked.")
    if token.refresh_expires_at <= now:
        return _oauth_error("invalid_grant", "The refresh token expired; sign in again.")
    resource = request.POST.get("resource")
    if resource and resource.rstrip("/") != token.resource:
        return _oauth_error("invalid_target", "resource doesn't match this connection.")

    token.refreshed_at = token.revoked_at = now
    token.save(update_fields=["refreshed_at", "revoked_at"])
    _new_token, body = _issue_tokens(api_key, token.resource)
    return _json(body)


def _clean_up(now):
    """Drop expired codes and long-dead tokens so the tables don't grow forever."""
    OAuthAuthorizationCode.objects.filter(expires_at__lt=now - timedelta(days=1)).delete()
    OAuthToken.objects.filter(refresh_expires_at__lt=now - timedelta(days=1)).delete()
    OAuthToken.objects.filter(revoked_at__lt=now - REFRESH_TOKEN_LIFETIME).delete()


@csrf_exempt
def token(request):
    request.audit_source = AuditLog.SOURCE_MCP
    if request.method == "OPTIONS":
        request.audit_skip = True
        return _cors(HttpResponse())
    if request.method != "POST":
        response = _oauth_error("invalid_request", "Use POST.", status=405)
        response["Allow"] = "POST, OPTIONS"
        return response

    grant_type = request.POST.get("grant_type")
    client, error = _authenticate_client(request)
    if client is not None:
        audit.annotate(request, context={"client_name": client.name, "client_id": client.client_id})
    if error is not None:
        audit.annotate(request, outcome=AuditLog.OUTCOME_DENIED, error="Client authentication failed.")
        return error

    with transaction.atomic():
        if grant_type == "authorization_code":
            response = _exchange_code(request, client)
        elif grant_type == "refresh_token":
            audit.annotate(request, action="oauth.token_refreshed",
                           description=f"Refreshed {client.name}'s access token"[:200])
            response = _refresh(request, client)
        else:
            response = _oauth_error("unsupported_grant_type", "Use authorization_code or refresh_token.")
    if response.status_code >= 400:
        audit.annotate(request, error=json.loads(response.content).get("error_description"))
    else:
        _clean_up(timezone.now())
    return response


@csrf_exempt
def revoke(request):
    request.audit_source = AuditLog.SOURCE_MCP
    if request.method == "OPTIONS":
        request.audit_skip = True
        return _cors(HttpResponse())
    if request.method != "POST":
        response = _oauth_error("invalid_request", "Use POST.", status=405)
        response["Allow"] = "POST, OPTIONS"
        return response
    client, error = _authenticate_client(request)
    if error is not None:
        audit.annotate(request, outcome=AuditLog.OUTCOME_DENIED, error="Client authentication failed.")
        return error
    audit.annotate(request, context={"client_name": client.name, "client_id": client.client_id})

    value = request.POST.get("token") or ""
    token = OAuthToken.objects.select_related("api_key__user").filter(
        api_key__oauth_client=client,
    ).filter(
        **({"refresh_token_hash": _hash(value)} if value.startswith(REFRESH_TOKEN_PREFIX)
           else {"access_token_hash": _hash(value)})
    ).first()
    if token is not None:
        request.audit_api_key = token.api_key
        audit.annotate(request, actor=token.api_key.user, target_id=str(token.api_key_id))
        if token.revoked_at is None:
            token.revoked_at = timezone.now()
            token.save(update_fields=["revoked_at"])
    else:
        audit.annotate(request, metadata={"token_found": False})
    # RFC 7009: the same answer whether or not the token existed.
    return _cors(HttpResponse(status=200))


# --- resource server ---------------------------------------------------------------------

def authenticate_access_token(request, raw_token):
    """Return the connection (APIKey) for a valid MCP access token, or None."""
    if not raw_token.startswith(ACCESS_TOKEN_PREFIX):
        return None
    token = OAuthToken.objects.select_related("api_key__user").filter(
        access_token_hash=_hash(raw_token),
        revoked_at__isnull=True,
        access_expires_at__gt=timezone.now(),
        api_key__revoked_at__isnull=True,
        api_key__user__is_active=True,
    ).first()
    if token is None or (token.resource and not _resource_matches(request, token.resource)):
        return None
    APIKey.objects.filter(pk=token.api_key_id).update(last_used_at=timezone.now())
    return token.api_key


# --- managing connections in the console ------------------------------------------------

def revoke_connection(user, key_id):
    """Disconnect one of ``user``'s apps; returns the connection or None."""
    api_key = APIKey.objects.filter(
        id=key_id, user=user, oauth_client__isnull=False, revoked_at__isnull=True,
    ).first()
    if api_key is None:
        return None
    now = timezone.now()
    api_key.revoked_at = now
    api_key.save(update_fields=["revoked_at"])
    _revoke_tokens(api_key, now)
    return api_key


@login_required
@require_POST
def disconnect_app(request, key_id):
    api_key = revoke_connection(request.user, key_id)
    if api_key is None:
        audit.annotate(request, error="Connected app not found.")
        return HttpResponse("Connected app not found.", status=404, content_type="text/plain")
    audit.annotate(request, context={"app_name": api_key.name})
    return redirect(reverse("console_settings") + "?tab=connected_apps")

