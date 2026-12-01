"""Module defining the views for events."""

import csv
from datetime import date, datetime, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import IntegrityError
from django.db.models import Count, Exists, OuterRef, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import DetailView, FormView, TemplateView

from loefsys.core.http_user_type_hint import AuthenticatedHttpRequest
from loefsys.core.templatetags.formatters import euro
from loefsys.events.exceptions import NoUserObjectError
from loefsys.events.models.feed_token import FeedToken
from loefsys.members.models import Membership
from loefsys.members.models.choices import MembershipTypes

from .exceptions import RegistrationError
from .forms import EventFieldsForm
from .models import Event, EventOrganizer, EventRegistration, RegistrationFormField
from .models.choices import EventCategories, RegistrationStatus
from .models.registration import FORM_RESPONSE_PREFETCH
from .models.registration_form_field import format_answer


class EventDetailView(LoginRequiredMixin, DetailView):
    """View for viewing an event."""

    model = Event
    template_name = "events/event.html"

    def get_queryset(self):
        """Return the events the current user may see, drafts included if allowed."""
        return Event.objects.visible_to(self.request.user)

    def get_context_data(self, **kwargs):
        """Add variables to the context.

        Returns
        -------
        The context data for the template as a dictionary wrapping:

        context.registration_active : bool
            Whether the user has an active registration for this event.
        context.queue_position : int | None
            The position in the queue of the user, if applicable.
        context.num_registrations : int
            The number of active registrations for this event.
        context.registration_disabled : bool
            Whether the registration button should be disabled.
        context.can_view_attendees : bool
            Whether the current user is allowed to see the attendee list.
        context.attendees : QuerySet[EventRegistration] | None
            The active registrations for this event, if the user has permission.
        """
        user_registration = self.get_registration_for_current_user()
        can_view_attendees = self.request.user.has_perm("events.view_eventregistration")

        try:
            organizer = self.object.eventorganizer
        except EventOrganizer.DoesNotExist:
            organizer = None

        return super().get_context_data(**kwargs) | {
            "registration_active": user_registration is not None,
            "user_registration": user_registration,
            "queue_position": user_registration.get_queue_position
            if user_registration
            else None,
            "num_registrations": self.object.eventregistration_set.active().count(),
            "registration_button_text": self.get_registration_button_text(
                user_registration
            ),
            "registration_disabled": self.get_registration_disabled(user_registration),
            "registration_disabled_reason": self.get_registration_disabled_reason(
                user_registration
            ),
            "can_view_attendees": can_view_attendees,
            "attendees": (
                self.object.eventregistration_set.active().select_related("contact")
                if can_view_attendees
                else None
            ),
            "registration_form": self.get_registration_form(user_registration),
            "show_registration_modal": self.request.GET.get("show_registration_modal")
            == "1",
            "organizer": organizer,
            # Only individually added organizers see the participants' details.
            "is_organizer": organizer is not None
            and organizer.user.filter(pk=self.request.user.pk).exists(),
            "is_training": self.object.category == EventCategories.TRAINING,
        }

    def post(self, request, *_args, **_kwargs):
        """Handle the post request for the event view."""
        self.object = self.get_object()
        action = request.POST.get("action")
        if action == "register":
            if self.object.has_form_fields:
                return redirect(
                    f"{self.object.get_absolute_url()}?show_registration_modal=1"
                )
            self.create_registration(request.user)
        elif action == "cancel":
            self.cancel_registration(request)

        return redirect(self.object)

    def create_registration(self, user):
        """Create a registration for the current user and event."""
        if self.object.registrations_open():
            try:
                register = EventRegistration(
                    event=self.object,
                    contact=user,
                    price_at_registration=self.object.price,
                    fine_at_registration=self.object.fine,
                    costs_paid=0.00,
                )
                register.save()
            except IntegrityError:
                print("Registration already exists")

    def cancel_registration(self, request):
        """Cancel the registration for the current user and event."""
        event = self.get_object()
        if not event.can_cancel_registration():
            return

        if (
            event.cancellation_fine_required()
            and request.POST.get("fine-consent") is None
        ):
            return

        self.get_registration_for_current_user().cancel()

    def get_registration_for_current_user(self):
        """Get active registrations for logged in user."""
        return (
            self.object.eventregistration_set.for_user(self.request.user)
            .filter(
                Q(status=RegistrationStatus.ACTIVE)
                | Q(status=RegistrationStatus.QUEUED)
            )
            .last()
        )

    def get_registration_form(self, registration=None):
        """Create the form for additional event registration fields."""
        if not self.object.has_form_fields:
            return None

        return EventFieldsForm(
            form_fields=[
                (
                    field.pk,
                    {
                        "subject": field.subject,
                        "type": field.type,
                        "description": field.description,
                        "required": field.required,
                        "default": field.default,
                        "value": field.get_value_for(registration)
                        if registration is not None
                        else None,
                    },
                )
                for field in self.object.registrationformfield_set.all()
            ]
        )

    def get_registration_button_text(
        self, registration: EventRegistration | None
    ) -> str:
        """Determine the text for the registration button for user and event status."""
        obj = self.object
        text = _("Register")  # Default text for users without registration
        if registration:
            if registration.get_queue_position is not None:
                text = _("Leave queue")
            elif not obj.can_cancel_registration():
                text = _("Cannot cancel")
            elif obj.cancellation_fine_required():
                text = (
                    _("Cancel (%(fine)s fine)") % {"fine": euro(obj.fine)}
                    if obj.fine
                    else _("Cancel registration")
                )
            elif obj.cancelation_window_open():
                text = _("Cancel registration")
            else:
                text = _("Cannot cancel")
        elif not obj.registrations_open():
            if obj.registration_start and timezone.now() < obj.registration_start:
                text = _("Register from %(date)s") % {
                    "date": date_format(
                        timezone.localtime(obj.registration_start), "DATETIME_FORMAT"
                    )
                }
            else:
                text = _("Registrations closed")
        elif obj.max_capacity_reached():
            text = _("Join queue")
        else:
            text = _("Register")

        return text

    def get_registration_disabled(self, registration: EventRegistration | None) -> bool:
        """Determine whether the registration button should be disabled."""
        if registration is not None:
            return not self.object.can_cancel_registration()

        return not self.object.registrations_open()

    def get_registration_disabled_reason(
        self, registration: EventRegistration | None
    ) -> str:
        """Return the reason why registration is disabled."""
        obj = self.object
        reason = ""

        if registration is not None:
            if not obj.can_cancel_registration():
                reason = _("Cancelling is no longer possible.")
            elif obj.cancellation_fine_required():
                reason = _("Cancelling may result in a fine.")
            else:
                reason = ""
        elif not obj.published:
            reason = _(
                "Registrations are not open because this event has not been published."
            )
        elif obj.registrations_open():
            reason = ""
        elif (
            obj.registration_start is not None
            and timezone.now() < obj.registration_start
        ):
            reason = _("Registration opens on %(date)s.") % {
                "date": date_format(
                    timezone.localtime(obj.registration_start), "DATETIME_FORMAT"
                )
            }
        elif timezone.now() > obj.registration_deadline:
            reason = _("Registrations closed on %(date)s.") % {
                "date": date_format(
                    timezone.localtime(obj.registration_deadline), "DATETIME_FORMAT"
                )
            }
        else:
            reason = _("Registrations are currently closed.")

        return reason


