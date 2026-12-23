"""Inter-company mirror: one debt, kept once, shown in both books.

Laleli and Ergene each keep an account for the other. Entered by hand, the
two halves of the same debt drifted 14,197.35 apart before anyone looked,
and closing that took a line-by-line pass over three years of both ledgers.
A pair removes the second entry altogether: whatever is posted on one
account — a payment, an invoice, a transfer, an adjustment — is written
onto the other with the opposite sign, and kept in step when it changes.

The mirror is a plain `intercompany` row, not a copy of the document: an
invoice must not post stock twice, and the row carries the value and
points back at the original. A payment is the one exception: on the
paired account it is money handed over, so it went through the other
book's cash too. The person entering it names that cash account, and the
other book gets a payment of its own on the mirror row
(sync_partner_payment). Paying something of the other book's is recorded
in that book instead — an expense paid by the account, or a transfer
from its supplier's account.

Its dollar value is the original's `amount_base` negated, in the original's
currency and rate, so the two accounts cannot differ by a conversion.

A mirror is changed only through its original. `CurrentAccountMovement.save`
and `.delete` refuse a mirror row unless the `_mirror_sync` flag set here is
on it, and deleting the original removes the mirror by CASCADE.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models_accounts import CurrentAccount, CurrentAccountMovement

DESCRIPTION_MAX = CurrentAccountMovement._meta.get_field("description").max_length
REFERENCE_MAX = CurrentAccountMovement._meta.get_field("reference").max_length
ZERO = Decimal("0")


def _describe(original):
    text = f"Mirror of {original.book.name}: {original.description or original.get_movement_type_display()}"
    return text[:DESCRIPTION_MAX]


def is_mirrored(movement):
    """Whether this movement should have a counterpart on the paired account."""
    if movement.mirror_of_id or movement.counterpart_of_id:
        return False                          # a mirror is never mirrored back
    account = movement.current_account
    partner = account.mirror_account
    if partner is None or account.mirror_since is None:
        return False
    return movement.created_at is not None and movement.created_at >= account.mirror_since


def sync_mirror(movement):
    """Create or refresh the counterpart of `movement`. Returns it, or None.

    A movement that no longer belongs on the paired account — a transfer
    edited onto another account — takes back the mirror it had.
    """
    if not is_mirrored(movement):
        if not (movement.mirror_of_id or movement.counterpart_of_id) and movement.pk:
            stale = CurrentAccountMovement.objects.filter(mirror_of=movement).first()
            if stale is not None:
                stale._mirror_sync = True
                stale.delete()
        return None
    partner = movement.current_account.mirror_account

    mirror = CurrentAccountMovement.objects.filter(mirror_of=movement).first()
    if mirror is None:
        mirror = CurrentAccountMovement(mirror_of=movement, movement_type="intercompany",
                                        created_by=movement.created_by)
    mirror.current_account = partner
    mirror.book = partner.book
    mirror.date = movement.date
    mirror.due_date = movement.due_date
    mirror.amount = -movement.amount
    mirror.currency = movement.currency
    mirror.exchange_rate = movement.exchange_rate
    # Set explicitly: save() only derives it when it is empty, and the
    # published rate for the day is not necessarily the one the original used.
    mirror.amount_base = -movement.amount_base
    mirror.is_void = movement.is_void
    mirror.description = _describe(movement)
    mirror.reference = (movement.reference or "")[:REFERENCE_MAX]
    # The flag is lifted straight after: Django caches this instance on the
    # original (original.mirror), and a flag left on it would let a later
    # save of that same object slip past the lock.
    mirror._mirror_sync = True
    try:
        mirror.save()
    finally:
        del mirror._mirror_sync
    sync_partner_payment(movement, mirror)
    sync_counterpart(movement, mirror)
    return mirror


# What the other book's half of a payment is called there: money that left
# one book arrived in the other.
PARTNER_TYPE = {
    "collection": "payment",
    "payment":    "collection",
    "refund_in":  "refund_out",
    "refund_out": "refund_in",
}


# The documents written in one book that can say which of the other
# book's cash accounts the money came out of: an expense or a dividend the
# paired account paid (EquityExpense / EquityDivident.mirror_cash_account).
PAID_BY_ACCOUNT_SOURCES = ("equityexpense", "equitydivident")

# A transfer onto or off the paired account names where the money went in
# the other book: one of its cash accounts, or one of its own accounts
# (CurrentAccountTransfer.mirror_cash_account / mirror_current_account).
TRANSFER_SOURCE = "currentaccounttransfer"


def _source(movement):
    return movement.source_type.get_object_for_this_type(pk=movement.source_id)


def _partner_terms(movement, mirror):
    """What the other book's payment for this movement says, or None.

    None when the money did not go through the other book's cash — or
    nobody said it did — and the mirror waits in Inter-company Clearing.
    """
    from .models_accounts import Payment
    from .services_posting import _payment_for, _source_model_name

    if mirror.is_void:
        return None
    payment = _payment_for(movement)
    if payment is not None:
        if payment.method not in Payment.CASH_METHODS:
            return None
        return {
            "cash": payment.mirror_cash_account,
            "type": PARTNER_TYPE[payment.type],
            "method": payment.method,
            "date": payment.date,
            "amount": payment.amount,
            "currency_id": payment.currency_id,
            "exchange_rate": payment.exchange_rate,
            "account_exchange_rate": payment.account_exchange_rate,
            "mirror_of": payment,
            "created_by_id": payment.created_by_id,
        }
    if _source_model_name(movement) in PAID_BY_ACCOUNT_SOURCES + (TRANSFER_SOURCE,):
        source = _source(movement)
        return {
            "cash": source.mirror_cash_account,
            # The paying book's account now says the other owes it more:
            # money went out of its cash.
            "type": "payment" if mirror.amount > 0 else "collection",
            "method": "cash",
            "date": movement.date,
            "amount": abs(movement.amount),
            "currency_id": movement.currency_id,
            "exchange_rate": movement.exchange_rate if _source_model_name(movement) == TRANSFER_SOURCE
                             else source.ledger_exchange_rate(),
            "account_exchange_rate": None,
            "mirror_of": None,
            "created_by_id": movement.created_by_id,
        }
    return None


def sync_partner_payment(movement, mirror):
    """Give the other book a real payment when the money went through its cash.

    The mirror alone parks the other side in Inter-company Clearing. When
    the money moved through the other book's cash that is wrong: Ergene
    handed Laleli the money and it is in Laleli's drawer, or Ergene paid a
    Laleli expense and it left Ergene's. A mirror that says nothing of it
    leaves the drawer off by what it moved. The original names the drawer
    (Payment / EquityExpense / EquityDivident.mirror_cash_account), and
    this makes the other book agree — a payment there, on the mirror row,
    through the cash account named. Through the payment, the drawer's
    balance, its cash journal and the ledger's cash line all follow the
    rules every payment already keeps. Idempotent: called on every sync of
    the mirror.
    """
    from .models_accounts import Payment
    from .services_posting import post_movement

    terms = _partner_terms(movement, mirror)
    cash = terms["cash"] if terms else None
    if cash is not None and (cash.book_id != mirror.book_id
                             or cash.currency_id != terms["currency_id"]):
        cash = None
    partner = Payment.objects.filter(posted_movement=mirror).first()
    if cash is None:
        if partner is not None:
            withdraw_partner_payment(partner)
            post_movement(mirror)
        return None

    if partner is None and terms["mirror_of"] is not None:
        # Its cash account was cleared and is now named again: the half
        # kept as cancelled comes back, number and all, rather than a
        # second one beside it.
        partner = (Payment.objects.filter(mirror_of=terms["mirror_of"], status="cancelled")
                   .order_by("-pk").first())
    if partner is not None and partner.status != "confirmed":
        partner.status = "confirmed"
        partner.posted_movement = mirror
        partner.cash_account = None          # nothing of it is in any drawer now
    old_cash_id = partner.cash_account_id if partner else None
    old_delta = partner.amount * Decimal(partner.cash_sign) if old_cash_id else ZERO
    if partner is None:
        from .views_payment import _next_payment_number
        partner = Payment(book=mirror.book, current_account=mirror.current_account,
                          number=_next_payment_number(mirror.book, terms["type"]),
                          status="confirmed", posted_movement=mirror)
    original_book, entered_as = _entered_as(movement, terms)
    partner.entered_in_book = original_book
    partner.entered_as = entered_as[:300]
    partner.mirror_of = terms["mirror_of"]
    partner.type = terms["type"]
    partner.method = terms["method"]
    partner.date = terms["date"]
    partner.amount = terms["amount"]
    partner.currency_id = terms["currency_id"]
    partner.exchange_rate = terms["exchange_rate"]
    partner.account_exchange_rate = terms["account_exchange_rate"]
    partner.cash_account = cash
    partner.description = _describe(movement)[:300]
    partner.created_by_id = terms["created_by_id"]
    partner.save()

    new_delta = partner.amount * Decimal(partner.cash_sign)
    _shift_cash(old_cash_id, -old_delta)
    _shift_cash(partner.cash_account_id, new_delta)
    partner.sync_cash_entry()
    # The mirror was posted before this payment existed, to Clearing.
    post_movement(mirror)
    return partner


def sync_counterpart(movement, mirror):
    """Carry the mirror's other side onto one of the other book's own accounts.

    Ergene moves Nadya's debt onto its Laleli account: Laleli owes Ergene
    more, and if Laleli took the debt over, Nadya owes Laleli as much. The
    transfer names that account (mirror_current_account), and this writes
    the row on it — the mirror's amount, the other way — so the mirror's
    other side is Nadya, not Inter-company Clearing. Locked like the mirror
    (counterpart_of), rewritten with it, and gone with it. Idempotent.
    """
    from .services_posting import _source_model_name

    target = None
    if not mirror.is_void and _source_model_name(movement) == TRANSFER_SOURCE:
        target = _source(movement).mirror_current_account
    if target is not None and (target.book_id != mirror.book_id
                               or target.pk == mirror.current_account_id):
        target = None
    row = CurrentAccountMovement.objects.filter(counterpart_of=mirror).first()
    if target is None:
        if row is not None:
            row._mirror_sync = True
            row.delete()
        return None

    left = row.current_account if row is not None and row.current_account_id != target.pk else None
    if row is None:
        row = CurrentAccountMovement(counterpart_of=mirror, movement_type="intercompany",
                                     created_by=mirror.created_by)
    row.current_account = target
    row.book = target.book
    row.date = mirror.date
    row.due_date = mirror.due_date
    row.amount = -mirror.amount
    row.currency = mirror.currency
    row.exchange_rate = mirror.exchange_rate
    row.amount_base = -mirror.amount_base
    row.description = _describe(movement)
    row.reference = mirror.reference
    row._mirror_sync = True
    try:
        row.save()
    finally:
        del row._mirror_sync
    if left is not None:
        left.recompute_balance(save=True)   # the account the row moved off
    return row


def _entered_as(movement, terms):
    """(book, what) the other book's half says it was entered as."""
    if terms["mirror_of"] is not None:
        return movement.book, terms["mirror_of"].number
    return movement.book, (movement.reference or movement.description
                           or movement.get_movement_type_display())


