import tempfile
from datetime import UTC, datetime, timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django_dynamic_fixture import G

from loefsys.events.models import (
    Event,
    EventOrganizer,
    EventRegistration,
    RegistrationFormField,
)
from loefsys.events.models.choices import EventCategories, RegistrationStatus
from loefsys.events.models.registration_form_field import TextRegistrationInformation
from loefsys.groups.models import Committee
from loefsys.groups.models.membership import GroupMembership
from loefsys.members.models import Membership
from loefsys.members.models.choices import DisplayNamePreferences, MembershipTypes


class EventDetailAttendeesTestCase(TestCase):
    """Tests for the attendee grid on the event detail page."""

    def setUp(self):
        now = timezone.now()
        self.event = G(
            Event,
            start=now + timedelta(days=7),
            end=now + timedelta(days=7, hours=2),
            registration_start=now - timedelta(days=1),
            registration_deadline=now + timedelta(days=6),
            cancelation_deadline=now + timedelta(days=6),
            published=True,
        )
        self.attendee = G(
            get_user_model(),
            first_name="Femke",
            last_name="Zeewind",
            nickname="",
            display_name_preference=DisplayNamePreferences.FULL,
            picture=None,
        )
        G(EventRegistration, event=self.event, contact=self.attendee)
        self.viewer = G(get_user_model())
        self.client.force_login(self.viewer)

    def test_attendees_visible_without_permission(self):
        """Any logged-in member who can view the event sees who is coming."""
        response = self.client.get(self.event.get_absolute_url())
        self.assertEqual(
            [r.contact for r in response.context["attendees"]], [self.attendee]
        )
        self.assertContains(response, "tile-name")
        self.assertContains(response, "Femke Zeewind")
        self.assertContains(
            response, reverse("members:profile", kwargs={"slug": self.attendee.slug})
        )

    def test_queued_and_cancelled_registrations_are_left_out(self):
        """Only confirmed registrations show up in the grid."""
        for status, first_name in (
            (RegistrationStatus.QUEUED, "Joost"),
            (RegistrationStatus.CANCELLED_NOFINE, "Lotte"),
            (RegistrationStatus.CANCELLED_FINE, "Bram"),
        ):
            registration = G(
                EventRegistration,
                event=self.event,
                contact=G(get_user_model(), first_name=first_name),
            )
            # save() derives the status itself, so set it afterwards.
            EventRegistration.objects.filter(pk=registration.pk).update(status=status)
        response = self.client.get(self.event.get_absolute_url())
        self.assertEqual(
            [r.contact for r in response.context["attendees"]], [self.attendee]
        )
        for first_name in ("Joost", "Lotte", "Bram"):
            self.assertNotContains(response, first_name)

    def test_attendees_in_sign_up_order(self):
        """Tiles follow the order in which members signed up."""
        later = G(get_user_model(), first_name="Anouk")
        registration = G(EventRegistration, event=self.event, contact=later)
        EventRegistration.objects.filter(pk=registration.pk).update(
            created=timezone.now() + timedelta(minutes=5)
        )
        response = self.client.get(self.event.get_absolute_url())
        self.assertEqual(
            [r.contact for r in response.context["attendees"]], [self.attendee, later]
        )

    def test_empty_state_without_attendees(self):
        """An event without registrations shows the empty state."""
        EventRegistration.objects.all().delete()
        response = self.client.get(self.event.get_absolute_url())
        self.assertNotContains(response, "tile-name")
        self.assertContains(response, "Nog niemand ingeschreven.")


