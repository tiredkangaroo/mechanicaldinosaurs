"""The database pages of the admin: every table of the console, record by record.

They work on the tables as they are, without what the rest of the console does around them.
So some things are kept out of reach, for superusers too:

- What is in the audit log can't be changed.
- Secrets are never shown, and neither are hashes of them. Any field whose name sounds like
  one is hidden, so a new table is safe by default.
- Logs can't be changed either. What else is changed here is itself in the audit log, with
  the values from before and after.
- Users are changed on their own page, and keys and apps can only be deleted, because the
  rules in grants.py have to hold.
"""

import hashlib
import json
import re
from datetime import datetime

from django import forms
from django.conf import settings
from django.apps import apps
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, models, router, transaction
from django.db.models.deletion import Collector, ProtectedError, RestrictedError
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from . import audit
from .admin_filters import field_filter, hide_secrets, json_contains, keep_secrets
from .log_filters import conditions
from .ops import OperationError

PAGE_SIZE = 50
SECRET = re.compile(r"password|secret|token|hash|encrypted|credential|private|session_data")
# not secret, despite the name
NOT_SECRET = {"token_endpoint_auth_method"}
# secrets that can be set here, though never read
WRITABLE_SECRETS = {("console.machine", "secret_key")}

# saved logins, next to the address they are sent to: Settings asks for the login again when
# the address changes, so that nobody can have it sent to themselves
LOGINS = {
    "console.kubernetesclustersettings", "console.cloudflareaccountsettings", "console.emailsettings",
    "console.registrycredential",
}
LOGS = {"console.auditlog", "admin.logentry", "console.networklogentry"}
READ_ONLY = {"auth.user", "console.useraccess"} | LOGS | LOGINS
DELETE_ONLY = {
    "console.apikey", "console.oauthclient", "console.oauthtoken", "console.oauthauthorizationcode",
    "console.userinvite",
}
NOTES = {
    "console.auditlog": "The audit log can't be changed.",
    "admin.logentry": "What was done in the Django admin, which these pages replaced. It can't be changed.",
    "console.networklogentry": "The network log can't be changed. Entries are removed after 7 days.",
    "auth.user": "Users are changed on their own page.",
    "console.useraccess": "Permissions are changed on the user's own page.",
    **dict.fromkeys(LOGINS, "This is changed in Settings."),
    "console.machine": "Changing hostport needs the secret_key again, because the key is sent there.",
    "console.registrypullsecret": "The namespaces that have a copy of the registry logins. Without its record, "
    "a namespace's copy isn't updated or removed anymore.",
    "console.apikey": "Keys can't be changed here. Deleting one also deletes the keys it created.",
    "console.oauthclient": "Deleting an app also disconnects everyone who connected it.",
}
# fields that can only be changed together with another, so not in their own cell of the table
NOT_IN_CELLS = {("console.machine", "hostport")}
OTHER_TABLES = ("auth.user", "admin.logentry")


def _tables():
    """Every table by its name, such as ``console.machine``."""
    found = {model._meta.label_lower: model for model in apps.get_app_config("console").get_models()}
    found.update({name: apps.get_model(name) for name in OTHER_TABLES})
    return found


def _model(table):
    model = _tables().get(table)
    if model is None:
        raise Http404("There is no such table.")
    return model


def _is_secret(field):
    return bool(SECRET.search(field.name)) and field.name not in NOT_SECRET


def _title(model):
    name = str(model._meta.verbose_name_plural)
    for wrong, right in (("settingss", "settings"), ("entrys", "entries"), ("o auth", "oauth")):
        name = name.replace(wrong, right)
    first, _, rest = name.partition(" ")
    first = {"api": "API", "oauth": "OAuth", "vm": "VM"}.get(first, first[:1].upper() + first[1:])
    return f"{first} {rest}".strip()


def _can_change(table):
    return table not in READ_ONLY | DELETE_ONLY


def _editable(model, *, adding):
    """The names of the fields in the form."""
    names = []
    for field in model._meta.concrete_fields:
        if not field.editable or isinstance(field, models.AutoField) or (_is_secret(field) and (model._meta.label_lower, field.name) not in WRITABLE_SECRETS):
            continue
        if field.primary_key and not adding:
            continue  # changing it would make another record
        names.append(field.name)
    return names


def _can_add(model):
    """Not if it needs something that the form doesn't have."""
    if not _can_change(model._meta.label_lower):
        return False
    filled = set(_editable(model, adding=True))
    return all(
        field.name in filled or field.has_default() or field.null or field.blank or getattr(field, "auto_now", False)
        or getattr(field, "auto_now_add", False) or isinstance(field, models.AutoField)
        for field in model._meta.concrete_fields
    )


