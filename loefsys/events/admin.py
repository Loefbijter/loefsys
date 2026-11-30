"""
Admin configuration for the events module.

This module defines the admin interfaces for managing events and event registrations.
"""

from typing import ClassVar

from django import forms
from django.contrib import admin
from django.db.models.fields import BLANK_CHOICE_DASH
from django.template.loader import render_to_string
from django.utils.translation import gettext_lazy as _

from loefsys.admin_helpers import ExportableModelAdmin

from .history import logged_queue_promotions
from .models import Event, EventOrganizer, EventRegistration, RegistrationFormField
from .models.choices import RegistrationStatus
from .models.registration import FORM_RESPONSE_PREFETCH
from .permissions import allowed_categories


def render_form_response(registration, *, open_=False):
    """Render the answers a registration gave to the event's registration form."""
    return render_to_string(
        "events/admin/form_response.html",
        {"answers": registration.form_fields, "open": open_},
    )


class RegistrationFormInline(admin.TabularInline):
    """Inline admin interface for the questions of an event's registration form."""

    model = RegistrationFormField
    extra = 0


class EventOrganizerInline(admin.TabularInline):
    """Inline admin interface for event organizers."""

    model = EventOrganizer
    filter_horizontal = ("groups", "user")
    extra = 1

    def get_fields(self, request, obj=None):
        """Hide the individual organizers from admins who can't view members.

        The widget for picking individual organizers lists every member, which
        activity managers are not supposed to see.
        """
        fields = super().get_fields(request, obj)
        if request.user.has_perm("members.view_user"):
            return fields
        return [field for field in fields if field != "user"]


class EventRegistrationInline(admin.TabularInline):
    """Read-only list of the people registered for an event.

    Only the name, email address and phone number of each registered person are
    shown, so that activity managers can contact participants without getting
    access to the rest of their member data. When the event has a registration
    form, each row can also be folded out to show the answers given.
    """

    model = EventRegistration
    fields = ("contact_name", "contact_email", "contact_phone", "status")
    readonly_fields = fields
    extra = 0
    can_delete = False
    show_change_link = False
    verbose_name = _("Registration")
    verbose_name_plural = _("Registrations")

    def get_fields(self, request, obj=None):
        """Add the form response column for events with a registration form."""
        fields = super().get_fields(request, obj)
        if obj is not None and obj.has_form_fields:
            return [*fields, "form_response"]
        return fields

    def get_readonly_fields(self, request, obj=None):
        """Keep every column read-only, the form response included."""
        return self.get_fields(request, obj)

    def get_queryset(self, request):
        """Return the registrations with their contact and form answers."""
        return (
            super()
            .get_queryset(request)
            .select_related("contact", "event")
            .prefetch_related(*FORM_RESPONSE_PREFETCH)
        )

    def has_view_permission(self, request, obj=None):  # noqa: ARG002
        """Allow everyone who can view the event to see its registrations."""
        return request.user.has_perm("events.view_event") or request.user.has_perm(
            "events.change_event"
        )

    def has_add_permission(self, request, obj=None):  # noqa: ARG002
        """Registrations are made by members themselves, not in this inline."""
        return False

    def has_change_permission(self, request, obj=None):  # noqa: ARG002
        """Keep the registration list read-only."""
        return False

    def has_delete_permission(self, request, obj=None):  # noqa: ARG002
        """Keep the registration list read-only."""
        return False

    @admin.display(description=_("Name"))
    def contact_name(self, registration):
        """Return the full name of the registered person."""
        contact = registration.contact
        return f"{contact.first_name} {contact.last_name}".strip() if contact else "-"

    @admin.display(description=_("Email"))
    def contact_email(self, registration):
        """Return the email address of the registered person."""
        return registration.contact.email if registration.contact else "-"

    @admin.display(description=_("Phone number"))
    def contact_phone(self, registration):
        """Return the phone number of the registered person."""
        contact = registration.contact
        return str(contact.phone_number) if contact and contact.phone_number else "-"

    @admin.display(description=_("Form response"))
    def form_response(self, registration):
        """Return the answers to the registration form, folded away."""
        return render_form_response(registration)