class EventFillerViewTestCase(TestCase):
    """Tests for the event filler JSON endpoint."""

    def setUp(self):
        self.client.force_login(G(get_user_model()))

    def test_event_filler_includes_picture_url(self):
        """The event filler should expose event pictures for calendar rendering."""
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root, MEDIA_URL="/media/"):
                event = G(
                    Event,
                    title="Evenement met foto",
                    start=timezone.now() + timedelta(days=7),
                    end=timezone.now() + timedelta(days=8),
                    registration_start=timezone.now() - timedelta(days=1),
                    registration_deadline=timezone.now() + timedelta(days=6),
                    cancelation_deadline=timezone.now() + timedelta(days=6),
                    category=1,
                    capacity=10,
                    price=0.00,
                    fine=0.00,
                    location="Nederland",
                    is_open_event=True,
                    published=True,
                    send_cancel_email=False,
                )
                event.picture = SimpleUploadedFile(
                    "test.jpg",
                    b"\xff\xd8\xff\xe0" + b"0" * 1024,
                    content_type="image/jpeg",
                )
                event.save()

                response = self.client.get(reverse("events:event_filler"))
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(len(data), 1)
                self.assertEqual(data[0]["picture_url"], event.picture.url)
                self.assertEqual(data[0]["url"], event.get_absolute_url())

    def test_event_filler_returns_amsterdam_times(self):
        """Event times are Amsterdam wall-clock times, whatever the viewer's zone."""
        # 08:40 UTC is 10:40 in Europe/Amsterdam (CEST).
        start = datetime(2099, 7, 1, 8, 40, tzinfo=UTC)
        G(
            Event,
            start=start,
            end=start + timedelta(hours=2),
            registration_start=start - timedelta(days=7),
            registration_deadline=start - timedelta(days=1),
            cancelation_deadline=start - timedelta(days=1),
            published=True,
        )

        data = self.client.get(reverse("events:event_filler")).json()

        self.assertEqual(data[0]["start"], "2099-07-01T10:40:00")
        self.assertEqual(data[0]["end"], "2099-07-01T12:40:00")

    def _filler_event(self, title, capacity=None, registration_open=True):
        now = timezone.now()
        start = now + timedelta(days=7)
        opens = now + timedelta(days=1 if not registration_open else -1)
        return G(
            Event,
            title=title,
            start=start,
            end=start + timedelta(hours=2),
            capacity=capacity,
            registration_start=opens,
            registration_deadline=start - timedelta(days=1),
            cancelation_deadline=start - timedelta(days=1),
            published=True,
        )

    def test_event_filler_includes_status_chip(self):
        """Each event says whether it is full or open, as on the home page."""
        full = self._filler_event("Volle zeilmiddag", capacity=1)
        G(EventRegistration, event=full, contact=G(get_user_model()))
        G(
            EventRegistration,
            event=full,
            contact=G(get_user_model()),
            status=RegistrationStatus.QUEUED,
        )
        self._filler_event("Open borrel", capacity=5)
        self._filler_event("Later open", registration_open=False)

        data = self.client.get(reverse("events:event_filler")).json()
        status = {entry["title"]: entry["status"] for entry in data}

        self.assertEqual(status["Volle zeilmiddag"], {"kind": "bad", "label": "Vol"})
        self.assertEqual(
            status["Open borrel"], {"kind": "info", "label": "Inschrijving open"}
        )
        self.assertIsNone(status["Later open"])

    def test_event_filler_toggle_includes_only_public_birthdays(self):
        """Birthdays should stay hidden by default and require an explicit toggle."""
        public_birthday = timezone.now().date().replace(year=2000)
        private_birthday = timezone.now().date().replace(year=2001)
        G(
            get_user_model(),
            first_name="Public",
            last_name="Person",
            birthday=public_birthday,
            show_birthday=True,
        )
        G(
            get_user_model(),
            first_name="Private",
            last_name="Person",
            birthday=private_birthday,
            show_birthday=False,
        )

        default_response = self.client.get(reverse("events:event_filler"))
        self.assertEqual(default_response.status_code, 200)
        self.assertEqual(default_response.json(), [])

        birthday_response = self.client.get(
            reverse("events:event_filler"), {"show_birthdays": "1"}
        )
        self.assertEqual(birthday_response.status_code, 200)
        data = birthday_response.json()
        self.assertEqual(len(data), 1)
        self.assertIn("Public Person", data[0]["title"])
        self.assertEqual(data[0]["allDay"], True)

    def birthday_starts(self, start: str, end: str) -> list[str]:
        """Return the birthday days the filler sends for this calendar range."""
        data = self.client.get(
            reverse("events:event_filler"),
            {"show_birthdays": "1", "start": start, "end": end},
        ).json()
        return [item["start"] for item in data if "cat-birthday" in item["classNames"]]

    def test_event_filler_shows_birthdays_in_the_requested_range(self):
        """Birthdays show in whatever range the calendar shows, also in the past."""
        G(
            get_user_model(),
            first_name="Floor",
            last_name="Morgenrood",
            birthday=datetime(1999, 11, 2).date(),
            show_birthday=True,
        )

        self.assertEqual(
            self.birthday_starts("2020-11-02T00:00:00", "2020-11-09T00:00:00"),
            ["2020-11-02"],
        )
        self.assertEqual(
            self.birthday_starts("2099-10-26T00:00:00", "2099-12-07T00:00:00"),
            ["2099-11-02"],
        )
        # The end is exclusive.
        self.assertEqual(
            self.birthday_starts("2020-10-26T00:00:00", "2020-11-02T00:00:00"), []
        )

    def test_event_filler_shows_birthdays_across_new_year(self):
        """A range spanning new year finds birthdays in both years."""
        for first_name, birthday in (
            ("Joris", (1998, 12, 30)),
            ("Sanne", (1997, 1, 2)),
        ):
            G(
                get_user_model(),
                first_name=first_name,
                last_name="Jaarwisseling",
                birthday=datetime(*birthday).date(),
                show_birthday=True,
            )

        self.assertEqual(
            sorted(self.birthday_starts("2029-12-29T00:00:00", "2030-01-05T00:00:00")),
            ["2029-12-30", "2030-01-02"],
        )

    def test_event_filler_shows_leap_day_birthdays_on_28_february(self):
        """In a year without 29 February, that birthday falls on 28 February."""
        G(
            get_user_model(),
            first_name="Pim",
            last_name="Schrikkeldag",
            birthday=datetime(2000, 2, 29).date(),
            show_birthday=True,
        )

        self.assertEqual(
            self.birthday_starts("2031-02-23T00:00:00", "2031-03-02T00:00:00"),
            ["2031-02-28"],
        )
        self.assertEqual(
            self.birthday_starts("2032-02-23T00:00:00", "2032-03-01T00:00:00"),
            ["2032-02-29"],
        )

    def test_event_detail_shows_description_and_fine_consent_checkbox(self):
        """Event detail should display description and fine consent."""
        user = G(get_user_model())
        event = G(
            Event,
            title="Evenement met boete",
            description="Dit is het evenementbeschrijving.",
            start=timezone.now() + timedelta(days=7),
            end=timezone.now() + timedelta(days=7, hours=2),
            registration_start=timezone.now() - timedelta(days=7),
            registration_deadline=timezone.now() + timedelta(days=2),
            cancelation_deadline=timezone.now() - timedelta(days=1),
            category=1,
            capacity=10,
            price=10.00,
            fine=5.00,
            location="Nederland",
            is_open_event=True,
            published=True,
            send_cancel_email=False,
        )
        G(
            EventRegistration,
            event=event,
            contact=user,
            status=RegistrationStatus.ACTIVE,
        )
        self.client.force_login(user)

        response = self.client.get(event.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, event.description)
        self.assertContains(response, 'name="fine-consent"')
        self.assertContains(response, "Afmelden (€ 5,00 boete)")