# --- showing values --------------------------------------------------------------------

def _cell(record, field):
    """How a value is shown: ``{"text", "url", "time", "muted"}``."""
    if _is_secret(field):
        return {"text": "Hidden", "muted": True}
    value = getattr(record, field.attname)
    if value is None or value == "":
        return {"text": "—", "muted": True}
    if isinstance(field, models.ForeignKey):
        related = getattr(record, field.name)
        table = field.related_model._meta.label_lower
        return {"text": str(related), "url": _record_url(table, value) if table in _tables() else ""}
    if isinstance(value, bool):
        return {"text": "Yes" if value else "No"}
    if isinstance(value, datetime):
        return {"text": f"{value:%Y-%m-%d %H:%M:%S} UTC", "time": value.isoformat()}
    if isinstance(field, models.JSONField):
        value = hide_secrets(value)
        return {"text": json.dumps(value, ensure_ascii=False, default=str), "json": json.dumps(
            value, ensure_ascii=False, indent=2, default=str)}
    if field.choices:
        return {"text": str(dict(field.flatchoices).get(value, value))}
    return {"text": str(value)}


def _record_url(table, pk):
    if table == "auth.user":
        return reverse("admin_user", args=[pk])
    return f"{reverse('admin_record', args=[table])}?{urlencode({'pk': pk})}"


def _find(model, pk):
    try:
        record = model._default_manager.filter(pk=pk).first() if pk and "\0" not in pk else None
    except (ValueError, ValidationError, OverflowError):
        record = None
    if record is None:
        raise Http404("There is no such record.")
    return record


# --- pages -----------------------------------------------------------------------------

@login_required
@require_GET
def tables(request):
    return render(request, "admin_panel/database.html", {"admin_tab": "database", "tables": sorted((
        {
            "name": name,
            "title": _title(model),
            "count": model._default_manager.count(),
            "access": "Read only" if name in READ_ONLY else "Delete only" if name in DELETE_ONLY else "",
        } for name, model in _tables().items()
    ), key=lambda table: table["title"].lower())})


def _search(records, fields, search):
    """Any text field that has it, or the record with that ID."""
    matches = models.Q()
    for field in fields:
        if _is_secret(field):
            continue
        if isinstance(field, models.JSONField):
            matches |= json_contains(field, search)
        elif isinstance(field, (models.CharField, models.TextField, models.GenericIPAddressField)):
            matches |= models.Q(**{f"{field.name}__icontains": search})
        elif field.primary_key and search.isascii() and search.isdigit() and len(search) < 19:
            matches |= models.Q(pk=int(search))
    return records.filter(matches) if matches else records.none()


def _in_cells(model):
    """The names of the fields that can be edited in the table."""
    table = model._meta.label_lower
    if not _can_change(table):
        return set()
    return {
        name for name in _editable(model, adding=False)
        if not _is_secret(model._meta.get_field(name)) and (table, name) not in NOT_IN_CELLS
    }


def _row(record, fields, in_cells):
    table = record._meta.label_lower
    cells = [{**_cell(record, field), "field": field.name, "editable": field.name in in_cells} for field in fields]
    for field, cell in zip(fields, cells):
        if field.primary_key:
            cell["url"] = _record_url(table, record.pk)
    return {"pk": record.pk, "cells": cells}


