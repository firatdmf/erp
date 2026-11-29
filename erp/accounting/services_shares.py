"""Shares that follow a capital contribution.

A book that has issued shares against capital has a share price: what the
latest such contribution was worth, divided by the shares it bought. In
that book, capital an owner puts in buys shares at that price, issued with
the contribution itself. Almaty's cash payments from Aina were recorded as
capital and left without shares, because issuing them was a second step on
another page that nobody took.

The issue is still a ShareIssuance of its own, dated to the contribution,
linked to it and attributed to whoever recorded it, so the shares page
reads as before. Correcting the contribution corrects its issue; deleting
it takes the issue away. A book that never issued shares against capital
has no price, and nothing here touches it. A new price is set the way it
always was: by an issue recorded on the shares page.
"""
from decimal import ROUND_HALF_UP, Decimal

from django.contrib.contenttypes.models import ContentType
from django.db.models import Sum

ZERO = Decimal("0")


def capital_value(capital):
    """What `capital` put into Share Capital (3000), in the book's own
    currency: the figure its posted entry credits, never recomputed."""
    from .models_ledger import JournalLine

    ct = ContentType.objects.get_for_model(capital)
    totals = JournalLine.objects.filter(
        entry__source_type=ct, entry__source_id=capital.pk, account__code="3000",
    ).aggregate(c=Sum("credit"), d=Sum("debit"))
    return (totals["c"] or ZERO) - (totals["d"] or ZERO)


def share_price(book, *, exclude_capital=None):
    """(price per share, the issuance it comes from), or (None, None).

    The latest issue made against a contribution, by date: that
    contribution's value over the shares issued for it."""
    from .models import ShareIssuance

    issues = (ShareIssuance.objects
              .filter(stakeholder__book=book, capital__isnull=False, shares__gt=0)
              .select_related("capital").order_by("-date", "-id"))
    if exclude_capital is not None and exclude_capital.pk:
        issues = issues.exclude(capital_id=exclude_capital.pk)
    for issue in issues:
        shares = (ShareIssuance.objects.filter(capital_id=issue.capital_id)
                  .aggregate(n=Sum("shares"))["n"] or 0)
        value = capital_value(issue.capital)
        if shares > 0 and value > ZERO:
            return value / Decimal(shares), issue
    return None, None


def shares_for(value, price):
    return int((value / price).quantize(Decimal("1"), ROUND_HALF_UP))


def _resize_pool(book, held_before, delta):
    """Keep the pool covering every share held. A pool that was fully
    issued stays fully issued, so a smaller contribution shrinks it too."""
    if not delta:
        return
    pool = book.total_shares or 0
    if pool == held_before:
        book.total_shares = max(pool + delta, 1)
    elif held_before + delta > pool:
        book.total_shares = held_before + delta
    else:
        return
    book.save(update_fields=["total_shares"])


def _held(book):
    from .models import StakeholderBook
    return StakeholderBook.objects.filter(book=book).aggregate(n=Sum("shares"))["n"] or 0


def sync_capital_shares(capital, *, by=None):
    """Issue, or correct, the shares `capital` buys. Call it after the
    contribution is posted. Returns the issuance, or None.

    Left alone: a book with no share price, and a contribution whose
    shares are already split across more than one issue (somebody did that
    by hand on the shares page)."""
    from .models import ShareIssuance, StakeholderBook

    linked = list(ShareIssuance.objects.filter(capital=capital).select_related("stakeholder"))
    if len(linked) > 1:
        return None
    price, source = share_price(capital.book, exclude_capital=capital)
    if price is None:
        return linked[0] if linked else None
    value = capital_value(capital)
    shares = shares_for(value, price) if value > ZERO else 0
    holding = StakeholderBook.objects.get(book=capital.book, member=capital.member)
    book = capital.book
    held_before = _held(book)
    note = (f"Issued with the contribution at {price:.7f} {book.effective_base_currency.code} "
            f"a share (the price of the issue of {source.date:%d.%m.%Y}).")

    if not linked:
        if shares <= 0:
            return None
        _resize_pool(book, held_before, shares)
        return ShareIssuance.objects.create(
            stakeholder=holding, shares=shares, date=capital.date_invested,
            reason="capital", capital=capital, created_by=by, note=note)

    issue = linked[0]
    if shares <= 0:
        remove_capital_shares(capital)
        return None
    old_holder = issue.stakeholder
    delta = shares - issue.shares
    _resize_pool(book, held_before, delta)
    issue.stakeholder, issue.shares, issue.date = holding, shares, capital.date_invested
    issue.save()
    if old_holder.pk != holding.pk:
        old_holder.recompute_shares(save=True)
    return issue


def remove_capital_shares(capital):
    """Take away the issue a contribution bought, before it is deleted.
    Its shares leave the pool with it."""
    from .models import ShareIssuance

    linked = list(ShareIssuance.objects.filter(capital=capital))
    if not linked:
        return 0
    book = capital.book
    held_before = _held(book)
    shares = sum(i.shares for i in linked)
    for issue in linked:
        issue.delete()
    _resize_pool(book, held_before, -shares)
    return shares


def share_note(book, *, capital=None):
    """The line the capital form shows, or "" in a book with no price."""
    from django.utils.translation import gettext as _

    price, source = share_price(book, exclude_capital=capital)
    if price is None:
        return ""
    return _("Saving issues shares to the contributor at %(price)s %(code)s a share "
             "(the price of the issue of %(date)s): the contribution's value "
             "divided by that, rounded to a whole share.") % {
        "price": f"{price:.7f}", "code": book.effective_base_currency.code,
        "date": source.date.strftime("%d.%m.%Y")}
