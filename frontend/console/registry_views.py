"""Registry logins in the settings: saving, testing and removing them."""

import requests
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from . import audit
from .api.base import body_fields, respond, ui_endpoint
from .credential_crypto import CredentialEncryptionError, encrypt_credentials
from .image_inspect import REGISTRY, REPOSITORY, ImageUnavailable, check_login, parse_reference
from .linked_api_context import linked_api_context
from .models import RegistryCredential
from .ops import NotFound, OperationError
from .pull_secrets import update_pull_secrets
from .registry_credentials import DOCKER_HUB, password_of, registry_name

FIELDS = ("name", "registry", "path", "username")


def _text(data, key):
    value = data.get(key)
    return "" if value is None else str(value).strip()


def find_registry_login(registry_id):
    login = RegistryCredential.objects.filter(pk=registry_id).first()
    if login is None:
        raise NotFound("Registry login not found.")
    return login


def registry_summary(login):
    """Without the password."""
    error = ""
    try:
        password_of(login)
    except CredentialEncryptionError as problem:
        error = str(problem)
    return {"id": login.pk, **{field: getattr(login, field) for field in FIELDS},
            "updated_at": login.updated_at, "error": error}


def registry_summaries():
    return [registry_summary(login) for login in RegistryCredential.objects.all()]


def _read(data, login=None):
    """Check what was entered. Fields that aren't there are left as they are in ``login``.

    Returns the values and the password, which is the saved one if none was entered. That
    only works for the same registry and username: else someone could have a password they
    can't see sent to a server of theirs.
    """
    values = {
        field: _text(data, field) if field in data or login is None else getattr(login, field) for field in FIELDS
    }
    address = values["registry"].removeprefix("https://").strip("/")
    host, _, below = address.partition("/")
    host = registry_name(host)
    path = "/".join(part for part in (below, values["path"].strip("/")) if part).lower()
    if not REGISTRY.fullmatch(host) or not ("." in host or ":" in host or host == "localhost"):
        raise OperationError("Enter the registry's address as in image names, such as ghcr.io.")
    if path and host == DOCKER_HUB:
        raise OperationError("Docker Hub can only have one login, without a path.")
    if path and not REPOSITORY.fullmatch(path):
        raise OperationError("Enter a valid path, such as my-org or my-org/my-app.")
    if not values["username"] or ":" in values["username"]:
        raise OperationError("Enter a username without a colon.")
    values.update(registry=host, path=path)
    if not values["name"] or (login and values["name"] == login.scope):  # not chosen by anyone
        values["name"] = f"{host}/{path}" if path else host
    for field in FIELDS:
        if len(values[field]) > RegistryCredential._meta.get_field(field).max_length:
            raise OperationError(f"The {field} is too long.")

    password = _text(data, "password")
    if not password:
        if login is None:
            raise OperationError("Enter a password or access token.")
        if (host, values["username"]) != (login.registry, login.username):
            raise OperationError("Enter the password again to change the registry or username.")
        try:
            password = password_of(login)
        except CredentialEncryptionError as error:
            raise OperationError(str(error), status=409)
    return values, password


def _save(login, data):
    values, password = _read(data, login if login.pk else None)
    taken = RegistryCredential.objects.filter(registry=values["registry"], path=values["path"]).exclude(pk=login.pk)
    if taken.exists():
        raise OperationError("There already is a login for this registry and path.", status=409)
    try:
        login.encrypted_credentials = encrypt_credentials({"password": password})
    except CredentialEncryptionError as error:
        raise OperationError(str(error), status=409)
    for field, value in values.items():
        setattr(login, field, value)
    login.save()
    return login, update_pull_secrets()


def create_registry_login(data):
    """Returns the login, and a warning if it's saved but Kubernetes doesn't have it yet."""
    return _save(RegistryCredential(), data)


def update_registry_login(registry_id, data):
    return _save(find_registry_login(registry_id), data)


def delete_registry_login(registry_id):
    """Returns a warning if Kubernetes still has it, or ""."""
    find_registry_login(registry_id).delete()
    return update_pull_secrets()


def test_registry_login(data):
    """Try a login as entered, or a saved one (``registry_id``). Returns what worked."""
    login = None
    if data.get("registry_id") not in (None, ""):
        try:
            login = find_registry_login(int(data["registry_id"]))
        except (TypeError, ValueError):
            raise OperationError("registry_id must be a number.")
    values, password = _read(data, login)
    registry, path, image = values["registry"], values["path"], _text(data, "image")
    try:
        host = "registry-1.docker.io" if registry == DOCKER_HUB else registry
        if image:
            image_host, repository, _ = parse_reference(image)
            if image_host != host or (path and not f"{repository}/".startswith(f"{path}/")):
                raise OperationError(f"This login isn't used for {image}, only for images from {registry}"
                                     f"{'/' + path if path else ''}.")
        checked = check_login(host, values["username"], password, image)
    except ImageUnavailable as error:
        raise OperationError(str(error), status=502)
    except (requests.RequestException, OSError) as error:
        raise OperationError(f"{registry} couldn't be reached ({type(error).__name__}).", status=502)
    if not checked:
        return (f"{image} can be read, but the registry didn't ask for a login." if image else
                f"{registry} answered without asking for a login. Test it with a private image.")
    return f"The login works, and can read {image}." if image else f"{registry} accepted the login."


test_registry_login.__test__ = False  # not a test


def annotate_registry(request, login):
    audit.annotate(request, context={"registry_name": login.name, "registry_id": login.pk})


# --- UI views ---------------------------------------------------------------

def _page(request, status=200, **extra):
    return render(request, "linked_apis.html", linked_api_context("registries", request, **extra), status=status)


@login_required
@require_GET
def registries(request):
    return _page(request)


def _change(operation, notice):
    @login_required
    @require_POST
    def view(request, registry_id=None):
        audit.annotate(request, context={"registry_name": request.POST.get("name") or request.POST.get("registry", "")})
        try:
            if registry_id is not None:
                annotate_registry(request, find_registry_login(registry_id))
            warning = operation(request, registry_id)
        except OperationError as error:
            audit.annotate(request, error=error.message)
            entered = {field: request.POST.get(field, "") for field in FIELDS}
            return _page(request, status=error.status, registries_error=error.message, open_registry=registry_id,
                         new_registry={} if registry_id else entered)
        messages.success(request, notice)
        if warning:
            messages.warning(request, warning)
        return redirect("registries")
    return view


def _create(request, _):
    login, warning = create_registry_login(request.POST)
    annotate_registry(request, login)
    return warning


create_registry = _change(_create, "Login saved. Deployments that couldn't pull their image can now be restarted.")
update_registry = _change(lambda request, registry_id: update_registry_login(registry_id, request.POST)[1], "Login saved.")
delete_registry = _change(lambda request, registry_id: delete_registry_login(registry_id), "Login deleted.")


def _test(request):
    data = body_fields(request.api_data, (*FIELDS, "password", "registry_id", "image"))
    return respond({"message": test_registry_login(data)})


test_registry = ui_endpoint(POST=_test)
