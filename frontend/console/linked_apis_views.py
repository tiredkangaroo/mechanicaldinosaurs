from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from .errors import error_page
from .linked_api_context import linked_api_context, settings_tabs


@login_required
def settings_page(request):
    tabs = settings_tabs(request)
    if not tabs:
        return error_page(request, "You don't have permission to see any settings.", status=403)
    active_tab = request.GET.get("tab")
    if active_tab not in tabs:
        active_tab = tabs[0]
    return render(request, "linked_apis.html", linked_api_context(active_tab, request))


linked_apis = settings_page  # the page's old address
