"""The API keys and connected apps in the settings. The rules are in grants.py."""

from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import audit
from .grants import Actor, issue_api_key, revoke_key, update_key
from .linked_api_context import linked_api_context
from .ops import OperationError


def _page(request, tab, status=200, **extra):
    return render(request, "linked_apis.html", linked_api_context(tab, request, **extra), status=status)


def _failed(request, tab, error, **extra):
    audit.annotate(request, error=error.message)
    return _page(request, tab, status=error.status, error=error.message, **extra)


@login_required
def api_keys(request):
    return _page(request, "api_keys")


@login_required
@require_POST
@never_cache
def create_api_key(request):
    name = request.POST.get("name", "")
    try:
        api_key, raw_key = issue_api_key(Actor.of(request), name, request.POST.getlist("permissions"))
    except OperationError as error:
        return _failed(
            request, "api_keys", error, new_key_name=name, new_key_permissions=request.POST.getlist("permissions"),
        )
    audit.annotate(request, context={"key_id": api_key.id}, metadata={"key_prefix": api_key.key_prefix})
    return _page(request, "api_keys", created_key=raw_key, created_key_name=api_key.name)


def _update_view(tab, *, app):
    @login_required
    @require_POST
    def view(request, key_id):
        try:
            api_key = update_key(
                Actor.of(request), key_id, app=app,
                name=None if app else request.POST.get("name", ""),
                permissions=request.POST.getlist("permissions"),
            )
        except OperationError as error:
            return _failed(request, tab, error, open_key=key_id)
        audit.annotate(request, context={"key_name": api_key.name})
        return redirect(reverse("console_settings") + f"?tab={tab}&notice=saved")
    return view


def _revoke_view(tab, *, app):
    @login_required
    @require_POST
    def view(request, key_id):
        try:
            api_key = revoke_key(request.user, key_id, app=app)
        except OperationError as error:
            return _failed(request, tab, error)
        annotate_revoked(request, api_key)
        return redirect(reverse("console_settings") + f"?tab={tab}&notice=revoked")
    return view


def annotate_revoked(request, api_key):
    audit.annotate(
        request, context={"key_name": api_key.name},
        metadata={"also_revoked": api_key.also_revoked} if api_key.also_revoked else None,
    )


update_api_key = _update_view("api_keys", app=False)
revoke_api_key = _revoke_view("api_keys", app=False)
update_app = _update_view("connected_apps", app=True)
disconnect_app = _revoke_view("connected_apps", app=True)
