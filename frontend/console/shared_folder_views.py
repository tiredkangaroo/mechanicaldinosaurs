"""Shared folders: files that the console and a VM both see.

A VM's folder is kept by the daemon of the machine it runs on; the console only
passes requests on and stores nothing. The same handlers serve the VM page (signed-in
users) and the v1 API (API keys).
"""

import uuid

from django.http import StreamingHttpResponse
from django.utils.http import content_disposition_header

from . import audit
from .api.base import APIError, body_fields, respond, ui_endpoint
from .machine_views import get_machine
from .ops import OperationError, daemon_request

FOLDER_PATH = "/api/vms/shared-folder"
FILES_PATH = FOLDER_PATH + "/files"
CONTENT_PATH = FOLDER_PATH + "/content"

GIB = 1024 ** 3
READ_SIZE = 256 * 1024
# (connect, between reads): the daemon answers an upload only after writing it to disk
TRANSFER_TIMEOUT = (2, 60)


# --- shared operations --------------------------------------------------------------

def _checked(response, feature):
    if response.status_code < 400:
        return response
    try:
        body = response.json()
    except ValueError:
        body = {}
    response.close()
    body = body if isinstance(body, dict) else {}
    message = body.get("error")
    if response.status_code == 404 and not message:
        # The daemon has no such route.
        raise OperationError(
            f"This machine's daemon is too old for {feature}. Update it to the latest release.", status=502,
        )
    if response.status_code == 401:
        raise OperationError("The daemon refused the console's secret key.", status=502)
    message = message or f"the daemon answered with status {response.status_code}"
    raise OperationError(message[:1].upper() + message[1:], status=response.status_code)


def daemon_call(machine, method, path, *, feature="shared folders", **kwargs):
    try:
        response = daemon_request(machine, method, path, **kwargs)
    except Exception as error:
        raise OperationError(f"Could not reach the machine's daemon: {error}", status=503)
    return _checked(response, feature)


def daemon_json(*args, **kwargs):
    try:
        return daemon_call(*args, **kwargs).json()
    except ValueError:
        raise OperationError("The daemon sent an unexpected response.", status=502)


def get_shared_folder(machine, vm_name):
    return daemon_json(machine, "GET", FOLDER_PATH, params={"name": vm_name})


def set_shared_folder(machine, vm_name, max_gib):
    if isinstance(max_gib, bool) or not isinstance(max_gib, int):
        raise OperationError("max_gib must be a whole number.")
    return daemon_json(machine, "POST", FOLDER_PATH, json={"name": vm_name, "max_gib": max_gib})


def upload_chunk(machine, vm_name, file_path, body, *, upload_id, offset, total):
    return daemon_json(
        machine, "PUT", CONTENT_PATH, data=body, timeout=TRANSFER_TIMEOUT,
        params={"name": vm_name, "path": file_path, "upload_id": upload_id, "offset": offset, "total": total},
    )


# --- handlers (request.api_data holds the JSON body) -----------------------------------

def _path(value, field="path"):
    if not isinstance(value, str) or not value.strip("/"):
        raise APIError(f"{field} must be the path of a file or folder in the shared folder.")
    return value


def _audit_path(request, file_path, **metadata):
    audit.annotate(request, context={"file_path": file_path}, metadata={"file_path": file_path[:500], **metadata})


def _folder(request, folder):
    api_key = getattr(request, "api_key", None)
    if api_key is not None and "vms:write" not in api_key.permissions:
        # The mount address lets whoever has it change files.
        folder = {k: v for k, v in folder.items() if k != "mount"}
    return respond(folder)


def folder_get(request, machine_name, vm_name):
    return _folder(request, get_shared_folder(get_machine(machine_name), vm_name))


def folder_set(request, machine_name, vm_name):
    data = body_fields(request.api_data, ("max_gib",), required=("max_gib",))
    return _folder(request, set_shared_folder(get_machine(machine_name), vm_name, data["max_gib"]))


def folder_delete(request, machine_name, vm_name):
    # deleting many files can take a while
    daemon_call(get_machine(machine_name), "POST", FOLDER_PATH + "/delete", json={"name": vm_name}, timeout=TRANSFER_TIMEOUT)
    return respond(status=204)


def files_list(request, machine_name, vm_name):
    directory = request.GET.get("path", "")
    audit.annotate(request, metadata={"file_path": directory[:500]} if directory else None)
    files = daemon_json(get_machine(machine_name), "GET", FILES_PATH, params={"name": vm_name, "path": directory})
    return respond({"path": directory.strip("/"), "files": files})


