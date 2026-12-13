from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from .linked_api_context import linked_api_context


@login_required
def settings_page(request):
    active_tab = request.GET.get("tab", "kubernetes")
    if active_tab not in {"kubernetes", "cloudflare", "email", "api_keys", "connected_apps"}:
        active_tab = "kubernetes"
    return render(
        request,
        "linked_apis.html",
        linked_api_context(active_tab, user=request.user),
    )


@login_required
def linked_apis(request):
    active_tab = request.GET.get("tab", "kubernetes")
    if active_tab not in {"kubernetes", "cloudflare", "email", "api_keys", "connected_apps"}:
        active_tab = "kubernetes"
    return render(
        request,
        "linked_apis.html",
        linked_api_context(active_tab, user=request.user),
    )
