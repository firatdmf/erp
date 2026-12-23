"""Correcting the day an order was completed.

Completing an order stamps the moment the button was pressed, which is not
always the day the goods left. A book admin (cancel_approval.is_book_admin)
may put the right day on it, and everything dated by the completion goes
with it: the sale on the customer's account, and the stock cut and its cost
in the ledger. Only days move — what the order bills, the rate it was
stamped with and what the goods cost all stay as they were. Money received
keeps its own date.

A split order was completed once, so all its halves move together.
"""
from datetime import datetime, time

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from .cancel_approval import is_book_admin
from .models import StockMovement
from .split_orders import split_halves


class CompletedDateError(Exception):
    """The day can't be taken; the message says why."""


def _completed_halves(order):
    from .views_warehouse import SHIPPED_CLASS
    # The caller's own instance stands in for its row, so it sees the change.
    halves = [order if half.pk == order.pk else half for half in split_halves(order)]
    return [half for half in halves if half.status in SHIPPED_CLASS]


def _completed_at(halves):
    return next((half.shipped_at for half in halves if half.shipped_at), None)


def can_change(user, order):
    return bool(_completed_halves(order)) and is_book_admin(user, order)


def new_day(order, typed, user):
    """The day `typed` (YYYY-MM-DD) moves the order's completion to, or
    None when it is the day it already has. Raises CompletedDateError when
    it can't be taken. Writes nothing."""
    from accounting.services_accounts import _order_movements

    try:
        day = parse_date((typed or "").strip())
    except ValueError:
        day = None
    halves = _completed_halves(order)
    at = _completed_at(halves)
    if day is not None and at is not None and day == timezone.localdate(at):
        return None
    if not can_change(user, order):
        raise CompletedDateError(_("Only an admin of the order's book can change its completed date."))
    if day is None:
        raise CompletedDateError(_("Enter a valid completed date."))
    if day > timezone.localdate():
        raise CompletedDateError(_("The completed date can't be in the future."))
    # A sale taken back on a later day stays in the books, so the one that
    # stands now can't be dated before it: the goods would be sold twice.
    taken_back = [row.date for half in halves
                  for row in _order_movements(half).filter(movement_type="return_sale")]
    if taken_back and day < max(taken_back):
        raise CompletedDateError(
            _("This order was re-opened on %(date)s and completed again, so its completed "
              "date can't be before that.") % {"date": date_format(max(taken_back), "d M Y")})
    return day


@transaction.atomic
def change(order, day):
    """Move the order's completion to `day` — one new_day has passed."""
    from .audit import log_change

    halves = _completed_halves(order)
    was = _completed_at(halves)
    clock = timezone.localtime(was).time() if was else time(12)
    at = min(timezone.make_aware(datetime.combine(day, clock)), timezone.now())
    for half in halves:
        half.shipped_at = at
        half.save(update_fields=["shipped_at", "updated_at"])
        _move_sale(half, day)
        _move_stock(half, at, day)
    log_change(order, "field", field="completed_date",
               old=timezone.localdate(was).isoformat() if was else None, new=day.isoformat())


def _move_sale(order, day):
    from accounting.services_accounts import _order_movement

    sale = _order_movement(order)
    if sale is not None and sale.date != day:
        sale.date = day
        sale.save()  # its ledger entry and any mirror follow the save


def _move_stock(order, at, day):
    """The cuts that stand: those made since the order last came back."""
    from accounting.models_ledger import JournalEntry

    moves = StockMovement.objects.filter(order=order)
    back = moves.filter(movement_type="in").order_by("-pk").values_list("pk", flat=True).first()
    cuts = list(moves.filter(movement_type="out", pk__gt=back or 0).values_list("pk", flat=True))
    StockMovement.objects.filter(pk__in=cuts).update(created_at=at)
    order.stock_reservations.filter(consumed=True).update(consumed_at=at)
    # The entries are re-dated, not posted again: posting again would take
    # the items' cost of today.
    JournalEntry.objects.filter(
        source_type=ContentType.objects.get_for_model(StockMovement),
        source_id__in=cuts).update(date=day)
