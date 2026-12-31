import uuid

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import audit
from .access import redirect_if_allowed
from .machine_views import get_machine
from .models import ProxySession
from .ops import OperationError
from .vm_views import close_session, proxy_websocket_url


def shell_proxy_url(machine):
    return f"http://{machine.hostport}/api/shell"


def create_shell_session(machine):
    """Create a proxy session for the machine's shell, to be claimed via the proxy.

    The returned session carries `claim_token`, a one-time secret that only this
    caller sees. The proxy hands the shell only to a client that presents it (as
    `?token=` on the WebSocket URL) within PROXY_SESSION_CLAIM_SECONDS.
    """
    if not settings.PROXY_HOSTPORT:
        raise OperationError(
            "the proxy isn't enabled in the console - shell connection cannot be made",
            status=503,
        )
    ProxySession.delete_expired_unclaimed()
    token, token_hash = ProxySession.new_claim_token()
    session = ProxySession.objects.create(
        proxy_url=shell_proxy_url(machine),
        machine=machine,
        session_id=str(uuid.uuid4()),
        initial_req_is_http=True,
        claim_token_hash=token_hash,
    )
    session.claim_token = token
    return session


def shell_websocket_url(session):
    return proxy_websocket_url(session)


@never_cache  # the page holds a one-time claim token
@login_required
def shell(request, machine_name):
    try:
        session = create_shell_session(get_machine(machine_name))
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return HttpResponse(error.message, status=error.status)
    audit.annotate(request, metadata={"session_id": session.session_id})
    return render(request, 'shell.html', {
        "websocket_url": shell_websocket_url(session),
    })


@login_required
@require_POST
def kill_shell_session(request, machine_name, session_id):
    try:
        machine = get_machine(machine_name)
        close_session(machine, session_id, proxy_urls=(shell_proxy_url(machine),))
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return HttpResponse(error.message, status=error.status)
    return redirect_if_allowed(request, 'machine_detail', machine_name=machine_name)
