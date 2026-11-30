"""Change history shown in the admin, built on Django's admin log.

Django's admin already writes a :class:`~django.contrib.admin.models.LogEntry` for
every add, change and delete done through a model's admin pages, but it only names
the fields that changed, and nothing is logged for changes made anywhere else: the
custom admin pages and actions, and the pages members use themselves. This module
fills those gaps, so that the "History" page of every admin object tells the whole
story.

Entries keep Django's JSON format, so Django keeps reading them, with two additions:

* a ``"changed"`` part may hold ``"values"``: a list of ``[label, old, new]`` rows
  with the values before and after the change;
* a ``{"note": {"text": ..., "params": {...}}}`` part describes something that
  isn't a field change, like accepting a reservation. ``text`` is an English source
  string that is translated when shown.

Labels are stored untranslated, like Django does, and translated when shown. A
value is a plain string, a boolean (shown as yes/no), or ``{"label": ...}`` for a
choice label that gets translated when shown.

Values of :data:`REDACTED_FIELDS` are never stored, only that they changed, and
nothing at all is logged for :data:`EXCLUDED_MODELS`.
"""

from __future__ import annotations

import datetime
import json
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from django import forms
from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.contrib.admin.utils import construct_change_message as django_message
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models.fields.files import FieldFile
from django.utils import timezone
from django.utils.text import Truncator
from django.utils.translation import gettext, override

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser

REDACTED_FIELDS = frozenset({"password", "password1", "password2", "note"})
"""Fields whose values never go into the history, only the fact they changed.

``note`` is the member-editable note on the user, which may be personal.
"""

EXCLUDED_MODELS = frozenset({"members.dossierentry"})
"""Models (``app_label.model_name``) of which no change is ever logged.

The member dossier may only be read by the current board, never by admins, so not
even the fact that an entry was written may show up in the admin.
"""

MAX_VALUE_LENGTH = 120
"""Longer values are cut short, the history is not meant to keep whole texts."""

Value = str | bool | dict[str, str]


def is_excluded(model: type[models.Model] | models.Model) -> bool:
    """Return whether changes to ``model`` must never be logged."""
    return model._meta.label_lower in EXCLUDED_MODELS


def _choice_label(field: forms.ChoiceField, value: Any) -> Value:
    choices: Any = field.choices
    for key, label in choices:
        if isinstance(label, (list, tuple)):
            for sub_key, sub_label in label:
                if str(sub_key) == str(value):
                    return {"label": str(sub_label)}
        elif str(key) == str(value):
            return {"label": str(label)}
    return str(value)


def _model_value(field: forms.ModelChoiceField, value: Any) -> str:
    if isinstance(value, models.Model):
        return str(value)
    queryset: Any = field.queryset
    model = queryset.model
    obj = model._default_manager.filter(pk=value).first()
    return str(obj) if obj is not None else str(value)