def withdraw_partner_payment(partner):
    """Take the other book's half back out of its cash: the money did not
    go there after all, or the original was cancelled or deleted. Kept,
    as cancelled, the way the original is — the other book's list shows
    it was entered and taken back. It lets go of the mirror row, which
    may be about to go; entered_in_book keeps it locked."""
    if partner.status == "confirmed":
        _shift_cash(partner.cash_account_id, -partner.amount * Decimal(partner.cash_sign))
    partner.status = "cancelled"
    partner.posted_movement = None
    partner.save(update_fields=["status", "posted_movement", "updated_at"])
    partner.sync_cash_entry()


def _shift_cash(cash_account_id, delta):
    """A raw UPDATE, the way Payment.confirm moves a cash balance."""
    from django.db.models import F

    from .models import CashAccount
    if cash_account_id and delta:
        CashAccount.objects.filter(pk=cash_account_id).update(balance=F("balance") + delta)


@transaction.atomic
def pair_accounts(first, second, since=None):
    """Pair two accounts in different books. Returns the moment mirroring starts.

    Movements already on either account are left alone: pairing is for
    accounts whose history has been reconciled, and copying it would count
    every row twice.
    """
    if first.pk == second.pk:
        raise ValidationError("An account can't be paired with itself.")
    if first.book_id == second.book_id:
        raise ValidationError("A pair must be two accounts in different books.")
    for account, other in ((first, second), (second, first)):
        if account.mirror_account_id not in (None, other.pk):
            raise ValidationError(f"{account} is already paired with another account.")
    since = since or timezone.now()
    CurrentAccount.objects.filter(pk=first.pk).update(mirror_account=second, mirror_since=since)
    CurrentAccount.objects.filter(pk=second.pk).update(mirror_account=first, mirror_since=since)
    for account, other in ((first, second), (second, first)):
        account.mirror_account, account.mirror_since = other, since
    return since