class RegistrationFormView(LoginRequiredMixin, FormView):
    """View for the registration form."""

    template_name = "events/registration_form.html"
    form_class = EventFieldsForm
    event: Event
    success_url = None

    def __get_registration(self, event, contact):
        """Get the registration for the event and contact.

        Used for updating the registration when additional form fields are filled out.
        This function only retrieves active or queued registrations.
        """
        try:
            registration = EventRegistration.objects.get(
                Q(status=RegistrationStatus.ACTIVE)
                | Q(status=RegistrationStatus.QUEUED),
                event=event,
                contact=contact,
            )
        except EventRegistration.DoesNotExist:
            registration = EventRegistration(
                event=event,
                contact=contact,
                price_at_registration=event.price,
                fine_at_registration=event.fine,
                costs_paid=0.00,
            )
            registration.save()
            return registration
        except EventRegistration.MultipleObjectsReturned as error:
            raise RegistrationError(
                _("Unable to find the right registration.")
            ) from error

        return registration

    def get_form_kwargs(self):
        """Get form keyword arguments."""
        kwargs = super().get_form_kwargs()
        contact = self.request.user
        registration = self.__get_registration(self.event, contact)

        kwargs["form_fields"] = [
            (
                field.pk,
                {
                    "subject": field.subject,
                    "type": field.type,
                    "description": field.description,
                    "required": field.required,
                    "default": field.default,
                    "value": field.get_value_for(registration),
                },
            )
            for field in self.event.registrationformfield_set.all()
        ]

        return kwargs

    def form_valid(self, form):
        """Handle valid form."""
        values = form.field_values()
        registration = self.__get_registration(self.event, self.request.user)

        for field_id, field_value in values:
            field = RegistrationFormField.objects.get(id=field_id)
            field.set_value_for(registration, field_value)

        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        """Add the event and registration form to the template context."""
        context = super().get_context_data(**kwargs)
        context["event"] = self.event
        return context

    def dispatch(self, request, *args, **kwargs):
        """Return the proper response to a request."""
        self.event = get_object_or_404(Event, slug=self.kwargs["slug"], published=True)
        self.success_url = self.event.get_absolute_url()
        if self.event.has_form_fields:
            return super().dispatch(request, *args, **kwargs)

        return redirect(self.success_url)


