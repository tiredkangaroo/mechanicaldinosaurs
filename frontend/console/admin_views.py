"""The admin pages, for signed-in superusers (see access.py): an overview, the audit log and
people's accounts. The database pages are in admin_database.py.
"""

import platform
import re
from datetime import timedelta

import django
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import SESSION_KEY, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db import connection
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from . import audit
from .admin_keys import revoke
from .credential_crypto import encryption_key_configured
from .email_views import email_settings_summary
from .grants import Actor
from .invites import annotate_invite, invite_user, pending_invites, resend_invite, withdraw_invite
from .log_filters import before, conditions, moment, option, position
from .models import APIKey, AuditLog, Machine, OAuthClient, UserAccess, UserInvite
from .ops import NotFound, OperationError
from .permissions import VALID_PERMISSIONS, granted_permissions, permission_grid, permission_summary
from .user_views import (
    annotate_user, delete_user_account, find_user, set_user_active, update_user_account,
)
from .version import CONSOLE_VERSION

PAGE_SIZE = 100
LAST_DAY = timedelta(hours=24)


# --- overview --------------------------------------------------------------------------

def _database():
    if connection.vendor != "postgresql":
        return connection.display_name
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_database_size(current_database())")
        return f"PostgreSQL {connection.pg_version // 10000}, {filesizeformat(cursor.fetchone()[0])}"


@login_required
@require_GET
def overview(request):
    recent = AuditLog.objects.filter(timestamp__gte=timezone.now() - LAST_DAY)
    keys = APIKey.objects.filter(revoked_at__isnull=True)
    return render(request, "admin_panel/overview.html", {
        "admin_tab": "overview",
        "counts": [
            ("Active users", User.objects.filter(is_active=True).count(), reverse("admin_users")),
            ("Pending invites", UserInvite.objects.count(), reverse("admin_users")),
            ("API keys", keys.filter(oauth_client__isnull=True).count(), reverse("admin_keys")),
            ("Connected apps", keys.filter(oauth_client__isnull=False).count(), reverse("admin_keys")),
            ("Registered apps", f"{OAuthClient.objects.count()} of {settings.OAUTH_MAX_REGISTERED_APPS}",
             reverse("admin_keys")),
            ("Machines", Machine.objects.count(), reverse("admin_table", args=["console.machine"])),
        ],
        "activity": recent.count(),
        "problems": recent.exclude(outcome=AuditLog.OUTCOME_SUCCESS).order_by("-timestamp", "-id")[:10],
        "system": [
            ("Console version", CONSOLE_VERSION or "Unknown"),
            ("Django", django.get_version()),
            ("Python", platform.python_version()),
            ("Database", _database()),
            ("Debug mode", "On" if settings.DEBUG else "Off"),
            ("Credential encryption", "Set up" if encryption_key_configured() else "Not set up"),
            ("Email", email_settings_summary()["email_address"] or "Not set up"),
        ],
    })


# --- audit log -------------------------------------------------------------------------

KEY = re.compile(r"/key/([0-9]{1,18})")  # names in the log end in a bracket


def _by_key(value):
    """A key that exists by its ID, as names aren't unique and can change. Others by name."""
    if found := KEY.fullmatch(value):
        return Q(api_key_id=int(found[1]))
    return Q(api_key_name="" if value == "/none" else value)


def _key_options():
    keys = APIKey.objects.select_related("user").order_by("user__username", "name", "pk")
    deleted = AuditLog.objects.filter(api_key__isnull=True).exclude(api_key_name="")
    return [
        *(option(f"/key/{key.pk}", str(key), key.user.username) for key in keys),
        *(option(name, name, "Deleted") for name in
          deleted.order_by("api_key_name").values_list("api_key_name", flat=True).distinct()),
        option("/none", "Without one"),
    ]


FIELDS = {
    "actor": {"exact": lambda value: Q(actor="" if value == "/nobody" else value)},
    "api_key": {"exact": _by_key},
    "action": {"exact": lambda value: Q(action=value)},
    "description": {
        "exact": lambda value: Q(description__iexact=value), "part": lambda value: Q(description__icontains=value),
    },
    "target_type": {"exact": lambda value: Q(target_type=value)},
    "target_id": {"exact": lambda value: Q(target_id=value), "part": lambda value: Q(target_id__icontains=value)},
    "outcome": {"exact": lambda value: Q(outcome=value)},
    "source": {"exact": lambda value: Q(source=value)},
    "ip": {"exact": lambda value: Q(ipaddr=value), "part": lambda value: Q(ipaddr__icontains=value)},
    "time": {
        "after": lambda value: Q(timestamp__gte=moment(value)), "before": lambda value: Q(timestamp__lt=moment(value)),
    },
}