class AddRegistrationForm(forms.ModelForm):
    """Form for an organizer to add a member to an event.

    Attributes
    ----------
    prepaid : bool
        Marks the full price of the event as paid, whatever the price turns out to be.
    """

    prepaid = forms.BooleanField(
        required=False,
        label=_("Pre-paid"),
        help_text=_("The member has already paid the full price."),
    )

    class Meta:
        model = EventRegistration
        fields = ("contact", "prepaid", "costs_paid")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["contact"].required = True
        self.fields["costs_paid"].required = False

    def clean_contact(self):
        """Refuse members that already have a place or a spot in the queue."""
        contact = self.cleaned_data["contact"]
        event = self.instance.event if self.instance.event_id else None
        if event is not None and (
            EventRegistration.objects.filter(event=event, contact=contact)
            .filter(status__in=(RegistrationStatus.ACTIVE, RegistrationStatus.QUEUED))
            .exists()
        ):
            raise forms.ValidationError(
                _("This member is already registered for this event.")
            )
        return contact

    def save(self, commit=True):
        """Mark the registration as added by an organizer and apply pre-payment."""
        registration = super().save(commit=False)
        registration.added_by_organizer = True
        if self.cleaned_data["prepaid"]:
            registration.costs_paid = registration.event.price
        if commit:
            registration.save()
        return registration


class AddRegistrationInline(admin.TabularInline):
    """Inline admin interface for adding members to an event.

    Members added here get a place that counts towards the capacity of the event, even
    before registration opens or when the event is full. They are shown in the
    attendee list like members who signed up themselves, and still have to fill in the
    registration form and can cancel like everyone else.

    Existing registrations are listed by :class:`EventRegistrationInline`, so this only
    ever shows empty rows.
    """

    model = EventRegistration
    form = AddRegistrationForm
    extra = 1
    can_delete = False
    verbose_name = _("Member to add")
    verbose_name_plural = _("Add members")

    def get_queryset(self, request):
        """Never list existing registrations, they can't be changed here."""
        return super().get_queryset(request).none()

    def has_view_permission(self, request, obj=None):  # noqa: ARG002
        """Registrations are listed by the other inline, this one only adds."""
        return False

    def has_change_permission(self, request, obj=None):  # noqa: ARG002
        """Registrations can only be added, not changed."""
        return False

    def has_delete_permission(self, request, obj=None):  # noqa: ARG002
        """Registrations can only be added, not removed."""
        return False

    def has_add_permission(self, request, obj=None):
        """Only allow adding members to events in categories the user may manage."""
        return super().has_add_permission(request, obj) and (
            obj is None or obj.category in allowed_categories(request.user)
        )


@admin.register(Event)
class EventAdmin(ExportableModelAdmin):
    """Admin interface for the fields of the event class."""

    fields = (
        "title",
        "description",
        "picture",
        "start",
        "end",
        "registration_start",
        "registration_deadline",
        "cancelation_deadline",
        "price",
        "fine",
        "capacity",
        "location",
        "category",
        "published",
    )
    inlines: ClassVar[list[type]] = [
        RegistrationFormInline,
        EventOrganizerInline,
        EventRegistrationInline,
        AddRegistrationInline,
    ]

    def get_queryset(self, request):
        """Only show events in categories the user is allowed to manage."""
        return (
            super()
            .get_queryset(request)
            .filter(category__in=allowed_categories(request.user))
        )

    def has_add_permission(self, request):
        """Only allow adding events when the user may manage some category."""
        return super().has_add_permission(request) and bool(
            allowed_categories(request.user)
        )

    def has_change_permission(self, request, obj=None):
        """Only allow changing events in categories the user may manage."""
        return super().has_change_permission(request, obj) and (
            obj is None or obj.category in allowed_categories(request.user)
        )

    def has_delete_permission(self, request, obj=None):
        """Only allow deleting events in categories the user may manage."""
        return super().has_delete_permission(request, obj) and (
            obj is None or obj.category in allowed_categories(request.user)
        )

    def save_model(self, request, obj, form, change):
        """Log the registrations that move up from the queue as the event is saved.

        Raising or clearing the capacity gives queued registrations a place, see
        :meth:`.Event.fill_from_queue`.
        """
        if not change:
            super().save_model(request, obj, form, change)
            return
        with logged_queue_promotions(request.user, obj):
            super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        """Make whoever creates an event one of its organizers.

        Activity managers can't pick individual organizers, so without this an
        event they create wouldn't show up under their own events.
        """
        super().save_related(request, form, formsets, change)
        if not change:
            organizer, _created = EventOrganizer.objects.get_or_create(
                event=form.instance
            )
            organizer.user.add(request.user)

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        """Limit the category choices to the categories the user may manage."""
        if db_field.name == "category":
            allowed = allowed_categories(request.user)
            kwargs["choices"] = BLANK_CHOICE_DASH + [
                (category.value, category.label) for category in allowed
            ]
        return super().formfield_for_choice_field(db_field, request, **kwargs)


@admin.register(EventRegistration)
class EventRegistrationAdmin(ExportableModelAdmin):
    """Admin interface for managing event registrations."""

    list_display = ("__str__", "status")
    readonly_fields = ("form_response",)

    @admin.display(description=_("Form response"))
    def form_response(self, registration):
        """Return the answers this registration gave to the registration form."""
        return render_form_response(registration, open_=True)