class CalendarView(LoginRequiredMixin, TemplateView):
    """View for displaying the event calendar."""

    template_name = "events/calendar.html"

    def get_context_data(self, **kwargs):
        """Add the categories for the colour legend."""
        context = super().get_context_data(**kwargs)
        context["categories"] = [
            (category.name.lower(), category.label) for category in EventCategories
        ]
        return context


class EventFillerView(View):
    """View for the event filler."""

    @staticmethod
    def category_class(event) -> str:
        """Return the ``.cat-<key>`` class that colours an event in the calendar."""
        try:
            return f"cat-{EventCategories(event.category).name.lower()}"
        except ValueError:
            return "cat-other"

    @staticmethod
    def requested_dates(request) -> tuple[date, date]:
        """Return the first and last day the calendar asks events for.

        FullCalendar sends ``start`` and ``end`` (exclusive) for the dates it shows.
        Without them, fall back to the coming year. The range is capped at a year.
        """
        today = timezone.localdate()

        def parse(value: str | None) -> date | None:
            try:
                return date.fromisoformat(value[:10]) if value else None
            except ValueError:
                return None

        first = parse(request.GET.get("start")) or today
        end = parse(request.GET.get("end"))
        last = end - timedelta(days=1) if end else first + timedelta(days=364)
        return first, min(max(first, last), first + timedelta(days=364))

    @staticmethod
    def birthdays_between(birthday: date, first: date, last: date) -> list[date]:
        """Return the days from ``first`` to ``last`` that are ``birthday``.

        In years without 29 February, a birthday on that day falls on 28 February.
        """
        days = []
        for year in range(first.year, last.year + 1):
            try:
                day = birthday.replace(year=year)
            except ValueError:
                day = date(year, 2, 28)
            if first <= day <= last:
                days.append(day)
        return days

    @staticmethod
    def status(event) -> dict[str, str] | None:
        """Return the status chip for an event, like ``<c-event-status>`` shows it.

        Needs ``event.active_registrations``, the number of active registrations.
        """
        if event.capacity is not None and event.capacity <= event.active_registrations:
            return {"kind": "bad", "label": _("Full")}
        if event.registrations_open():
            return {"kind": "info", "label": _("Registration open")}
        return None

    def get(self, request):
        """Get the events for the calendar."""
        show_birthdays = request.GET.get("show_birthdays", "0") in {"1", "true", "True"}
        data = []

        # distinct=True: visible_to() can join organisers, which repeats rows.
        events = Event.objects.visible_to(request.user).annotate(
            active_registrations=Count(
                "eventregistration",
                filter=Q(eventregistration__status=RegistrationStatus.ACTIVE),
                distinct=True,
            )
        )
        for event in events:
            data.append(
                {
                    "title": event.title,
                    # Naive Amsterdam wall-clock times; the calendar is set to the
                    # Europe/Amsterdam time zone so they show the same everywhere.
                    "start": timezone.localtime(event.start)
                    .replace(tzinfo=None)
                    .isoformat(),
                    "end": timezone.localtime(event.end)
                    .replace(tzinfo=None)
                    .isoformat(),
                    "url": event.get_absolute_url(),
                    "picture_url": (
                        event.picture.url
                        if getattr(event, "picture", None)
                        and getattr(event.picture, "url", None)
                        else None
                    ),
                    "location": event.location,
                    "category": event.get_category_display(),
                    "classNames": [self.category_class(event)]
                    + ([] if event.published else ["is-unpublished"]),
                    "published": event.published,
                    "status": self.status(event),
                }
            )

        if show_birthdays:
            first, last = self.requested_dates(request)
            user_model = get_user_model()
            for user in user_model.objects.filter(
                birthday__isnull=False, show_birthday=True
            ):
                if user.birthday is None:
                    continue
                for day in self.birthdays_between(user.birthday, first, last):
                    data.append(
                        {
                            "title": _("%(name)s - Birthday")
                            % {"name": user.display_name},
                            "start": day.isoformat(),
                            "end": (day + timedelta(days=1)).isoformat(),
                            "allDay": True,
                            "url": reverse(
                                "members:profile", kwargs={"slug": user.slug}
                            ),
                            "classNames": ["cat-birthday"],
                        }
                    )

        return JsonResponse(data, safe=False)