def _distinct(field):
    return AuditLog.objects.exclude(**{field: ""}).order_by(field).values_list(field, flat=True).distinct()


def _sentence(name):
    return name.replace("_", " ").capitalize()


@login_required
@require_GET
def audit_log(request):
    return render(request, "admin_panel/audit_log.html", {"admin_tab": "audit_log", "fields": [
        {"name": "actor", "label": "User", "options": [
            *(option(name, name) for name in _distinct("actor")), option("/nobody", "Nobody signed in"),
        ]},
        {"name": "action", "label": "Event", "options": [
            option(action, action, _sentence(action.split(".")[0])) for action in _distinct("action")
        ]},
        {"name": "description", "label": "Description", "partial": True, "phrases": True, "placeholder": "Viewed"},
        {"name": "outcome", "label": "Outcome", "options": [option(*choice) for choice in AuditLog.OUTCOME_CHOICES]},
        {"name": "source", "label": "Source", "options": [option(*choice) for choice in AuditLog.SOURCE_CHOICES]},
        {"name": "api_key", "label": "API key or app", "options": _key_options()},
        {"name": "target_type", "label": "Target type", "options": [
            option(name, _sentence(name)) for name in _distinct("target_type")
        ]},
        {"name": "target_id", "label": "Target", "partial": True, "phrases": True, "placeholder": "prod/web"},
        {"name": "ip", "label": "IP address", "partial": True, "placeholder": "203.0.113.7"},
        {"name": "time", "label": "Time", "time": True},
    ]})


def _audit_entries(params):
    entries = AuditLog.objects.filter(conditions(params, FIELDS))
    if search := params.get("q", "").strip().replace("\0", ""):
        entries = entries.filter(
            Q(description__icontains=search) | Q(actor__icontains=search) | Q(action__icontains=search)
            | Q(api_key_name__icontains=search) | Q(target_id__icontains=search) | Q(ipaddr__icontains=search)
        )
    return before(entries, params, "timestamp").order_by("-timestamp", "-id")


def _audit_entry(entry):
    return {
        "id": entry.pk,
        "time": entry.timestamp.isoformat(),
        "actor": entry.actor,
        "user_url": reverse("admin_user", args=[entry.user_id]) if entry.user_id else "",
        "api_key": entry.api_key_name,
        "api_key_url": reverse("admin_key", args=[entry.api_key_id]) if entry.api_key_id else "",
        "source": entry.get_source_display(),
        "action": entry.action,
        "description": entry.description,
        "target_type": entry.target_type,
        "target_id": entry.target_id,
        "outcome": entry.outcome,
        "outcome_label": entry.get_outcome_display(),
        "status_code": entry.status_code,
        "metadata": entry.metadata,
        "ip": entry.ipaddr,
        "user_agent": entry.user_agent,
    }


@login_required
@never_cache
@require_GET
def audit_log_data(request):
    # the page asks every few seconds; opening it is what's in the audit log
    request.audit_skip = True
    try:
        entries = list(_audit_entries(request.GET)[:PAGE_SIZE + 1])
    except OperationError as error:
        return JsonResponse({"error": error.message}, status=400)
    more = len(entries) > PAGE_SIZE
    entries = entries[:PAGE_SIZE]
    return JsonResponse({
        "entries": [_audit_entry(entry) for entry in entries],
        "next": position(entries[-1], "timestamp") if more else None,
        "notices": [],
    })


# --- users -----------------------------------------------------------------------------

def _sessions():
    """The sessions that are signed in, by user ID (as text)."""
    found = {}
    for session in Session.objects.filter(expire_date__gt=timezone.now()):
        if user_id := session.get_decoded().get(SESSION_KEY):
            found.setdefault(user_id, []).append(session)
    return found


def _users_page(request, status=200, **extra):
    people = list(User.objects.annotate(
        key_count=Count("api_keys", filter=Q(api_keys__revoked_at__isnull=True)),
    ).order_by("-is_active", "username"))
    sessions = _sessions()
    for person in people:
        person.session_count = len(sessions.get(str(person.pk), []))
        person.summary = [] if person.is_superuser else permission_summary(granted_permissions(person))
    return render(request, "admin_panel/users.html", {
        "admin_tab": "users",
        "people": people,
        "invites": pending_invites(),
        "invites_ready": email_settings_summary()["credentials_configured"],
        "new_user_grid": permission_grid(VALID_PERMISSIONS, extra.pop("new_user_permissions", ())),
        **extra,
    }, status=status)