@login_required
@require_GET
def records(request, table):
    model = _model(table)
    fields = model._meta.concrete_fields
    in_cells = _in_cells(model)
    filters = {field.name: field_filter(field) for field in fields if not _is_secret(field)}
    found = model._default_manager.select_related(
        *(field.name for field in fields if isinstance(field, models.ForeignKey))
    )
    search = request.GET.get("q", "").strip().replace("\0", "")
    if search:
        found = _search(found, fields, search)
    error = ""
    try:
        found = found.filter(conditions(request.GET, {name: matches for name, (_, matches) in filters.items()}))
    except OperationError as problem:
        error = problem.message
        audit.annotate(request, error=error)
        found = found.none()
    sort = request.GET.get("sort", "")
    # sorting by a secret would tell something about it
    if sort.removeprefix("-") not in {field.name for field in fields if not _is_secret(field)}:
        sort = "-pk"
    page = Paginator(found.order_by(sort, "-pk") if sort != "-pk" else found.order_by("-pk"), PAGE_SIZE).get_page(
        request.GET.get("page"))

    def link(**changes):
        params = {
            "q": search, "filters": request.GET.get("filters", ""), "match": request.GET.get("match", ""), "sort": "" if sort == "-pk" else sort, **changes,
        }
        return f"?{urlencode({key: value for key, value in params.items() if value})}"

    return render(request, "admin_panel/table.html", {
        "admin_tab": "database",
        "table": table,
        "title": _title(model),
        "note": NOTES.get(table, ""),
        "search": search,
        "sort": sort,
        "columns": [{
            "name": field.name,
            "url": "" if _is_secret(field) else link(sort=f"-{field.name}" if sort == field.name else field.name),
            "order": {field.name: "ascending", f"-{field.name}": "descending"}.get(sort, ""),
        } for field in fields],
        "rows": [_row(record, fields, in_cells) for record in page],
        "filters": [shown for shown, _ in filters.values()],
        "narrowed": bool(search or request.GET.get("filters")),
        "error": error,
        "in_cells": bool(in_cells),
        "page": page,
        "previous_url": link(page=page.previous_page_number()) if page.has_previous() else "",
        "next_url": link(page=page.next_page_number()) if page.has_next() else "",
        "can_add": _can_add(model),
        "can_delete": table not in READ_ONLY,
    }, status=400 if error else 200)


class _JSONField(forms.JSONField):
    """Indented, to be readable, and without the secrets in it, which are kept when it is saved."""

    empty_values = [None, ""]  # [] and {} are values
    stored = None  # what is in the database

    def prepare_value(self, value):
        if value is None or isinstance(value, str):
            return super().prepare_value(value)
        return json.dumps(hide_secrets(value), ensure_ascii=False, indent=2)

    def clean(self, value):
        return keep_secrets(super().clean(value), self.stored)

    def has_changed(self, initial, data):
        try:
            return self.clean(data) != self.stored
        except ValidationError:
            return True


def _form_field(field, **kwargs):
    """The form's input for a database field."""
    if _is_secret(field):
        # shown empty, and only changed when something is typed
        return forms.CharField(
            required=False, label=field.name, max_length=field.max_length, strip=False,
            widget=forms.PasswordInput(attrs={"autocomplete": "new-password", "placeholder": "Leave blank to keep it"}),
        )
    if isinstance(field, models.JSONField):
        kwargs["form_class"] = _JSONField
    form_field = field.formfield(**kwargs)
    if form_field is None:
        return None
    form_field.label = field.name
    if isinstance(field, models.JSONField):
        form_field.widget = forms.Textarea(attrs={"rows": 12, "spellcheck": "false", "class": "admin-json"})
    elif isinstance(field, models.DateTimeField):
        form_field.widget = forms.DateTimeInput(format="%Y-%m-%d %H:%M:%S", attrs={"placeholder": "2026-12-31 18:00:00"})
        form_field.help_text = "In UTC"
    elif isinstance(form_field.widget, forms.Textarea):
        form_field.widget.attrs["rows"] = 5
    return form_field


def _form(model, *, adding, data=None, instance=None, only=None):
    names = _editable(model, adding=adding) if only is None else [only]
    form_class = forms.modelform_factory(model, fields=names, formfield_callback=_form_field)
    initial = {
        field.name: "" for field in model._meta.concrete_fields if field.name in names and _is_secret(field)
    }
    form = form_class(data, instance=instance, initial=initial)
    for name, form_field in form.fields.items():
        if isinstance(form_field, _JSONField) and instance is not None:
            form_field.stored = getattr(instance, name)
    for name in initial:
        form.fields[name].required = adding
        if adding:
            form.fields[name].widget.attrs["placeholder"] = ""
    return form


def _check(form, table, *, adding):
    """Whether it can be saved, by the rules of the table too."""
    if not form.is_valid():
        return False
    if table == "console.machine" and not adding and "hostport" in form.changed_data and not form.cleaned_data["secret_key"]:
        form.add_error("secret_key", "Enter the key again to change the address it is sent to.")
    if table == "console.automation":
        # the console's pages don't open without it
        automation, expected = form.cleaned_data["json_data"], form.instance.automation_id
        if not isinstance(automation, dict) or automation.get("id") != expected:
            form.add_error("json_data", f'It must be an object with "id": "{expected}".')
    return form.is_valid()


def _json_changes(before, after, path=""):
    """Where two values differ, without the values: they can have anything in them."""
    if isinstance(before, dict) and isinstance(after, dict):
        keys = [*before, *(key for key in after if key not in before)]
        pairs = [(f"{path}.{key}" if path else str(key), before.get(key), after.get(key)) for key in keys]
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        pairs = [(f"{path}[{at}]", *pair) for at, pair in enumerate(zip(before, after))]
    else:
        return [] if before == after else [path or "everything"]
    return [change for name, old, new in pairs if old != new for change in _json_changes(old, new, name)]


