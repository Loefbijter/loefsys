"""Change history of event registrations, see :mod:`loefsys.core.history`."""

from collections.abc import Iterator
from contextlib import contextmanager

from django.utils.translation import gettext_noop

from loefsys.core import history

from .models import Event


@contextmanager
def logged_queue_promotions(user, event: Event) -> Iterator[None]:
    """Log the queued registrations that get a place during the ``with`` block.

    Places open up when someone cancels or when the event's capacity is raised, and
    :meth:`.Event.fill_from_queue` then moves queued registrations up without
    saving them one by one. The promotions are logged as done by ``user``, whose
    change opened up the places.
    """
    queued = set(event.eventregistration_set.queued().values_list("pk", flat=True))
    yield
    if not queued:
        return
    promoted = event.eventregistration_set.active().filter(pk__in=queued)
    message = [history.note(gettext_noop("Moved up from the queue."))]
    for registration in promoted.select_related("event", "contact"):
        history.log_change(user, registration, message)
