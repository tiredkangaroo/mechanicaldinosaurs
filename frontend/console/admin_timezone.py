"""Show the Django admin's dates and times in the viewer's own time zone.

The browser reports its IANA time zone (for example ``America/New_York``)
in the ``admin_tz`` cookie, set by ``templates/admin/base_site.html``.
``AdminTimezoneMiddleware`` turns that zone on for admin pages only, so
the rest of the console keeps showing UTC. Every date and time the admin
shows then gets the zone's abbreviation after it, such as ``EST``.
"""

import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.contrib.admin import helpers, utils
from django.contrib.admin.templatetags import admin_list
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

COOKIE_NAME = "admin_tz"


def _zone_from_cookie(value):
    if not value or len(value) > 64:
        return None
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        return None


class AdminTimezoneMiddleware:
    """Use the browser's time zone while rendering admin pages."""

    def __init__(self, get_response):
        self.get_response = get_response
        self._admin_prefix = None

    def __call__(self, request):
        if self._admin_prefix is None:
            self._admin_prefix = reverse("admin:index")
        zone = None
        if request.path.startswith(self._admin_prefix):
            zone = _zone_from_cookie(request.COOKIES.get(COOKIE_NAME))
        if zone is None:
            return self.get_response(request)
        timezone.activate(zone)
        try:
            return self.get_response(request)
        finally:
            timezone.deactivate()


def zone_label(value=None):
    """The current zone's abbreviation at ``value`` (or now), e.g. ``PST``."""
    moment = timezone.localtime(value if value is not None else timezone.now())
    return moment.strftime("%Z") or timezone.get_current_timezone_name()


def _with_zone(shown, value):
    return format_html("{} {}", shown, zone_label(value))


_display_for_field = utils.display_for_field
_display_for_value = utils.display_for_value


def display_for_field(value, field, empty_value_display, *args, **kwargs):
    shown = _display_for_field(value, field, empty_value_display, *args, **kwargs)
    if isinstance(value, datetime.datetime) and timezone.is_aware(value) and shown != empty_value_display:
        return _with_zone(shown, value)
    return shown


def display_for_value(value, empty_value_display, *args, **kwargs):
    shown = _display_for_value(value, empty_value_display, *args, **kwargs)
    if isinstance(value, datetime.datetime) and timezone.is_aware(value) and shown != empty_value_display:
        return _with_zone(shown, value)
    return shown


def install():
    """Wrap the admin's value formatting so dates and times carry their zone.

    The admin's list pages (``admin_list``) and read-only fields
    (``helpers``) each import these functions by name, so each copy is
    replaced.
    """
    for module in (utils, helpers, admin_list):
        if hasattr(module, "display_for_field"):
            module.display_for_field = display_for_field
        if hasattr(module, "display_for_value"):
            module.display_for_value = display_for_value