def files_create(request, machine_name, vm_name):
    """Create a folder, or a small text file."""
    data = body_fields(request.api_data, ("path", "type", "content"), required=("path", "type"))
    file_path = _path(data["path"])
    _audit_path(request, file_path)
    machine = get_machine(machine_name)
    if data["type"] == "directory":
        if "content" in data:
            raise APIError("Only files have content.")
        daemon_call(machine, "POST", FILES_PATH + "/mkdir", json={"name": vm_name, "path": file_path})
    elif data["type"] == "file":
        content = data.get("content", "")
        if not isinstance(content, str):
            raise APIError("content must be a string.")
        body = content.encode()
        upload_chunk(machine, vm_name, file_path, body, upload_id=str(uuid.uuid4()), offset=0, total=len(body))
    else:
        raise APIError('type must be "file" or "directory".')
    return respond({"path": file_path.strip("/"), "type": data["type"]}, status=201)


def files_move(request, machine_name, vm_name):
    data = body_fields(request.api_data, ("path", "new_path"), required=("path", "new_path"))
    file_path, new_path = _path(data["path"]), _path(data["new_path"], "new_path")
    _audit_path(request, file_path, new_path=new_path[:500])
    audit.annotate(request, context={"new_path": new_path})
    daemon_call(
        get_machine(machine_name), "POST", FILES_PATH + "/move",
        json={"name": vm_name, "path": file_path, "new_path": new_path},
    )
    return respond({"path": new_path.strip("/")})


def files_delete(request, machine_name, vm_name):
    data = body_fields(request.api_data, ("path",), required=("path",))
    file_path = _path(data["path"])
    _audit_path(request, file_path)
    daemon_call(
        get_machine(machine_name), "POST", FILES_PATH + "/delete",
        json={"name": vm_name, "path": file_path}, timeout=TRANSFER_TIMEOUT,
    )
    return respond(status=204)


def content_get(request, machine_name, vm_name):
    file_path = _path(request.GET.get("path", ""))
    _audit_path(request, file_path)
    headers = {"Range": request.headers["Range"]} if "Range" in request.headers else None
    upstream = daemon_call(
        get_machine(machine_name), "GET", CONTENT_PATH, params={"name": vm_name, "path": file_path},
        headers=headers, stream=True, timeout=TRANSFER_TIMEOUT,
    )
    response = StreamingHttpResponse(
        upstream.iter_content(READ_SIZE), status=upstream.status_code, content_type="application/octet-stream",
    )
    response._resource_closers.append(upstream.close)
    for header in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified"):
        if header in upstream.headers:
            response[header] = upstream.headers[header]
    # A VM can put anything in its folder. Browsers must save it, never show it as a
    # page of the console.
    response["Content-Disposition"] = content_disposition_header(True, file_path.rstrip("/").rpartition("/")[2])
    response["Content-Security-Policy"] = "sandbox; default-src 'none'"
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


def whole_number(request, name, default):
    try:
        value = int(request.GET.get(name, default))
    except ValueError:
        value = -1
    if value < 0:
        raise APIError(f"{name} must be a whole number.")
    return value


def upload_body(request):
    """The raw request body, to pass on without holding it in memory, and its length."""
    if "Transfer-Encoding" in request.headers:
        raise APIError("Send a Content-Length header instead of a chunked body.", status=411)
    length = int(request.META.get("CONTENT_LENGTH") or 0)
    # an empty generator would be sent without a body length, so use bytes for that
    return (iter(lambda: request.read(READ_SIZE), b"") if length else b""), length


def content_put(request, machine_name, vm_name):
    """Write a file from the raw request body, whole or in parts.

    Parts keep requests short and small enough for proxies in front of the console;
    all parts of a file share an ``upload_id`` and are sent in order.
    """
    file_path = _path(request.GET.get("path", ""))
    _audit_path(request, file_path)
    body, length = upload_body(request)
    upload_id = request.GET.get("upload_id")
    if upload_id:
        offset = whole_number(request, "offset", "")
        total = whole_number(request, "total", "")
    else:
        if "offset" in request.GET or "total" in request.GET:
            raise APIError("offset and total need an upload_id.")
        upload_id, offset, total = str(uuid.uuid4()), 0, length

    result = upload_chunk(
        get_machine(machine_name), vm_name, file_path, body, upload_id=upload_id, offset=offset, total=total,
    )
    if not result.get("complete"):
        if length + offset > result.get("received", 0):
            raise APIError("The upload was cut short. Send this part again.")
        request.audit_skip = True  # one audit entry per file, when it is complete
    else:
        audit.annotate(request, metadata={"size": total})
    return respond(result)


content_put.raw_body = True

vm_shared_folder = ui_endpoint(GET=folder_get, PUT=folder_set, DELETE=folder_delete)
vm_shared_files = ui_endpoint(GET=files_list, POST=files_create, PATCH=files_move, DELETE=files_delete)
vm_shared_content = ui_endpoint(GET=content_get, PUT=content_put)