class MyEventsFeatureTestCase(TestCase):
    """Tests for the organizer event list and detail pages."""

    def setUp(self):
        self.organizer = G(get_user_model())
        self.attendee = G(
            get_user_model(),
            first_name="Test",
            last_name="Attendee",
            email="attendee@example.com",
            phone_number="+31612345678",
            pod_kb_link="https://docs.google.com/spreadsheets/d/testkb",
            pod_zb_link="https://docs.google.com/spreadsheets/d/testzb",
        )
        now = timezone.now()
        self.event = G(
            Event,
            title="Training Event",
            start=now + timedelta(days=7),
            end=now + timedelta(days=8),
            registration_start=now - timedelta(days=1),
            registration_deadline=now + timedelta(days=6),
            cancelation_deadline=now + timedelta(days=6),
            category=EventCategories.TRAINING,
            capacity=10,
            price=0.00,
            fine=0.00,
            location="Nederland",
            is_open_event=True,
            published=True,
            send_cancel_email=False,
        )
        self.event_organizer = G(EventOrganizer, event=self.event)
        self.event_organizer.user.add(self.organizer)
        G(EventRegistration, event=self.event, contact=self.attendee)
        self.client.force_login(self.organizer)

    def test_menu_shows_mijn_events_for_organizer(self):
        response = self.client.get("/")
        self.assertContains(response, "Mijn events")
        self.assertContains(response, reverse("events:my_events"))

    def test_my_events_list_shows_organized_events(self):
        response = self.client.get(reverse("events:my_events"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.event.title)
        self.assertContains(
            response,
            reverse("events:my_events_event", kwargs={"slug": self.event.slug}),
        )

    def test_my_events_archive_view_splits_recent_and_older_events(self):
        now = timezone.now()
        recent_event = G(
            Event,
            title="Recente training",
            start=now - timedelta(hours=26),
            end=now - timedelta(hours=23),
            registration_start=now - timedelta(days=10),
            registration_deadline=now - timedelta(days=5),
            cancelation_deadline=now - timedelta(days=4),
            category=EventCategories.TRAINING,
            capacity=10,
            price=0.00,
            fine=0.00,
            location="Nederland",
            is_open_event=True,
            published=True,
            send_cancel_email=False,
        )
        archive_event = G(
            Event,
            title="Oude training",
            start=now - timedelta(hours=28),
            end=now - timedelta(hours=25),
            registration_start=now - timedelta(days=30),
            registration_deadline=now - timedelta(days=25),
            cancelation_deadline=now - timedelta(days=23),
            category=EventCategories.TRAINING,
            capacity=10,
            price=0.00,
            fine=0.00,
            location="Nederland",
            is_open_event=True,
            published=True,
            send_cancel_email=False,
        )
        recent_organizer = G(EventOrganizer, event=recent_event)
        recent_organizer.user.add(self.organizer)
        archive_organizer = G(EventOrganizer, event=archive_event)
        archive_organizer.user.add(self.organizer)

        response = self.client.get(reverse("events:my_events"))
        self.assertContains(response, "Actief")
        self.assertContains(response, recent_event.title)
        self.assertNotContains(response, archive_event.title)

        archive_response = self.client.get(
            reverse("events:my_events"), {"view": "archive"}
        )
        self.assertContains(archive_response, "Archief")
        self.assertContains(archive_response, archive_event.title)
        self.assertNotContains(archive_response, recent_event.title)

    def test_organized_event_detail_shows_attendee_profiles_and_training_data(self):
        response = self.client.get(
            reverse("events:my_events_event", kwargs={"slug": self.event.slug})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.event.title)
        self.assertContains(response, self.event.get_absolute_url())
        self.assertContains(response, self.attendee.display_name)
        self.assertContains(
            response, reverse("members:profile", kwargs={"slug": self.attendee.slug})
        )
        self.assertContains(response, self.attendee.phone_number)
        self.assertContains(response, self.attendee.pod_kb_link)
        self.assertContains(response, self.attendee.pod_zb_link)

    def test_non_organizer_cannot_access_organized_event_detail(self):
        other_user = G(get_user_model())
        self.client.force_login(other_user)
        response = self.client.get(
            reverse("events:my_events_event", kwargs={"slug": self.event.slug})
        )
        self.assertEqual(response.status_code, 404)


class OrganizerRegistrationTabsTestCase(MyEventsFeatureTestCase):
    """The organiser page shows participants, queue and cancellations as tabs."""

    def url(self):
        return reverse("events:my_events_event", kwargs={"slug": self.event.slug})

    def test_cancellations_tab_lists_cancelled_members_with_their_fine(self):
        cancelled = G(get_user_model(), first_name="Afgemelde", last_name="Lid")
        registration = G(EventRegistration, event=self.event, contact=cancelled)
        # Saving recomputes the status, so set it directly.
        EventRegistration.objects.filter(pk=registration.pk).update(
            status=RegistrationStatus.CANCELLED_FINE, fine_at_registration=7.5
        )
        response = self.client.get(self.url())
        self.assertContains(response, 'id="tab-cancellations"')
        self.assertEqual(
            [r.contact for r in response.context["cancellations"]], [cancelled]
        )
        self.assertContains(response, cancelled.display_name)
        self.assertContains(response, "Boete")

    def test_no_cancellations_tab_without_cancellations(self):
        response = self.client.get(self.url())
        self.assertContains(response, 'id="tab-participants"')
        self.assertNotContains(response, 'id="tab-cancellations"')


class OrganizerResponsesTableTestCase(MyEventsFeatureTestCase):
    """The organiser's tables of form answers, one tab per registration status."""

    def setUp(self):
        super().setUp()
        self.field = G(
            RegistrationFormField, event=self.event, type="text", subject="Dieetwens"
        )
        registration = EventRegistration.objects.get(contact=self.attendee)
        TextRegistrationInformation.objects.create(
            registration=registration, field=self.field, value="Vegetarisch"
        )
        self.cancelled = G(get_user_model(), first_name="Afgemelde", last_name="Lid")
        cancelled = G(EventRegistration, event=self.event, contact=self.cancelled)
        # Saving recomputes the status, so set it directly.
        EventRegistration.objects.filter(pk=cancelled.pk).update(
            status=RegistrationStatus.CANCELLED_FINE
        )

    def url(self):
        return reverse("events:my_events_responses", kwargs={"slug": self.event.slug})

    def test_tables_split_registrations_by_status(self):
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200)
        tables = {table["key"]: table for table in response.context["tables"]}
        self.assertEqual(list(tables), ["participants", "queue", "cancellations"])
        participants = [
            row["registration"].contact for row in tables["participants"]["rows"]
        ]
        self.assertIn(self.attendee, participants)
        self.assertNotIn(self.cancelled, participants)
        self.assertEqual(
            [row["registration"].contact for row in tables["cancellations"]["rows"]],
            [self.cancelled],
        )
        self.assertContains(response, "Dieetwens")
        self.assertContains(response, "Vegetarisch")

    def test_organiser_page_links_to_the_table(self):
        response = self.client.get(
            reverse("events:my_events_event", kwargs={"slug": self.event.slug})
        )
        self.assertContains(response, self.url())

    def test_non_organizer_gets_no_access(self):
        self.client.force_login(self.attendee)
        self.assertEqual(self.client.get(self.url()).status_code, 404)