def _invite_id(request):
    try:
        return int(request.POST.get("invite_id", ""))
    except ValueError:
        raise NotFound("Invite not found.") from None


INVITE_ACTIONS = {
    "invite": lambda request, actor: invite_user(
        request, actor, request.POST.get("email"), request.POST.getlist("permissions")),
    "resend": lambda request, actor: resend_invite(request, actor, _invite_id(request)),
    "withdraw": lambda request, actor: withdraw_invite(request, actor, _invite_id(request)),
}


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def users(request):
    if request.method != "POST":
        return _users_page(request)
    action = request.POST.get("action")
    try:
        if action not in INVITE_ACTIONS:
            raise OperationError("Unknown action.")
        invite = INVITE_ACTIONS[action](request, Actor.of(request))
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return _users_page(
            request, status=error.status, error=error.message,
            new_email=request.POST.get("email", ""), new_user_permissions=request.POST.getlist("permissions"),
        )
    annotate_invite(request, invite)
    done = "Withdrew the invite for" if action == "withdraw" else "Sent an invite to"
    messages.success(request, f"{done} {invite.email}.")
    return redirect("admin_users")


def _update(request, actor, user):
    myself = user.pk == request.user.pk
    superuser = user.is_superuser if myself else "is_superuser" in request.POST
    changed = update_user_account(
        actor, user.pk,
        username=request.POST.get("username"),
        email=request.POST.get("email", "").strip(),
        password=request.POST.get("password") or None,
        is_superuser=superuser,
        permissions=None if superuser else request.POST.getlist("permissions"),
    )
    if myself:
        update_session_auth_hash(request, changed)  # stay signed in with a new password
    return "Saved."


def _set_active(active):
    def operation(request, actor, user):
        annotate_user(request, set_user_active(actor, user.pk, active))
        return "Reactivated." if active else "Deactivated. Their API keys and connected apps were deleted."
    return operation


def _delete(request, actor, user):
    annotate_user(request, delete_user_account(actor, user.pk))
    return f"Deleted {user.username}."


def _sign_out(request, actor, user):
    sessions = [
        session for session in _sessions().get(str(user.pk), []) if session.pk != request.session.session_key
    ]
    Session.objects.filter(pk__in=[session.pk for session in sessions]).delete()
    audit.annotate(request, metadata={"sessions": len(sessions)})
    return f"Ended {len(sessions)} session{'' if len(sessions) == 1 else 's'}."


def _revoke_key(request, actor, user):
    key_id = request.POST.get("key_id", "")
    api_key = APIKey.objects.filter(user=user, pk=key_id).first() if key_id.isascii() and key_id.isdigit() else None
    if api_key is None:
        raise NotFound("API key not found.")
    audit.annotate(request, context={"key_name": str(api_key)})
    return revoke(request, api_key)


USER_ACTIONS = {
    "update": _update, "deactivate": _set_active(False), "activate": _set_active(True), "delete": _delete,
    "sign_out": _sign_out, "revoke_key": _revoke_key,
}


@login_required
@sensitive_post_parameters("password")
@require_http_methods(["GET", "HEAD", "POST"])
def user(request, user_id):
    try:
        person = find_user(user_id)
    except NotFound:
        messages.error(request, "That user doesn't exist anymore.")
        return redirect("admin_users")
    audit.annotate(request, context={"username": person.username})
    error, status = "", 200
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action not in USER_ACTIONS:
                raise OperationError("Unknown action.")
            messages.success(request, USER_ACTIONS[action](request, Actor.of(request), person))
        except OperationError as problem:
            error, status = problem.message, problem.status
            audit.annotate(request, error=error)
        else:
            return redirect("admin_users") if action == "delete" else redirect("admin_user", user_id)
    keys = list(APIKey.objects.filter(user=person, revoked_at__isnull=True).order_by("-created_at"))
    for key in keys:
        key.summary = permission_summary(key.permissions)
    access = UserAccess.objects.filter(user=person).first()
    return render(request, "admin_panel/user.html", {
        "admin_tab": "users",
        "person": person,
        "is_self": person.pk == request.user.pk,
        # also for superusers: it is what they keep if they stop being one
        "grid": permission_grid(VALID_PERMISSIONS, access.permissions if access else ()),
        "keys": keys,
        "session_count": len(_sessions().get(str(person.pk), [])),
        "error": error,
    }, status=status)
