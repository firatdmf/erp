"""The month a list page shows, read from `?month=`.

Lists that grow every day open on this month, the way the orders list
does: `?month=2026-09` names another month, `?month=all` lifts the limit,
and anything else — nothing at all, or a value that is not a month — is
this month.
"""
import datetime

from django.utils import timezone


def month_from_request(request):
    """The first day of the asked-for month, or None for all time."""
    raw = (request.GET.get("month") or "").strip()
    if raw == "all":
        return None
    try:
        return datetime.datetime.strptime(raw, "%Y-%m").date()
    except ValueError:
        return this_month()


def this_month():
    return timezone.localdate().replace(day=1)


def next_month(month):
    return (month + datetime.timedelta(days=32)).replace(day=1)


def previous_month(month):
    return (month - datetime.timedelta(days=1)).replace(day=1)


def month_param(month):
    """What `?month=` carries for a month: nothing for this month (the
    default), "all" for all time, else YYYY-MM."""
    if month is None:
        return "all"
    if month == this_month():
        return ""
    return month.strftime("%Y-%m")