class EventFeedView(TemplateView, LoginRequiredMixin):
    """View for the event feed."""

    template_name = "events/event_feed.html"

    def get_context_data(self, **kwargs):
        """Get the event feed."""
        context = super().get_context_data(**kwargs)
        if not self.request.user:
            raise NoUserObjectError(
                "There is no user logged in. If you are a superuser, please make an "
                "account first."
            )
        token = FeedToken.objects.get_or_create(user=self.request.user)[0].token
        context["registered_event_feed"] = (
            f"{reverse('events:registered_event_feed')}?u={token}"
        )
        context["other_event_feed"] = f"{reverse('events:other_event_feed')}?u={token}"

        return context


class MyEventsView(LoginRequiredMixin, TemplateView):
    """View for listing the current user's organized events."""

    request: AuthenticatedHttpRequest

    template_name = "events/my_events.html"

    #: How long after its end an event moves from the active list to the archive.
    archive_after = timedelta(days=1)

    @classmethod
    def _is_recent_event(cls, event, now=None):
        """Return whether an event should remain in the active organizer list."""
        now = now or timezone.now()
        return event.end >= now - cls.archive_after

    def get_context_data(self, **kwargs):
        """Return context containing organized events, split into recent and archive."""
        context = super().get_context_data(**kwargs)
        all_events = (
            Event.objects.filter(eventorganizer__user=self.request.user)
            .distinct()
            .order_by("-start")
        )
        now = timezone.now()
        recent_events = []
        archive_events = []
        for event in all_events:
            if self._is_recent_event(event, now):
                recent_events.append(event)
            else:
                archive_events.append(event)

        is_archive_view = self.request.GET.get("view") == "archive"
        context["events"] = archive_events if is_archive_view else recent_events
        context["recent_events"] = recent_events
        context["archive_events"] = archive_events
        context["is_archive_view"] = is_archive_view
        context["archive_days"] = self.archive_after.days
        return context


#: Whether a registration's contact is a reünist: an alumnus today.
REUNIST = Exists(
    Membership.objects.current().filter(
        member=OuterRef("contact"), membership_type=MembershipTypes.ALUMNUS
    )
)


