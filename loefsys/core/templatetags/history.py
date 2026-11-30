"""Template tags for showing the admin change history."""

from django import template

from loefsys.core import history

register = template.Library()


@register.inclusion_tag("admin/includes/change_details.html")
def change_details(entry):
    """Render what a log entry changed, with the old and new values."""
    return {"parts": history.describe(entry)}