def _shorten(value):
    text = value if value is None or isinstance(value, (bool, int, float)) else str(value)
    return f"{text[:499]}…" if isinstance(text, str) and len(text) > 500 else text


def _changes(form, model):
    """For the audit log: each changed field from what to what."""
    changes = {}
    for name in form.changed_data:
        field = model._meta.get_field(name)
        before, after = form.initial.get(name), field.value_from_object(form.instance)
        if _is_secret(field):
            changes[name] = "changed"
        elif isinstance(field, models.JSONField):
            places = _json_changes(before, after)
            changes[name] = {"changed": places[:20], **({"more": len(places) - 20} if len(places) > 20 else {})}
        else:
            changes[name] = {"from": _shorten(before), "to": _shorten(after)}
    return changes


def _save(form, model, *, adding):
    record = form.instance
    if adding:
        record.save(force_insert=True)
        return
    # Only what was changed: the engine and others write to these tables too.
    changed = [
        name for name in form.changed_data
        if not (_is_secret(model._meta.get_field(name)) and not form.cleaned_data[name])
    ]
    if changed:
        changed += [field.name for field in model._meta.concrete_fields if getattr(field, "auto_now", False)]
        record.save(update_fields=set(changed))


@login_required
@sensitive_post_parameters()
@require_http_methods(["GET", "HEAD", "POST"])
def record(request, table):
    """One record: shown, and changed or added where the table allows it."""
    model = _model(table)
    pk = request.GET.get("pk")
    adding = pk is None
    if adding and not _can_add(model):
        raise Http404("Records can't be added to this table.")
    found = None if adding else _find(model, pk)
    if table == "auth.user":
        return redirect("admin_user", found.pk)
    changeable = _can_change(table)
    name = "a new record" if adding else str(found)
    audit.annotate(request, context={"record": name, "pk": pk or "new"})

    form, status = None, 200
    if request.method == "POST":
        if not changeable:
            audit.annotate(request, error="This table can't be changed.")
            messages.error(request, "This table can't be changed.")
            return redirect(_record_url(table, pk))
        form = _form(model, adding=adding, data=request.POST, instance=found)
        if _check(form, table, adding=adding):
            try:
                with transaction.atomic():
                    _save(form, model, adding=adding)
            except IntegrityError:
                form.add_error(None, "The database refused this, because it conflicts with another record.")
        if form.is_valid():
            saved = form.instance
            audit.annotate(
                request, metadata={"fields": form.changed_data, **({} if adding else {"changes": _changes(form, model)})}, context={"record": str(saved), "pk": saved.pk},
                **({"action": "database.record_added", "description": f"Added a record of {table}: {saved}"} if adding else {}),
            )
            messages.success(request, "Added." if adding else "Saved.")
            return redirect(_record_url(table, saved.pk))
        status = 400
        audit.annotate(request, error="The form had errors.", metadata={"fields": sorted(form.errors)})
    elif changeable:
        form = _form(model, adding=adding, instance=found)

    # after a refused change, found has the new values
    shown = None if adding else _find(model, pk)
    in_form = set(form.fields) if form else set()
    return render(request, "admin_panel/record.html", {
        "admin_tab": "database",
        "table": table,
        "title": _title(model),
        "name": "New record" if adding else str(shown),
        "note": NOTES.get(table, ""),
        "form": form,
        "values": [] if adding else [
            (field.name, _cell(shown, field)) for field in model._meta.concrete_fields if field.name not in in_form
        ],
        "delete_url": "" if adding or table in READ_ONLY
        else f"{reverse('admin_delete', args=[table])}?{urlencode({'pk': pk})}",
    }, status=status)


def _version(record, field):
    """Tells whether a value was changed since; not the value, which can have a secret in it."""
    value = json.dumps(field.value_from_object(record), default=str, sort_keys=True)
    return hashlib.sha256(f"{settings.SECRET_KEY}:{value}".encode()).hexdigest()[:24]


def _cell_form(model, field, record, data=None):
    form = _form(model, adding=False, data=data, instance=record, only=field.name)
    widget = {"aria-label": field.name}
    if isinstance(field, models.BooleanField) and not field.null:
        form.fields[field.name].widget = forms.Select(choices=[("True", "Yes"), ("False", "No")])
    elif isinstance(field, models.DateTimeField):
        # the browser shows it in its own time zone
        value = getattr(record, field.name)
        widget["data-time"] = value.isoformat() if value else ""
    form.fields[field.name].widget.attrs.update(widget)
    return form


