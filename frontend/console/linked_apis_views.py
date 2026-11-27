from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import render

from .linked_api_context import linked_api_context


@staff_member_required
def linked_apis(request):
    active_tab = request.GET.get("tab", "kubernetes")
    if active_tab not in {"kubernetes", "cloudflare"}:
        active_tab = "kubernetes"
    return render(request, "linked_apis.html", linked_api_context(active_tab))