def display_value(field: forms.Field | None, value: Any) -> Value:  # noqa: PLR0911
    """Return how ``value`` of form ``field`` is stored in the history."""
    if isinstance(field, forms.NullBooleanField):
        return "" if value is None else bool(value)
    if isinstance(field, forms.BooleanField):
        return bool(value)
    if value is None or value is False or value in ("", [], ()):
        return ""
    if isinstance(field, forms.ModelMultipleChoiceField):
        return ", ".join(sorted(_model_value(field, item) for item in value))
    if isinstance(field, forms.ModelChoiceField):
        return _model_value(field, value)
    if isinstance(field, forms.ChoiceField) and not isinstance(value, (list, tuple)):
        return _choice_label(field, value)
    if isinstance(value, FieldFile):
        return value.name or ""
    if isinstance(value, datetime.datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return Truncator(str(value)).chars(MAX_VALUE_LENGTH)


def form_values(form: forms.BaseForm, field_names: Iterable[str]) -> list[list[Any]]:
    """Return ``[label, old, new]`` for each of ``field_names`` that changed.

    The old value is the form's initial value, the new one the cleaned value.
    Fields in :data:`REDACTED_FIELDS` and password inputs are left out.
    """
    rows = []
    with override(None):
        for name in field_names:
            field = form.fields.get(name)
            if field is None or name in REDACTED_FIELDS:
                continue
            if isinstance(field.widget, forms.PasswordInput):
                continue
            old = display_value(field, form.get_initial_for_field(field, name))
            new = display_value(field, form.cleaned_data.get(name))
            if old == new:
                continue
            rows.append([str(field.label or name), old, new])
    return rows


def construct_change_message(
    form: Any, formsets: Iterable[Any] | None, add: bool
) -> list[dict[str, Any]]:
    """Return Django's change message with the old and new values added.

    Used by the admin (see :class:`HistoryAdminMixin`) and by the member pages that
    change an object through a model form.
    """
    formsets = list(formsets or [])
    message: list[dict[str, Any]] = django_message(form, formsets, add)
    parts = iter(message)
    # Django puts the part for the main form first, then one per inline object, in
    # the order used below.
    if add:
        next(parts, None)
    elif form.changed_data:
        main = next(parts)
        values = form_values(form, form.changed_data)
        if values:
            main["changed"]["values"] = values
    for formset in formsets:
        for _added in formset.new_objects:
            next(parts, None)
        for changed_object, changed_fields in formset.changed_objects:
            part = next(parts)
            inline_form = next(
                (f for f in formset.forms if f.instance.pk == changed_object.pk), None
            )
            if inline_form is not None:
                values = form_values(inline_form, changed_fields)
                if values:
                    part["changed"]["values"] = values
        for _deleted in formset.deleted_objects:
            next(parts, None)
    return message


def changed(values: Iterable[tuple[str, Value, Value]]) -> dict[str, Any]:
    """Return a change message part for values that were changed without a form.

    Each item is ``(label, old, new)``, with ``label`` an English source string.
    """
    rows = [[label, old, new] for label, old, new in values if old != new]
    return {"changed": {"fields": [row[0] for row in rows], "values": rows}}


def snapshot(obj: models.Model, *names: str) -> dict[str, Any]:
    """Return the current values of the model fields ``names`` of ``obj``.

    Pass the result to :func:`model_changes` after changing ``obj``.
    """
    fields: list[Any] = [obj._meta.get_field(name) for name in names]
    return {field.name: getattr(obj, field.attname) for field in fields}


def _model_field_value(field: Any, value: Any) -> Value:
    if value is None or value == "":
        return ""
    if field.is_relation:
        related = field.related_model._default_manager.filter(pk=value).first()
        return str(related) if related is not None else str(value)
    if field.choices:
        label = dict(field.flatchoices).get(value)
        return {"label": str(label)} if label is not None else str(value)
    if isinstance(value, bool):
        return value
    return display_value(None, value)


def model_changes(obj: models.Model, before: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return a change message for the fields of ``obj`` that differ from ``before``.

    ``before`` comes from :func:`snapshot`. Returns an empty message when nothing
    changed, which :func:`log_change` doesn't log.
    """
    rows: list[list[Any]] = []
    with override(None):
        for name, old in before.items():
            field: Any = obj._meta.get_field(name)
            new = getattr(obj, field.attname)
            if old == new:
                continue
            label = str(getattr(field, "verbose_name", name))
            if name in REDACTED_FIELDS:
                rows.append([label, None, None])
                continue
            rows.append(
                [label, _model_field_value(field, old), _model_field_value(field, new)]
            )
    if not rows:
        return []
    return [
        {
            "changed": {
                "fields": [row[0] for row in rows],
                "values": [row for row in rows if row[1] is not None],
            }
        }
    ]


def note(text: str, **params: Any) -> dict[str, Any]:
    """Return a change message part describing something other than a field change.

    ``text`` is an English source string, marked with ``gettext_noop`` where it is
    defined, with ``%(name)s`` placeholders for ``params``.
    """
    return {"note": {"text": text, "params": params}}


def _log(
    user: AbstractBaseUser | AnonymousUser | None,
    obj: models.Model,
    action_flag: int,
    message: list[dict[str, Any]] | None = None,
) -> LogEntry | None:
    if user is None or not user.is_authenticated or is_excluded(obj):
        return None
    return LogEntry.objects.log_actions(
        user_id=user.pk,
        queryset=[obj],
        action_flag=action_flag,
        change_message=message or "",
        single_object=True,
    )


def log_addition(user, obj, message=None) -> LogEntry | None:
    """Log that ``user`` added ``obj``, outside the admin's own add page."""
    return _log(user, obj, ADDITION, message or [{"added": {}}])


def log_change(user, obj, message) -> LogEntry | None:
    """Log that ``user`` changed ``obj``, outside the admin's own change page.

    Nothing is logged when the message is empty, so that saving a form without
    changing anything leaves no entry.
    """
    if not message:
        return None
    return _log(user, obj, CHANGE, message)


def log_deletion(user, obj) -> LogEntry | None:
    """Log that ``user`` is about to delete ``obj``; call before deleting."""
    return _log(user, obj, DELETION)


def _translate_value(value: Any) -> str:
    if value is True:
        return gettext("Yes")
    if value is False:
        return gettext("No")
    if isinstance(value, Mapping):
        return gettext(value.get("label", ""))
    return str(value) if value else "-"


def describe(entry: LogEntry) -> list[dict[str, Any]]:
    """Return the parts of ``entry`` to show, translated, with their values.

    Each part is ``{"text": ..., "values": [(label, old, new), ...]}``.
    """
    try:
        message = json.loads(entry.change_message or "[]")
    except json.JSONDecodeError:
        message = None
    if not isinstance(message, list):
        return [{"text": entry.change_message, "values": []}]

    parts: list[dict[str, Any]] = []
    for part in message:
        if not isinstance(part, dict):
            continue
        if "note" in part:
            text = gettext(part["note"].get("text", ""))
            params = part["note"].get("params") or {}
            parts.append({"text": text % params if params else text, "values": []})
            continue
        values = []
        if "changed" in part:
            values = [
                (gettext(label), _translate_value(old), _translate_value(new))
                for label, old, new in part["changed"].get("values", [])
            ]
        single = LogEntry(
            action_flag=entry.action_flag, change_message=json.dumps([part])
        )
        parts.append({"text": single.get_change_message(), "values": values})

    if not parts:
        if entry.is_addition():
            parts.append({"text": gettext("Added."), "values": []})
        elif entry.is_deletion():
            parts.append({"text": gettext("Deleted."), "values": []})
        else:
            parts.append({"text": gettext("No fields changed."), "values": []})
    return parts


def scrub_user(old_repr: str, new_repr: str, user: models.Model) -> int:
    """Remove the personal details of a pseudonymized user from the history.

    Entries about the user lose their old values, and every mention of the user's
    old name in the history is replaced with the pseudonym.

    Returns
    -------
    int
        The number of entries that were changed.
    """
    count = 0
    own = LogEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(user), object_id=str(user.pk)
    )
    for entry in own:
        entry.object_repr = new_repr[:200]
        entry.change_message = _without_values(entry.change_message)
        entry.save(update_fields=("object_repr", "change_message"))
        count += 1

    if not old_repr:
        return count
    encoded_old = json.dumps(old_repr)[1:-1]
    encoded_new = json.dumps(new_repr)[1:-1]
    mentions = LogEntry.objects.filter(
        models.Q(object_repr__contains=old_repr)
        | models.Q(change_message__contains=encoded_old)
    )
    for entry in mentions:
        entry.object_repr = entry.object_repr.replace(old_repr, new_repr)[:200]
        entry.change_message = entry.change_message.replace(encoded_old, encoded_new)
        entry.save(update_fields=("object_repr", "change_message"))
        count += 1
    return count


def _without_values(change_message: str) -> str:
    try:
        message = json.loads(change_message or "[]")
    except json.JSONDecodeError:
        return ""
    if not isinstance(message, list):
        return ""
    for part in message:
        if isinstance(part, dict) and "changed" in part:
            part["changed"].pop("values", None)
    return json.dumps(message)


class HistoryAdminMixin:
    """Model admin mixin that adds the old and new values to the change history."""

    def construct_change_message(self, request, form, formsets, add=False):  # noqa: ARG002
        """Return Django's change message with the changed values added."""
        return construct_change_message(form, formsets, add)
