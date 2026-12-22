"""The customer's balance, as an order sheet prints it under its total.

    Previous balance           $403.44
    This order               $3,899.36
    Since this order
        Payment received · 16 Dec 2026    -$2,000.00
    Balance due              $2,302.80

"Previous" is what the customer owed just before the order went onto the
account: the balance the account page shows on the row above its sale.
What came after the sale — payments, later orders — is listed one line
each under "Since this order", so the sheet still ends at what they owe
today. Folded into "previous" it showed a customer who owed 403.44 and
then paid 2,000.00 as having been in credit before they bought anything.

A sale only reaches the account when the order ships (see
accounting.services_accounts.post_order_movement). An open order has no
sale there yet, so everything on the account came before it, payments
taken against it included, and there is nothing to list. Several orders
on one sheet count from the first of them to ship. The orders' own sale
rows are in neither part: "This order" is them.

"Previous" is what the customer owes across every book the person
printing may see, not only the book the order bills: the customer owes
the business, and a sheet quoting Laleli's account alone tells them a
figure that leaves their Ergene debt out. The sheet prints the sum
alone, naming no book — the customer owes one business, and a
white-label sheet would say who sent it; `books` carries the parts for
anyone who wants them. Books the person cannot see are not counted; with nobody printing (no member) only the accounts the orders
bill are counted.

One block per currency: accounts are added only when they are kept in
the same currency, since a balance converted at today's rate is not what
the customer owes in either. A block with none of the sheet's orders in
it is not printed — "This order" would read 0.00 under it.

Figures are in the account's currency — what the customer owes is stated
in what they are billed in. An order priced in another currency is
converted into it; where no rate can be had the block is left out
rather than printed with a wrong figure in it.

Nothing prints when nothing was owed before and nothing came since (the
block would only repeat the total above it), nor for a balance that comes to zero, nor
for an order with no customer on it: a walk-in sale posts to the shared
retail account, whose balance is the shop's, not the person holding the
sheet.
"""
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils.translation import gettext as _

CENT = Decimal("0.01")


def _has_customer(order):
    return bool(order.contact_id or order.company_id or order.web_client_id)


def _base_currency():
    from accounting.models import CurrencyCategory
    code = getattr(settings, "BASE_CURRENCY_CODE", "USD")
    return CurrencyCategory.objects.filter(code=code).first()


def _in_account_currency(order, amount, currency, base_code):
    """`amount` in `order`'s currency, restated in `currency`, or None."""
    if order.currency_code == currency.code:
        return amount
    base = order.to_base(amount)
    if currency.code == base_code:
        return base
    from django.utils import timezone
    from accounting.services import get_exchange_rate
    rate = get_exchange_rate(base_code, currency.code, on_date=timezone.localdate())
    if not rate:
        return None
    return (base * Decimal(str(rate))).quantize(CENT, rounding=ROUND_HALF_UP)


def _own_rows(orders):
    """Which account rows are the sales, and sales taken back, of `orders`."""
    from accounting.services_accounts import ORDER_MOVEMENT_TYPES
    from .models import Order
    return Q(source_type=ContentType.objects.get_for_model(Order),
             source_id__in=[o.pk for o in orders],
             movement_type__in=ORDER_MOVEMENT_TYPES)


def _first_sale(orders):
    """The earliest standing sale of `orders` on the account, or None while
    none of them has shipped. The account's own order: date, then id."""
    from accounting.services_accounts import _order_movement
    sales = [m for m in map(_order_movement, orders) if m is not None]
    return min(sales, key=lambda m: (m.date, m.pk), default=None)


def _split_balance(account, orders, sale, currency, base_code):
    """`account` without `orders`' own sale rows, as (balance before
    `sale`, [(movement, amount), ...] since it), or None when a row can't
    be put in the account's currency. No `sale` — all of it is before."""
    own = _own_rows(orders)
    live = account.movements.live()
    if currency.code == base_code:
        # cached_balance is the base sum of the live rows — recompute_balance.
        balance = account.cached_balance

        def value(movement):
            return movement.amount_base
    else:
        # As own_currency_balance: a revaluation is not something owed.
        live = live.exclude(movement_type="fx_adjustment")
        balance = account.own_currency_balance()
        if balance is None:
            return None

        def value(movement):
            return account.in_own_currency(movement)[0]

    since = []
    if sale is not None:
        since = [(m, value(m)) for m in
                 live.exclude(pk__in=live.filter(own).values("pk"))
                 .filter(Q(date__gt=sale.date) | Q(date=sale.date, pk__gt=sale.pk))
                 .select_related("currency").order_by("date", "pk")]
    taken_out = [value(m) for m in live.filter(own).select_related("currency")]
    taken_out += [amount for _movement, amount in since]
    if any(amount is None for amount in taken_out):
        return None
    return balance - sum(taken_out, Decimal("0.00")), since


