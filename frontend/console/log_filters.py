"""Filtering and paging of the logs, for the filter builder (static/filter-builder.js).

A page describes its fields to the builder, and says here what a value of each matches:
``{"field": {"exact": value -> Q, "part": value -> Q, "after": …, "before": …}}``, with
only the kinds that the field has.
"""

import json
from datetime import datetime
from functools import reduce
from operator import and_, or_

from django.db.models import Q
from django.utils import timezone

from .ops import OperationError

MAX_CONDITIONS = 20
MAX_VALUES = 100
# the kind of match, and whether it leaves out what matches
OPERATORS = {
    "any": ("exact", False), "none": ("exact", True),
    "contains": ("part", False), "excludes": ("part", True),
    "after": ("after", False), "before": ("before", False),
}


def option(value, label, group=""):
    return {"value": value, "label": label, "group": group}


def moment(value):
    """A time with its zone, from ISO 8601."""
    try:
        time = datetime.fromisoformat(value)
    except ValueError:
        time = None
    if time is None or timezone.is_naive(time):
        raise OperationError(f"{value} is not a time with a time zone.")
    return time


def _condition(condition, fields):
    if not isinstance(condition, dict):
        raise OperationError("A filter must be an object.")
    field, operator, values = condition.get("field"), condition.get("op"), condition.get("values")
    if not isinstance(field, str) or field not in fields:
        raise OperationError("Unknown field in a filter.")
    if not isinstance(operator, str) or operator not in OPERATORS:
        raise OperationError("Unknown operator in a filter.")
    kind, negated = OPERATORS[operator]
    match = fields[field].get(kind)
    if match is None:
        raise OperationError(f"{field} can't be filtered that way.")
    if not isinstance(values, list) or not 0 < len(values) <= MAX_VALUES \
            or not all(isinstance(value, str) and value and "\0" not in value for value in values):
        raise OperationError(f"A filter needs 1 to {MAX_VALUES} values.")
    matches = reduce(or_, map(match, values))
    return ~matches if negated else matches


def conditions(params, fields):
    """What ``filters`` and ``match`` in the page's address select."""
    try:
        filters = json.loads(params.get("filters") or "[]")
    except (ValueError, RecursionError):
        raise OperationError("filters is not valid JSON.") from None
    if not isinstance(filters, list) or len(filters) > MAX_CONDITIONS:
        raise OperationError(f"filters must be a list of up to {MAX_CONDITIONS}.")
    if params.get("match", "all") not in ("all", "any"):
        raise OperationError("match must be all or any.")
    combine = or_ if params.get("match") == "any" else and_
    return reduce(combine, (_condition(condition, fields) for condition in filters), Q())


def position(entry, time_field):
    """Where the entries after this one start, for ``before``."""
    return f"{getattr(entry, time_field).isoformat()},{entry.pk}"


def before(entries, params, time_field):
    """Only what is older than the position in ``before``, if there is one."""
    value = params.get("before")
    if not value:
        return entries
    try:
        time, entry_id = value.split(",")
        time, entry_id = moment(time), int(entry_id)
    except (ValueError, OperationError):
        raise OperationError("before is not a position in the log.") from None
    return entries.filter(Q(**{f"{time_field}__lt": time}) | Q(**{time_field: time, "id__lt": entry_id}))