class OrganizerLinkOnEventPageTestCase(MyEventsFeatureTestCase):
    """The event page links individual organizers to the participants page."""

    def detail_url(self):
        return reverse("events:my_events_event", kwargs={"slug": self.event.slug})

    def test_organizer_sees_link_to_participants_and_pods(self):
        response = self.client.get(self.event.get_absolute_url())
        self.assertContains(response, self.detail_url())
        self.assertContains(response, "Deelnemers en POD")

    def test_other_members_see_no_link(self):
        self.client.force_login(self.attendee)
        response = self.client.get(self.event.get_absolute_url())
        self.assertNotContains(response, self.detail_url())

    def test_members_of_an_organizing_group_get_no_access(self):
        committee = G(Committee, name="Instructiecommissie", date_discontinuation=None)
        self.event_organizer.groups.add(committee)
        GroupMembership.objects.create(
            user=self.attendee,
            group=committee,
            member_since=timezone.localdate() - timedelta(days=30),
        )
        self.client.force_login(self.attendee)
        self.assertNotContains(
            self.client.get(self.event.get_absolute_url()), self.detail_url()
        )
        self.assertEqual(self.client.get(self.detail_url()).status_code, 404)


class MyEventFormResponsesTestCase(TestCase):
    """Organizers can fold out each participant's answers to the registration form."""

    def setUp(self):
        now = timezone.now()
        self.organizer = G(get_user_model())
        self.event = G(
            Event,
            title="Borrel met formulier",
            start=now + timedelta(days=7),
            end=now + timedelta(days=7, hours=2),
            registration_start=now - timedelta(days=1),
            registration_deadline=now + timedelta(days=6),
            cancelation_deadline=now + timedelta(days=6),
            category=EventCategories.LEISURE,
            published=True,
        )
        organizer = G(EventOrganizer, event=self.event)
        organizer.user.add(self.organizer)

        self.diet = G(
            RegistrationFormField,
            event=self.event,
            subject="Dieetwensen",
            type=RegistrationFormField.TEXT_FIELD,
        )
        self.car = G(
            RegistrationFormField,
            event=self.event,
            subject="Kom je met de auto?",
            type=RegistrationFormField.BOOLEAN_FIELD,
        )
        self.answered = G(
            EventRegistration,
            event=self.event,
            contact=G(get_user_model(), first_name="Ada", last_name="Antwoord"),
        )
        self.diet.set_value_for(self.answered, "Geen pinda's")
        self.car.set_value_for(self.answered, True)
        G(
            EventRegistration,
            event=self.event,
            contact=G(get_user_model(), first_name="Bram", last_name="Blanco"),
        )
        self.client.force_login(self.organizer)
        self.url = reverse("events:my_events_event", kwargs={"slug": self.event.slug})

    def test_responses_fold_out_per_participant(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<details class="fold">', count=2)
        self.assertContains(response, "Dieetwensen", count=2)
        self.assertContains(response, "Geen pinda&#x27;s")
        self.assertContains(response, "Ja")
        self.assertContains(response, "Geen antwoord", count=2)
        self.assertContains(response, "data-fold-all")

    def test_responses_are_prefetched(self):
        """The number of queries doesn't grow with the number of participants."""
        self.client.get(self.url)  # warm up the session and permission caches
        with CaptureQueriesContext(connection) as before:
            self.client.get(self.url)
        for _ in range(3):
            registration = G(
                EventRegistration, event=self.event, contact=G(get_user_model())
            )
            self.diet.set_value_for(registration, "Vegetarisch")
        with CaptureQueriesContext(connection) as after:
            self.client.get(self.url)
        self.assertEqual(len(after), len(before))

    def test_no_fold_out_without_form(self):
        self.event.registrationformfield_set.all().delete()
        response = self.client.get(self.url)
        self.assertNotContains(response, '<details class="fold">')
        self.assertNotContains(response, "data-fold-all")
        self.assertContains(response, "Ada Antwoord")


class OrganizerQueueTestCase(TestCase):
    """The organiser's event page lists the queue in the order it moves up."""

    def setUp(self):
        now = timezone.now()
        self.organizer = G(get_user_model())
        self.event = G(
            Event,
            title="Volle borrel",
            start=now + timedelta(days=7),
            end=now + timedelta(days=7, hours=2),
            registration_start=now - timedelta(days=1),
            registration_deadline=now + timedelta(days=6),
            cancelation_deadline=now + timedelta(days=6),
            category=EventCategories.LEISURE,
            capacity=1,
            published=True,
        )
        organizer = G(EventOrganizer, event=self.event)
        organizer.user.add(self.organizer)
        self.client.force_login(self.organizer)
        self.url = reverse("events:my_events_event", kwargs={"slug": self.event.slug})

    def register(self, first_name):
        """Register a new member the way they would sign up themselves."""
        return EventRegistration.objects.create(
            event=self.event,
            contact=G(get_user_model(), first_name=first_name, last_name="Wachter"),
            added_by_organizer=False,
        )

    def test_queue_is_listed_in_order_with_positions(self):
        self.register("Pim")
        first = self.register("Fenna")
        second = self.register("Gijs")
        # Saving out of order shows the queue follows sign-up time, not the pk.
        EventRegistration.objects.filter(pk=first.pk).update(
            created=second.created + timedelta(minutes=1)
        )

        response = self.client.get(self.url)

        self.assertEqual(
            [r.contact.first_name for r in response.context["queue"]], ["Gijs", "Fenna"]
        )
        self.assertEqual(
            [r.contact.first_name for r in response.context["attendees"]], ["Pim"]
        )
        self.assertContains(response, "Wachtrij")
        self.assertContains(response, "Plek 1")
        self.assertContains(response, "Plek 2")
        content = response.content.decode()
        self.assertLess(content.index("Gijs Wachter"), content.index("Fenna Wachter"))

    def test_queue_shows_form_answers(self):
        field = G(
            RegistrationFormField,
            event=self.event,
            subject="Dieetwensen",
            type=RegistrationFormField.TEXT_FIELD,
        )
        self.register("Pim")
        queued = self.register("Fenna")
        field.set_value_for(queued, "Vegetarisch")

        response = self.client.get(self.url)

        self.assertContains(response, '<details class="fold">', count=2)
        self.assertContains(response, "Vegetarisch")

    def test_empty_queue(self):
        self.register("Pim")
        response = self.client.get(self.url)
        self.assertContains(response, "Er staat niemand in de wachtrij.")

    def test_no_queue_without_capacity(self):
        self.event.capacity = None
        self.event.save()
        self.register("Pim")
        response = self.client.get(self.url)
        self.assertNotContains(response, "Wachtrij")


class RegistrationFormDraftEventTestCase(TestCase):
    """The registration form must not be reachable for draft events."""

    def setUp(self):
        now = timezone.now()
        self.event = G(
            Event,
            start=now + timedelta(days=7),
            end=now + timedelta(days=7, hours=2),
            registration_start=now - timedelta(days=1),
            registration_deadline=now + timedelta(days=6),
            cancelation_deadline=now + timedelta(days=6),
            published=False,
        )
        G(
            RegistrationFormField,
            event=self.event,
            type=RegistrationFormField.TEXT_FIELD,
            required=False,
        )
        self.member = G(get_user_model())
        self.client.force_login(self.member)

    def test_draft_event_registration_form_is_not_found(self):
        """Opening the form for a draft returns 404 and creates no registration."""
        response = self.client.get(
            reverse("events:registration", kwargs={"slug": self.event.slug})
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            EventRegistration.objects.filter(
                event=self.event, contact=self.member
            ).exists()
        )


class DraftEventVisibilityTestCase(TestCase):
    """Draft event pages and calendar entries are only shown to those allowed."""

    def setUp(self):
        now = timezone.now()
        self.event = G(
            Event,
            title="Geheime conceptactiviteit",
            start=now + timedelta(days=7),
            end=now + timedelta(days=7, hours=2),
            published=False,
        )
        self.organizer = G(get_user_model())
        G(EventOrganizer, event=self.event).user.add(self.organizer)

    def test_member_gets_404_on_draft_event_page(self):
        """A regular member cannot open a draft."""
        self.client.force_login(G(get_user_model()))
        response = self.client.get(self.event.get_absolute_url())
        self.assertEqual(response.status_code, 404)

    def test_organizer_sees_draft_event_page_marked_as_draft(self):
        """An organizer can open their draft and sees that it is unpublished."""
        self.client.force_login(self.organizer)
        response = self.client.get(self.event.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Deze activiteit is niet gepubliceerd.")

    def test_calendar_hides_draft_from_member(self):
        """The calendar data leaves drafts out for regular members."""
        self.client.force_login(G(get_user_model()))
        response = self.client.get(reverse("events:event_filler"))
        self.assertNotIn("Geheime conceptactiviteit", response.content.decode())

    def test_calendar_marks_draft_for_organizer(self):
        """The calendar data shows drafts to organizers, flagged as unpublished."""
        self.client.force_login(self.organizer)
        response = self.client.get(reverse("events:event_filler"))
        entries = {entry["title"]: entry for entry in response.json()}
        self.assertFalse(entries["Geheime conceptactiviteit"]["published"])


class MyEventReunistTagTestCase(TestCase):
    """Organizers see which participants are reünisten (alumni today)."""

    def setUp(self):
        now = timezone.now()
        self.organizer = G(get_user_model())
        self.event = G(
            Event,
            title="Reünie",
            start=now + timedelta(days=7),
            end=now + timedelta(days=7, hours=2),
            registration_start=now - timedelta(days=1),
            registration_deadline=now + timedelta(days=6),
            cancelation_deadline=now + timedelta(days=6),
            category=EventCategories.LEISURE,
            published=True,
        )
        G(EventOrganizer, event=self.event).user.add(self.organizer)
        today = timezone.localdate()
        for first_name, membership_type, start in [
            ("Otto", MembershipTypes.ALUMNUS, today - timedelta(days=30)),
            ("Lotte", MembershipTypes.ACTIVE, today - timedelta(days=30)),
            # Becomes alumnus next month: not a reünist yet.
            ("Pim", MembershipTypes.ALUMNUS, today + timedelta(days=30)),
        ]:
            user = G(get_user_model(), first_name=first_name, last_name="Test")
            Membership.objects.create(
                member=user, membership_type=membership_type, start=start
            )
            G(EventRegistration, event=self.event, contact=user)
        self.client.force_login(self.organizer)
        self.url = reverse("events:my_events_event", kwargs={"slug": self.event.slug})

    def reunisten(self, response):
        return {
            registration.contact.first_name
            for registration in response.context["attendees"]
            if registration.contact_is_reunist
        }

    def test_only_current_alumni_are_tagged(self):
        response = self.client.get(self.url)
        self.assertEqual(self.reunisten(response), {"Otto"})
        self.assertContains(response, "Reünist", count=1)

    def test_queued_reunist_is_tagged(self):
        # Full: the three participants fill it, so the next one is queued.
        self.event.capacity = 3
        self.event.save()
        user = G(get_user_model(), first_name="Wim", last_name="Wachter")
        Membership.objects.create(
            member=user,
            membership_type=MembershipTypes.ALUMNUS,
            start=timezone.localdate() - timedelta(days=30),
        )
        G(
            EventRegistration,
            event=self.event,
            contact=user,
            status=RegistrationStatus.QUEUED,
        )
        response = self.client.get(self.url)
        queued = {
            r.contact.first_name: r.contact_is_reunist
            for r in response.context["queue"]
        }
        self.assertEqual(queued, {"Wim": True})
        self.assertContains(response, "Reünist", count=2)

    def test_tag_in_fold_out_rows(self):
        G(RegistrationFormField, event=self.event, subject="Dieetwensen")
        response = self.client.get(self.url)
        self.assertContains(response, '<details class="fold">', count=3)
        self.assertContains(response, "Reünist", count=1)
