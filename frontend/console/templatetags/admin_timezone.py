from django import template

from ..admin_timezone import zone_label

register = template.Library()


@register.simple_tag
def admin_zone_label():
    """The abbreviation of the time zone the admin is showing times in."""
    return zone_label()
