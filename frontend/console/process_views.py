"""What runs on a machine. The daemon measures it (daemon/processes); nothing is stored.

Takes the permission to change machines, like services: command lines often have secrets
in them.
"""

from django.views.decorators.cache import never_cache

from .api.base import respond, ui_endpoint
from .machine_views import get_machine
from .shared_folder_views import daemon_json


def processes_list(request, machine_name):
    if request.GET.get("refresh") == "1":
        request.audit_skip = True  # the page asks again every few seconds
    return respond(daemon_json(
        get_machine(machine_name), "GET", "/api/processes/list", feature="showing processes",
    ))


processes_data = never_cache(ui_endpoint(GET=processes_list))