def _since_label(movement):
    """What a row since the order is, in the customer's words."""
    kind = movement.movement_type
    if kind == "order_sale":
        return _("Order %(no)s") % {"no": movement.reference or movement.source_id}
    if kind == "return_sale":
        return _("Order %(no)s taken back") % {"no": movement.reference or movement.source_id}
    if kind in ("collection", "advance_in", "check_in"):
        return _("Payment received")
    if kind in ("payment", "advance_out", "check_out"):
        return _("Paid to you")
    return str(movement.get_movement_type_display())


def _since_lines(rows):
    """One line per row, oldest first. An order's sale and the return that
    undid it (reopened, shipped again) are one line at what they come to,
    and none when they come to nothing."""
    from accounting.services_accounts import ORDER_MOVEMENT_TYPES
    lines, by_order = [], {}
    for movement, amount in sorted(rows, key=lambda r: (r[0].date, r[0].pk)):
        line = None
        if movement.movement_type in ORDER_MOVEMENT_TYPES and movement.source_id:
            key = (movement.source_type_id, movement.source_id)
            line = by_order.get(key)
            if line is None:
                line = by_order[key] = {"amount": Decimal("0.00")}
                lines.append(line)
        else:
            line = {"amount": Decimal("0.00")}
            lines.append(line)
        line["amount"] += amount
        # The last row says what the line is and when: an order shipped
        # again is a sale on the day it went out again.
        line["date"] = movement.date
        line["label"] = _since_label(movement)
    return [line for line in lines if line["amount"].quantize(CENT) != 0]


def _customer_accounts(account, member):
    """The current accounts of `account`'s customer in the books `member`
    may see, `account` itself among them."""
    from accounting.models import CurrentAccount
    from accounting.services_accounts import member_books

    for field in ("contact_id", "company_id"):
        value = getattr(account, field)
        if value:
            return list(CurrentAccount.objects
                        .filter(book__in=member_books(member), **{field: value})
                        .exclude(pk=account.pk)
                        .select_related("book", "default_currency")
                        .order_by("book__name"))
    return []


def order_balances(orders, totals, member=None):
    """What the customer owes, before and after `orders`, in each currency
    their accounts are kept in.

    `totals` maps an order's pk to the total the sheet prints for it, in
    the order's own currency — the figure "This order" adds is the one
    printed above it, so the sheet adds up on its face. `member` is who is
    printing: their books decide which of the customer's other accounts
    are counted.

    Returns a list of dicts, one per currency, in the orders' own order:
    account (the first one the orders bill), books (each counted
    account's previous balance, as {account, previous}), currency_code,
    symbol, previous, this_orders, since (a list of {label, date, amount},
    signed), after. Empty when nothing is owed either way.
    """
    base_code = getattr(settings, "BASE_CURRENCY_CODE", "USD")
    by_account = {}
    for order in orders:
        if order.current_account_id and _has_customer(order):
            by_account.setdefault(order.current_account_id, []).append(order)

    # Every account counted, the orders' own first, each under its currency.
    accounts = [os[0].current_account for os in by_account.values()]
    for account in list(accounts):
        for other in _customer_accounts(account, member):
            if all(other.pk != a.pk for a in accounts):
                accounts.append(other)
    by_currency = {}
    for account in accounts:
        currency = account.own_currency or _base_currency()
        if currency is not None:
            by_currency.setdefault(currency.code, (currency, []))[1].append(account)

    balances = []
    for currency, currency_accounts in by_currency.values():
        billed = [o for a in currency_accounts for o in by_account.get(a.pk, [])]
        if not billed:
            continue
        sale = _first_sale(billed)
        books, since = [], []
        for account in currency_accounts:
            split = _split_balance(account, billed, sale, currency, base_code)
            if split is None:
                books = None
                break
            books.append({"account": account, "previous": split[0]})
            since += split[1]
        if books is None:
            continue
        this_orders = Decimal("0.00")
        for order in billed:
            amount = _in_account_currency(
                order, Decimal(str(totals.get(order.pk) or 0)), currency, base_code)
            if amount is None:
                this_orders = None
                break
            this_orders += amount
        if this_orders is None:
            continue
        previous = sum((b["previous"] for b in books), Decimal("0.00"))
        since = _since_lines(since)
        after = previous + this_orders + sum((s["amount"] for s in since), Decimal("0.00"))
        if after.quantize(CENT) == 0 or (previous.quantize(CENT) == 0 and not since):
            continue
        # What the sum is made of: only accounts holding something, and
        # none at all when a single one does — it is the sum.
        held = [b for b in books if b["previous"].quantize(CENT) != 0]
        balances.append({
            "account": currency_accounts[0],
            "books": held if len(held) > 1 else [],
            "currency_code": currency.code,
            "symbol": currency.symbol or currency.code,
            "previous": previous,
            "this_orders": this_orders,
            "since": since,
            "after": after,
        })
    return balances
