"""Admin overview of the change history of every object."""

from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.urls import NoReverseMatch
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _, pgettext_lazy

from loefsys.core.history import describe


def viewable_content_types(request) -> list[int]:
    """Return the ids of the content types whose objects the user may view."""
    site = admin.site
    models = [
        model
        for model, model_admin in site._registry.items()
        if model_admin.has_view_or_change_permission(request)
    ]
    return [ct.pk for ct in ContentType.objects.get_for_models(*models).values()]


class ViewableContentTypeFilter(admin.SimpleListFilter):
    """Filter the history on the kind of object, offering only viewable kinds."""

    title = _("object type")
    parameter_name = "content_type"

    def lookups(self, request, _model_admin):
        """Return the object types the user may view, by name."""
        options = []
        for content_type in ContentType.objects.filter(
            pk__in=viewable_content_types(request)
        ):
            model = content_type.model_class()
            if model is not None:
                name = str(model._meta.verbose_name_plural)
                options.append((str(content_type.pk), name[:1].upper() + name[1:]))
        return sorted(options, key=lambda option: option[1])

    def queryset(self, _request, queryset):
        """Return the entries about the selected object type."""
        if self.value():
            return queryset.filter(content_type_id=self.value())
        return queryset


# Django calls these "log entries", which in Dutch reads like the boat logbook.
LogEntry._meta.verbose_name = pgettext_lazy("history entry", "change")
LogEntry._meta.verbose_name_plural = pgettext_lazy("history entries", "changes")


@admin.register(LogEntry)
class LogEntryAdmin(admin.ModelAdmin):
    """Read-only list of every change logged, newest first.

    Needs the "view log entry" permission. Only changes to the kinds of objects
    the user may view in the admin are listed, the same rule the History page of
    an object follows.
    """

    list_display = ("action_time", "user", "action", "object_link", "changes")
    list_filter = ("action_flag", ViewableContentTypeFilter)
    list_select_related = ("user", "content_type")
    search_fields = (
        "object_repr",
        "user__email",
        "user__first_name",
        "user__last_name",
    )
    date_hierarchy = "action_time"
    ordering = ("-action_time",)

    def get_queryset(self, request):
        """Only list changes to objects the user may view in the admin."""
        queryset = super().get_queryset(request)
        return queryset.filter(content_type_id__in=viewable_content_types(request))

    def has_add_permission(self, request):  # noqa: ARG002
        """Refuse adding: the history is only written by the admin and the site."""
        return False

    def has_change_permission(self, request, obj=None):  # noqa: ARG002
        """Refuse changing the history."""
        return False

    def has_delete_permission(self, request, obj=None):  # noqa: ARG002
        """Refuse deleting the history."""
        return False

    @admin.display(description=_("Action"), ordering="action_flag")
    def action(self, entry):
        """Return whether the object was added, changed or deleted."""
        return entry.get_action_flag_display()

    @admin.display(description=_("Object"), ordering="object_repr")
    def object_link(self, entry):
        """Link to the object, if it still exists and has an admin page."""
        name = Truncator(entry.object_repr).chars(60)
        if entry.is_deletion():
            return name
        try:
            url = entry.get_admin_url()
        except NoReverseMatch:
            url = None
        if not url:
            return name
        return format_html('<a href="{}">{}</a>', url, name)

    @admin.display(description=_("Changes"))
    def changes(self, entry):
        """Return what changed, with the old and new values, one per line."""
        lines = []
        for part in describe(entry):
            lines.append((part["text"],))
            lines.extend(
                (f"{label}: {old} \u2192 {new}",) for label, old, new in part["values"]
            )
        return format_html(
            '<div style="min-width:280px">{}</div>',
            format_html_join(mark_safe("<br>"), "{}", lines),
        )
