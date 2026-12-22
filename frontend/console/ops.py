"""Shared helpers for operations used by both the web UI and the JSON API."""

import requests
from django.conf import settings


class OperationError(Exception):
    """A user-facing failure with an HTTP status code."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = str(message)
        self.status = status


class NotFound(OperationError):
    def __init__(self, message="Not found."):
        super().__init__(message, status=404)


_DEFAULT = object()


def daemon_request(machine, method, path, *, json=None, params=None, timeout=_DEFAULT,
                   headers=None, **kwargs):
    """Call a machine daemon's API with its bearer secret.

    ``timeout=None`` waits indefinitely (VM creation and deletion can be slow).
    ``data`` and ``stream`` are passed to requests, for sending and receiving files.
    """
    return requests.request(
        method,
        f"http://{machine.hostport}{path}",
        headers={**(headers or {}), "Authorization": f"Bearer {machine.secret_key}"},
        json=json,
        params=params,
        timeout=settings.DEFAULT_TIMEOUT if timeout is _DEFAULT else timeout,
        **kwargs,
    )
