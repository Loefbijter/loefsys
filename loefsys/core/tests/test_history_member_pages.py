"""Changes members make on the site show up in the admin history."""

import datetime
from datetime import timedelta

from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override
from django_dynamic_fixture import G

from loefsys.core.history import describe
from loefsys.events.models import Event, EventRegistration
from loefsys.events.models.choices import RegistrationStatus
from loefsys.members.models import User
from loefsys.reservations.models import Reservable, ReservableType, Reservation
from loefsys.reservations.models.choices import Locations, ReservableCategories


def entries_for(obj):
    """Return the history of ``obj``, oldest first."""
    return LogEntry.objects.filter(
        object_id=str(obj.pk), content_type__model=obj._meta.model_name
    ).order_by("pk")


class EventRegistrationHistoryTestCase(TestCase):
    def setUp(self):
        now = timezone.now()
        self.event = G(
            Event,
            capacity=1,
            start=now + timedelta(days=30),
            end=now + timedelta(days=30, hours=3),
            registration_start=now - timedelta(days=1),
            registration_deadline=now + timedelta(days=20),
            cancelation_deadline=now + timedelta(days=20),
            published=True,
            fine=0,
        )
        self.member = G(get_user_model())
        self.waiting = G(get_user_model())

    def test_register_cancel_and_queue_promotion_are_logged(self):
        self.client.force_login(self.member)
        self.client.post(self.event.get_absolute_url(), {"action": "register"})
        registration = EventRegistration.objects.get(contact=self.member)
        queued = G(
            EventRegistration,
            event=self.event,
            contact=self.waiting,
            added_by_organizer=False,
        )
        self.assertEqual(queued.status, RegistrationStatus.QUEUED)

        self.client.post(self.event.get_absolute_url(), {"action": "cancel"})

        own = entries_for(registration)
        self.assertEqual(
            [entry.action_flag for entry in own], [ADDITION, CHANGE], list(own)
        )
        self.assertEqual(own[1].user, self.member)
        promoted = entries_for(queued).get()
        self.assertEqual(promoted.user, self.member)
        with override("en"):
            self.assertEqual(describe(promoted)[0]["text"], "Moved up from the queue.")


class ReservationHistoryTestCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="owner@example.com", password="secure-password"
        )
        reservable_type = ReservableType.objects.create(
            name="Room", category=ReservableCategories.ROOM, description="A room"
        )
        reservable = Reservable.objects.create(
            name="Invented room",
            description="A room",
            type=reservable_type,
            location=Locations.KRAAIJ,
            is_reservable=True,
        )
        self.reservation = Reservation.objects.create(
            reservable=reservable,
            user=self.owner,
            start=timezone.now() + datetime.timedelta(days=1),
            end=timezone.now() + datetime.timedelta(days=1, hours=2),
        )

    def test_member_deleting_reservation_is_logged(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse(
                "reservations:reservation-delete", kwargs={"pk": self.reservation.pk}
            )
        )
        entry = LogEntry.objects.get()
        self.assertEqual(entry.action_flag, DELETION)
        self.assertEqual(entry.user, self.owner)


class ProfileHistoryTestCase(TestCase):
    def test_profile_edit_is_logged_with_values(self):
        user = G(get_user_model(), nickname="Old nick")
        self.client.force_login(user)
        self.client.post(
            reverse("members:user-profile-edit"),
            {
                "first_name": user.first_name,
                "last_name": user.last_name,
                "initials": user.initials,
                "nickname": "New nick",
                "display_name_preference": user.display_name_preference,
                "gender": user.gender,
                "birthday": "",
                "show_birthday": user.show_birthday,
                "note": "Private invented note",
            },
        )
        entry = LogEntry.objects.get()
        self.assertEqual(entry.user, user)
        self.assertIn("New nick", entry.change_message)
        self.assertNotIn("Private invented note", entry.change_message)

    def test_password_change_is_logged_without_the_password(self):
        user = G(get_user_model())
        self.client.force_login(user)
        self.client.post(
            reverse("members:user-set-password"),
            {"new_password1": "An1nvented-pass", "new_password2": "An1nvented-pass"},
        )
        entry = LogEntry.objects.get()
        self.assertNotIn("An1nvented", entry.change_message)