class MyEventOrganizerDetailView(LoginRequiredMixin, DetailView):
    """View for organizers to inspect their own event registrations."""

    request: AuthenticatedHttpRequest

    model = Event
    template_name = "events/my_event_detail.html"
    context_object_name = "event"

    def get_queryset(self):
        """Return events organized by the current user for this view."""
        return Event.objects.filter(eventorganizer__user=self.request.user)

    def get_context_data(self, **kwargs):
        """Return context with event details and attendees."""
        context = super().get_context_data(**kwargs)
        context["event_page_url"] = self.object.get_absolute_url()
        registrations = self.object.eventregistration_set

        def with_details(queryset):
            return (
                queryset.select_related("contact", "event")
                .prefetch_related(*FORM_RESPONSE_PREFETCH)
                .annotate(contact_is_reunist=REUNIST)
            )

        context["attendees"] = with_details(registrations.active())
        # Same order as Event.fill_from_queue, so position 1 is the next one in.
        context["queue"] = with_details(registrations.queued().order_by("created"))
        # Most recent first; a cancelled registration is not edited afterwards, so
        # `modified` is when it was cancelled.
        context["cancellations"] = with_details(
            registrations.cancelled().order_by("-modified")
        )
        context["has_form"] = self.object.has_form_fields
        context["registration_statuses"] = RegistrationStatus
        # Temporary, while the layouts are under review: ?layout=top|side|tabs.
        context["layout"] = self.request.GET.get("layout", "top")
        context["event_categories"] = EventCategories
        context["training_event"] = self.object.category == EventCategories.TRAINING
        return context


class MyEventResponsesView(MyEventOrganizerDetailView):
    """All registrations of an organiser's event as one table of form answers.

    ``?format=csv`` downloads the same table.
    """

    template_name = "events/my_event_responses.html"

    def get_context_data(self, **kwargs):
        """Return context with one row per registration and a summary per field."""
        context = super().get_context_data(**kwargs)
        fields = list(self.object.registrationformfield_set.all())
        groups = (
            ("active", _("Participant"), context["attendees"]),
            ("queued", _("In queue"), context["queue"]),
            ("cancelled", _("Cancelled"), context["cancellations"]),
        )
        rows = []
        for status, status_label, registrations in groups:
            for position, registration in enumerate(registrations, start=1):
                answers = [
                    {
                        "value": value,
                        "text": format_answer(value),
                        "sort": answer_sort_key(value),
                    }
                    for _field, value in registration.form_fields
                ]
                rows.append(
                    {
                        "registration": registration,
                        "status": status,
                        "status_label": status_label,
                        "position": position if status == "queued" else None,
                        "answers": answers,
                    }
                )
        context["fields"] = fields
        context["rows"] = rows
        context["summaries"] = [
            summarise_answers(
                field,
                [
                    row["answers"][i]["value"]
                    for row in rows
                    if row["status"] == "active"
                ],
            )
            for i, field in enumerate(fields)
        ]
        context["my_event_url"] = reverse(
            "events:my_events_event", kwargs={"slug": self.object.slug}
        )
        return context

    def render_to_response(self, context, **response_kwargs):
        """Return the table as CSV when asked for, otherwise as a page."""
        if self.request.GET.get("format") != "csv":
            return super().render_to_response(context, **response_kwargs)
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="{self.object.slug}.csv"'
        )
        response.write("﻿")  # So Excel reads the file as UTF-8.
        writer = csv.writer(response)
        writer.writerow(
            [
                _("Name"),
                _("Email"),
                _("Status"),
                _("Registered"),
                *[field.subject for field in context["fields"]],
            ]
        )
        for row in context["rows"]:
            registration = row["registration"]
            writer.writerow(
                [
                    registration.contact.display_name,
                    registration.contact.email,
                    row["status_label"],
                    date_format(
                        timezone.localtime(registration.created), "DATETIME_FORMAT"
                    ),
                    *[answer["text"] for answer in row["answers"]],
                ]
            )
        return response


def answer_sort_key(value) -> str:
    """Return a key that sorts answers of one field sensibly as text.

    Numbers are zero-padded and dates are ISO formatted, so a plain string
    comparison in the browser orders them correctly. Unanswered sorts last.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return f"{value + 10**12:013d}"
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value).casefold()


def summarise_answers(field, values) -> dict:
    """Summarise the participants' answers to ``field`` for the overview tiles."""
    answered = [value for value in values if value not in (None, "")]
    summary = {"field": field, "answered": len(answered), "total": len(values)}
    if field.type == field.BOOLEAN_FIELD:
        summary["yes"] = sum(1 for value in answered if value is True)
        summary["no"] = sum(1 for value in answered if value is False)
    elif field.type == field.INTEGER_FIELD:
        summary["sum"] = sum(answered)
    return summary
