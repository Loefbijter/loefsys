import json
from datetime import date, timedelta
from typing import Any

from django import forms
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.forms import inlineformset_factory
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override
from django_dynamic_fixture import G

from loefsys.core import history
from loefsys.home.models import Announcement
from loefsys.members.admin import MembershipFormSet
from loefsys.members.models import Membership
from loefsys.members.models.choices import MembershipTypes


class AdminChangeValuesTestCase(TestCase):
    """Changes made on admin pages record the old and new values."""

    def setUp(self):
        self.admin = G(get_user_model(), is_superuser=True, is_active=True)
        self.client.force_login(self.admin)
        now = timezone.now()
        self.announcement = Announcement.objects.create(
            title="Old title",
            content="Invented content",
            announcement_start=now,
            announcement_end=now + timedelta(days=1),
            published=False,
        )

    def _post_change(self, **changes):
        a = self.announcement
        data = {
            "title": a.title,
            "content": a.content,
            "announcement_start_0": timezone.localtime(a.announcement_start).strftime(
                "%Y-%m-%d"
            ),
            "announcement_start_1": timezone.localtime(a.announcement_start).strftime(
                "%H:%M:%S"
            ),
            "announcement_end_0": timezone.localtime(a.announcement_end).strftime(
                "%Y-%m-%d"
            ),
            "announcement_end_1": timezone.localtime(a.announcement_end).strftime(
                "%H:%M:%S"
            ),
            **changes,
        }
        url = reverse("admin:home_announcement_change", args=[a.pk])
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, getattr(response, "context", None))

    def test_change_records_old_and_new_values(self):
        self._post_change(title="New title", published="on")
        entry = LogEntry.objects.get(action_flag=CHANGE)
        message = json.loads(entry.change_message)
        self.assertEqual(
            message[0]["changed"]["values"],
            [["Title", "Old title", "New title"], ["Published", False, True]],
        )

    def test_history_page_shows_values_translated(self):
        self._post_change(title="New title", published="on")
        url = reverse("admin:home_announcement_history", args=[self.announcement.pk])
        with override("nl"):
            response = self.client.get(url, headers={"accept-language": "nl"})
        self.assertContains(response, "Old title")
        self.assertContains(response, "New title")

    def test_inline_change_records_values(self):
        member = G(get_user_model(), is_superuser=False)
        membership = Membership.objects.create(
            member=member,
            membership_type=MembershipTypes.ACTIVE,
            start=date(2020, 9, 1),
        )
        formset_class: Any = inlineformset_factory(
            get_user_model(),
            Membership,
            formset=MembershipFormSet,
            fields=("membership_type", "start", "end"),
            extra=0,
        )
        formset = formset_class(
            {
                "membership_set-TOTAL_FORMS": "1",
                "membership_set-INITIAL_FORMS": "1",
                "membership_set-0-id": str(membership.pk),
                "membership_set-0-membership_type": str(MembershipTypes.ACTIVE),
                "membership_set-0-start": "2020-09-01",
                "membership_set-0-end": "2024-08-31",
            },
            instance=member,
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        form = forms.Form({})
        form.is_valid()
        message = history.construct_change_message(form, [formset], add=False)
        self.assertEqual(
            message[0]["changed"]["values"], [["Membership end", "", "2024-08-31"]]
        )


class HistoryHelpersTestCase(TestCase):
    """The helpers used outside the admin pages."""

    def setUp(self):
        self.user = G(get_user_model(), first_name="Invented", last_name="Person")

    def test_redacted_fields_have_no_values(self):
        class NoteForm(forms.Form):
            note = forms.CharField(required=False)
            nickname = forms.CharField(required=False)

        form = NoteForm({"note": "secret", "nickname": "Nick"}, initial={})
        self.assertTrue(form.is_valid())
        self.assertEqual(
            history.form_values(form, form.changed_data), [["nickname", "", "Nick"]]
        )

    def test_excluded_models_are_never_logged(self):
        original = history.EXCLUDED_MODELS
        history.EXCLUDED_MODELS = frozenset({"members.user"})
        try:
            self.assertIsNone(history.log_change(self.user, self.user, [{"x": 1}]))
        finally:
            history.EXCLUDED_MODELS = original
        self.assertFalse(LogEntry.objects.exists())

    def test_note_is_translated_when_shown(self):
        entry = history.log_change(self.user, self.user, [history.note("Added.")])
        assert entry is not None
        with override("nl"):
            parts = history.describe(entry)
        self.assertEqual(parts[0]["text"], "Toegevoegd.")

    def test_scrub_user_removes_old_name_and_values(self):
        other = G(get_user_model())
        history.log_change(
            other, self.user, [history.changed([("first name", "Invented", "Other")])]
        )
        history.log_change(
            other, other, [{"added": {"name": "x", "object": "Invented Person"}}]
        )
        history.scrub_user("Invented Person", "Pseudonym", self.user)
        for entry in LogEntry.objects.all():
            self.assertNotIn("Invented", entry.change_message)
            self.assertNotIn("Invented", entry.object_repr)


class ChangeHistoryAdminTestCase(TestCase):
    """The admin overview of all changes."""

    def setUp(self):
        self.member = G(get_user_model(), first_name="Invented")
        self.admin = G(get_user_model(), is_superuser=True, is_active=True)
        history.log_change(
            self.admin,
            self.member,
            [history.changed([("first name", "Old", "Invented")])],
        )
        self.url = reverse("admin:admin_logentry_changelist")

    def test_superuser_sees_changes_with_values(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.url)
        self.assertContains(response, "Old")
        self.assertContains(response, "Invented")

    def test_only_changes_to_viewable_objects_are_listed(self):
        viewer = G(get_user_model(), is_superuser=False, is_active=True)
        viewer.user_permissions.add(
            Permission.objects.get(codename="view_logentry"),
            Permission.objects.get(codename="view_announcement"),
        )
        self.client.force_login(viewer)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Invented")

    def test_history_cannot_be_changed(self):
        self.client.force_login(self.admin)
        entry = LogEntry.objects.get()
        response = self.client.post(
            reverse("admin:admin_logentry_delete", args=[entry.pk]), {"post": "yes"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(LogEntry.objects.exists())
