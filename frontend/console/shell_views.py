import uuid

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from . import audit
from .machine_views import get_machine
from .models import ProxySession
from .ops import OperationError
from .vm_views import close_session


def shell_proxy_url(machine):
    return f"http://{machine.hostport}/api/shell"


def create_shell_session(machine):
    """Create a proxy session for the machine's shell, to be claimed via the proxy."""
    if not settings.PROXY_HOSTPORT:
        raise OperationError(
            "the proxy isn't enabled in the console - shell connection cannot be made",
            status=503,
        )
    return ProxySession.objects.create(
        proxy_url=shell_proxy_url(machine),
        machine=machine,
        session_id=str(uuid.uuid4()),
        initial_req_is_http=True,
    )


@login_required
def shell(request, machine_name):
    try:
        session = create_shell_session(get_machine(machine_name))
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return HttpResponse(error.message, status=error.status)
    audit.annotate(request, metadata={"session_id": session.session_id})
    return render(request, 'shell.html', {
        "proxy_hostport": settings.PROXY_HOSTPORT,
    })


@login_required
@require_POST
def kill_shell_session(request, machine_name, session_id):
    try:
        machine = get_machine(machine_name)
        close_session(machine, session_id, proxy_url=shell_proxy_url(machine))
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return HttpResponse(error.message, status=error.status)
    return redirect('machine_detail', machine_name=machine_name)