@login_required
@never_cache
@sensitive_post_parameters()
@require_http_methods(["GET", "HEAD", "POST"])
def cell(request, table):
    """One value of the table: what it is edited with, and saving it."""
    model = _model(table)
    data = request.POST if request.method == "POST" else request.GET
    name, pk = data.get("field", ""), data.get("pk", "")
    audit.annotate(request, context={"record": pk[:200] or "none", "pk": pk[:200] or "none"})

    def refuse(message, status):
        audit.annotate(request, error=message, metadata={"fields": [name[:100]]})
        return JsonResponse({"error": message}, status=status)

    if name not in _in_cells(model):
        return refuse("This can't be changed in the table.", 403)
    field = model._meta.get_field(name)
    try:
        found = _find(model, pk)
    except Http404:
        return refuse("This record was deleted.", 404)
    if request.method != "POST":
        request.audit_skip = True  # the table, which shows the same, is what's in the audit log
        return JsonResponse({"input": str(_cell_form(model, field, found)[name]), "version": _version(found, field)})

    try:
        with transaction.atomic():
            found = model._default_manager.select_for_update().filter(pk=found.pk).first()
            if found is None:
                return refuse("This record was deleted.", 404)
            audit.annotate(request, context={"record": str(found), "pk": found.pk})
            if data.get("version") != _version(found, field):
                return refuse("Something else changed this in the meantime. Press Escape and open it again.", 409)
            form = _cell_form(model, field, found, data)
            if not _check(form, table, adding=False):
                return refuse(" ".join(message for messages_ in form.errors.values() for message in messages_), 400)
            _save(form, model, adding=False)
    except IntegrityError:
        return refuse("The database refused this, because it conflicts with another record.", 400)
    if form.has_changed():
        audit.annotate(request, metadata={"fields": form.changed_data, "changes": _changes(form, model)})
    else:
        request.audit_skip = True
    # the others too: some change by themselves
    row = _row(_find(model, pk), model._meta.concrete_fields, _in_cells(model))
    return JsonResponse({"cells": {
        cell["field"]: render_to_string("admin_panel/cell.html", {"cell": cell}) for cell in row["cells"]
    }})


def _also_deleted(model, chosen):
    """What goes with these records: ``[(table, count), …]``."""
    collector = Collector(using=router.db_for_write(model), origin=chosen)
    collector.collect(chosen)
    counts = {}
    for related, instances in collector.data.items():
        counts[related] = counts.get(related, 0) + len(instances)
    for queryset in collector.fast_deletes:
        counts[queryset.model] = counts.get(queryset.model, 0) + queryset.count()
    counts[model] = counts.get(model, 0) - len(chosen)
    return [(_title(related), count) for related, count in counts.items() if count > 0]


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def delete(request, table):
    """Says what would be deleted, and then does."""
    model = _model(table)
    audit.annotate(request, context={"record": "none"})
    if table in READ_ONLY:
        raise Http404("Records of this table can't be deleted.")
    data = request.POST if request.method == "POST" else request.GET
    pks = data.getlist("pk")[:PAGE_SIZE]
    try:
        chosen = list(model._default_manager.filter(pk__in=pks)) if not any("\0" in pk for pk in pks) else []
    except (ValueError, ValidationError, OverflowError):
        chosen = []
    if not chosen:
        messages.error(request, "Select records to delete first.")
        return redirect("admin_table", table)
    try:
        also = _also_deleted(model, chosen)
    except (ProtectedError, RestrictedError):
        messages.error(request, "Other records need these, so they can't be deleted.")
        return redirect("admin_table", table)
    if request.method == "POST":
        names = ", ".join(str(record) for record in chosen[:10])
        audit.annotate(
            request, context={"record": names + (f" and {len(chosen) - 10} more" if len(chosen) > 10 else "")},
            metadata={"ids": [str(record.pk) for record in chosen], "also_deleted": dict(also)},
        )
        model._default_manager.filter(pk__in=[record.pk for record in chosen]).delete()
        messages.success(request, f"Deleted {len(chosen)} record{'' if len(chosen) == 1 else 's'}.")
        return redirect("admin_table", table)
    return render(request, "admin_panel/delete.html", {
        "admin_tab": "database", "table": table, "title": _title(model),
        "records": [(record.pk, str(record)) for record in chosen], "also": also,
    })
