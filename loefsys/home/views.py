"""Module defining the view for the index page."""

from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy, pgettext_lazy
from django.views.generic import TemplateView, View

from loefsys.events.models import Event, EventRegistration
from loefsys.events.models.choices import RegistrationStatus
from loefsys.home.models import Announcement
from loefsys.members.models import Membership, UserSkippership
from loefsys.members.models.choices import ACTIVE_MEMBERSHIP_TYPES, MembershipTypes
from loefsys.reservations.models import ReservableType
from loefsys.reservations.models.reservation import Reservation
from loefsys.reservations.permissions import evaluable_reservations


class HomeView(View):
    """The member dashboard: next activity, things to do and what is coming up."""

    UPCOMING_LIMIT = 4

    @staticmethod
    def greeting(now) -> str:
        """Return a greeting that fits the local time of day."""
        hour = timezone.localtime(now).hour
        if hour < 6:  # noqa: PLR2004
            return _("Good night")
        if hour < 12:  # noqa: PLR2004
            return _("Good morning")
        if hour < 18:  # noqa: PLR2004
            return _("Good afternoon")
        return _("Good evening")

    def get(self, request):
        """Handle the get request for the index page."""
        now = timezone.now()
        user = request.user
        announcements = Announcement.objects.filter(
            published=True, announcement_start__lte=now, announcement_end__gte=now
        ).order_by("-announcement_start")
        events = Event.objects.visible_to(user).filter(start__gte=now).order_by("start")

        next_registration = None
        user_reservations = None
        logbook_todo: list[Reservation] = []
        skipperships: list = []
        pending_approvals: list[Reservation] | None = None
        pending_count = 0
        if user.is_authenticated:
            next_registration = (
                EventRegistration.objects.filter(
                    contact=user,
                    event__end__gte=now,
                    status__in=(RegistrationStatus.ACTIVE, RegistrationStatus.QUEUED),
                )
                .select_related("event")
                .order_by("event__start")
                .first()
            )
            user_reservations = (
                Reservation.objects.filter(user=user, end__gt=now)
                .exclude(request_status=Reservation.RequestStatus.DENIED)
                .select_related("reservable__type")
                .order_by("start")[: self.UPCOMING_LIMIT]
            )
            logbook_todo = list(
                Reservation.objects.filter(
                    user=user,
                    end__lt=now,
                    reservable__type__category=ReservableType.Category.BOAT,
                    boat_logbook__isnull=True,
                )
                .exclude(request_status=Reservation.RequestStatus.DENIED)
                .select_related("reservable")
                .order_by("-start")
            )
            skipperships = highest_skipperships(user)
            # Only the managers of a reservable get its requests as a to-do.
            pending = evaluable_reservations(user).filter(
                request_status=Reservation.RequestStatus.PENDING
            )
            # Only the first few are listed; the count covers all of them.
            pending_count = pending.count()
            pending_approvals = list(
                pending.select_related("reservable", "user").order_by("start")[
                    : self.UPCOMING_LIMIT
                ]
            )

        next_event = next_registration.event if next_registration else None
        upcoming_events = list(
            events.exclude(pk=next_event.pk) if next_event else events
        )[: self.UPCOMING_LIMIT]

        context = {
            "greeting": self.greeting(now),
            "announcements": announcements,
            "events": events,
            "upcoming_events": upcoming_events,
            "next_event": next_event,
            "next_registration": next_registration,
            "user_reservations": user_reservations,
            "logbook_todo": logbook_todo,
            "skipperships": skipperships,
            "pending_approvals": pending_approvals,
            "pending_count": pending_count,
            "todo_count": len(logbook_todo) + pending_count,
            "RequestStatus": Reservation.RequestStatus,
        }
        return render(request, "home/index.html", context)


class AssociationInformationView(TemplateView):
    """View for displaying association information page."""

    template_name = "home/association-information.html"


def _is_ancestor_of(skippership, ancestor):
    """Return whether ``ancestor`` is part of the parent chain for ``skippership``."""
    current = skippership
    while current is not None:
        if current.pk == ancestor.pk:
            return True
        current = current.parent
    return False


