"""What the database tables can be filtered by: every field, in the ways that suit its type.

Secrets can't be: what a filter finds would tell something about them.
"""

import json
import math
import re
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q, TextField, Value
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import IContains
from django.utils import timezone

from .log_filters import moment, option
from .ops import OperationError

MAX_OPTIONS = 200
UNITS = {"h": timedelta(hours=1), "d": timedelta(days=1), "w": timedelta(weeks=1), "m": timedelta(days=30)}
AMOUNT = re.compile(r"([1-9][0-9]{0,3})([hdwm])", re.ASCII)


# keys with secrets inside JSON: an automation's webhook has the hash of its token, or the
# token itself if it is an old one
JSON_SECRETS = {"token", "token_hash"}
WITH_JSON_SECRETS = {("console.automation", "json_data")}
HIDDEN = "(hidden)"


def hide_secrets(value):
    if isinstance(value, dict):
        return {
            key: HIDDEN if key in JSON_SECRETS and inner else hide_secrets(inner) for key, inner in value.items()
        }
    return [hide_secrets(inner) for inner in value] if isinstance(value, list) else value


def keep_secrets(value, stored):
    """What was edited, with what was hidden put back where it was."""
    if isinstance(value, dict):
        old = stored if isinstance(stored, dict) else {}
        kept = {}
        for key, inner in value.items():
            if key in JSON_SECRETS and inner == HIDDEN:
                if not old.get(key):
                    raise ValidationError(f"There is no hidden {key} here to keep.")
                inner = old[key]
            else:
                inner = keep_secrets(inner, old.get(key))
            kept[key] = inner
        return kept
    if isinstance(value, list):
        old = stored if isinstance(stored, list) else []
        return [keep_secrets(inner, old[at] if at < len(old) else None) for at, inner in enumerate(value)]
    return value


def json_contains(field, text):
    """In the JSON as it is written; the databases' own lookups compare whole values."""
    name = field.name
    if (field.model._meta.label_lower, name) in WITH_JSON_SECRETS:
        # looked through here, as finding a part of a secret would give it away; there are few of these
        return Q(pk__in=[
            pk for pk, value in field.model._default_manager.values_list("pk", name)
            if text.lower() in json.dumps(hide_secrets(value), ensure_ascii=False).lower()
        ])
    return Q(IContains(Coalesce(Cast(F(name), TextField()), Value(""), output_field=TextField()), Value(text)))


def _span(value):
    amount = AMOUNT.fullmatch(value)
    if amount is None:
        raise OperationError(f"{value} is not a length of time.")
    return int(amount[1]) * UNITS[amount[2]]


def _last(name):
    def match(value):
        now = timezone.now()
        return Q(**{f"{name}__gte": now - _span(value), f"{name}__lte": now})
    return match


def _next(name):
    def match(value):
        now = timezone.now()
        return Q(**{f"{name}__gte": now, f"{name}__lte": now + _span(value)})
    return match


def _value(field, value):
    """As the field's type; databases don't all refuse what isn't."""
    try:
        parsed = field.to_python(value)
        field.run_validators(parsed)
    except ValidationError:
        raise OperationError(f"{value} is not a value of {field.name}.") from None
    if isinstance(parsed, float) and not math.isfinite(parsed):
        raise OperationError(f"{value} is not a number.")
    return parsed


def _lookup(name, lookup, field=None):
    return lambda value: Q(**{f"{name}__{lookup}": value if field is None else _value(field, value)})


def _options(field):
    """What to pick from, or None if there is too much of it."""
    if isinstance(field, models.BooleanField):
        return [option("True", "Yes"), option("False", "No")]
    if field.choices:
        return [option(str(value), str(label)) for value, label in field.flatchoices]
    if isinstance(field, models.ForeignKey):
        related = list(field.related_model._default_manager.order_by("pk")[:MAX_OPTIONS + 1])
        if len(related) <= MAX_OPTIONS:
            return [option(str(record.pk), str(record)) for record in related]
    return None


def field_filter(field):
    """How the filter builder shows the field, and what its values match (see log_filters.py)."""
    name = field.name
    shown = {"name": name, "label": name, "empty": field.null}
    matches = {"empty": lambda value: Q(**{f"{name}__isnull": True})}
    options = _options(field)
    target = field.target_field if isinstance(field, models.ForeignKey) else field
    if options is not None:
        shown.update(type="yesno" if isinstance(field, models.BooleanField) else "choice", options=options)
        matches["exact"] = _lookup(name, "exact", target)
    elif isinstance(field, models.DateTimeField):
        shown["type"] = "time"
        matches.update(
            after=lambda value: Q(**{f"{name}__gte": moment(value)}),
            before=lambda value: Q(**{f"{name}__lt": moment(value)}), last=_last(name), next=_next(name),
        )
    elif isinstance(target, (models.IntegerField, models.FloatField, models.DecimalField)):
        shown["type"] = "number"
        matches["exact"] = _lookup(name, "exact", target)
        matches.update({kind: _lookup(name, kind, target) for kind in ("lt", "lte", "gt", "gte")})
    elif isinstance(field, models.JSONField):
        shown.update(type="json", empty=True)
        matches["part"] = lambda value: json_contains(field, value)
        matches["empty"] = lambda value: Q(**{f"{name}__isnull": True}) | Q(**{name: []}) | Q(**{name: {}}) | Q(**{name: ""})
    else:
        shown["type"] = "text"
        matches["exact"] = _lookup(name, "exact", None if isinstance(target, (models.CharField, models.TextField)) else target)
        matches.update(part=_lookup(name, "icontains"), start=_lookup(name, "istartswith"), end=_lookup(name, "iendswith"))
        if isinstance(target, (models.CharField, models.TextField)):
            shown["empty"] = True
            matches["empty"] = lambda value: Q(**{f"{name}__isnull": True}) | Q(**{name: ""})
    return shown, matches