def highest_skipperships(user) -> list:
    """Return the user's skipperships, leaving out the ones implied by a higher one."""
    entries = list(user.user_skipperships.select_related("skippership__parent"))
    return [
        entry.skippership
        for entry in entries
        if not any(
            _is_ancestor_of(other.skippership, entry.skippership)
            for other in entries
            if other.skippership_id != entry.skippership_id
        )
    ]


#: How the skippers page groups membership types, in the order of its filters.
MEMBERSHIP_KIND_LABELS = {
    "active": gettext_lazy("Active members"),
    "passive": gettext_lazy("Passive members"),
    "alumnus": pgettext_lazy("skippers page filter", "Alumni"),
}


def current_membership_kinds(user_ids) -> dict[int, str]:
    """Return "active", "passive" or "alumnus" for users with a current membership.

    Users without a current membership record are left out; callers treat them as
    active, so missing administration never hides anyone.
    """
    kinds = {}
    for member_id, membership_type in (
        Membership.objects.current()
        .filter(member_id__in=user_ids)
        .values_list("member_id", "membership_type")
    ):
        if membership_type == MembershipTypes.ALUMNUS:
            kinds[member_id] = "alumnus"
        elif membership_type in ACTIVE_MEMBERSHIP_TYPES:
            kinds[member_id] = "active"
        else:
            kinds[member_id] = "passive"
    return kinds


class SchippersView(TemplateView):
    """View for displaying all skippers grouped by their furthest skippership.

    Checkboxes filter the list by membership: active and passive members are
    shown by default, alumni only when their box is ticked.
    """

    DEFAULT_MEMBERSHIPS = ("active", "passive")

    template_name = "home/schippers.html"

    def get_context_data(self, **kwargs):
        """Add a grouped list of skippers to the page context."""
        context = super().get_context_data(**kwargs)

        user_skipperships = list(
            UserSkippership.objects.select_related("user", "skippership").order_by(
                "user__first_name", "user__last_name", "skippership__name"
            )
        )
        membership_kinds = current_membership_kinds(
            {entry.user_id for entry in user_skipperships}
        )
        user_skipperships_by_user: dict[int, list] = {}
        for user_skippership in user_skipperships:
            user_skipperships_by_user.setdefault(user_skippership.user_id, []).append(
                user_skippership
            )

        grouped_skippers: dict[str, list] = {}
        for entries in user_skipperships_by_user.values():
            user = entries[0].user
            for entry in entries:
                if any(
                    _is_ancestor_of(other.skippership, entry.skippership)
                    for other in entries
                    if other.skippership_id != entry.skippership_id
                ):
                    continue

                grouped_skippers.setdefault(entry.skippership.name, []).append(
                    {
                        "user": user,
                        "membership": membership_kinds.get(user.pk, "active"),
                        "skippership": entry.skippership,
                        "profile_url": reverse(
                            "members:profile", kwargs={"slug": user.slug}
                        ),
                    }
                )

        skippers_by_group = []
        for group_name in sorted(grouped_skippers):
            group_entries = sorted(
                grouped_skippers[group_name],
                key=lambda entry: entry["user"].display_name.lower(),
            )
            skippers_by_group.append({"label": group_name, "schippers": group_entries})

        context["skippers_by_level"] = skippers_by_group
        # Alumni are not members any more, so the headline leaves them out.
        context["skipper_count"] = sum(
            1
            for user_id in user_skipperships_by_user
            if membership_kinds.get(user_id) != "alumnus"
        )
        context["membership_filters"] = [
            (kind, label, kind in self.DEFAULT_MEMBERSHIPS)
            for kind, label in MEMBERSHIP_KIND_LABELS.items()
        ]
        context["default_memberships"] = self.DEFAULT_MEMBERSHIPS
        context["skipper_groups"] = skippers_by_group
        return context


class SchipperschapView(TemplateView):
    """View for displaying schipperschap page."""

    template_name = "home/schipperschap.html"


class StyleguideView(TemplateView):
    """View for displaying styleguide page."""

    template_name = "home/styleguide.html"


class VereningingslidView(TemplateView):
    """View for displaying verenigingslied page."""

    template_name = "home/verenigingslied.html"
