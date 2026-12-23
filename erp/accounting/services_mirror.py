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
    if movement.mirror_of_id:
        return False                          # a mirror is never mirrored back
    account = movement.current_account
    partner = account.mirror_account
    if partner is None or account.mirror_since is None:
        return False
    return movement.created_at is not None and movement.created_at >= account.mirror_since


def sync_mirror(movement):
    """Create or refresh the counterpart of `movement`. Returns it, or None."""
    if not is_mirrored(movement):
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
    return mirror


# What the other book's half of a payment is called there: money that left
# one book arrived in the other.
PARTNER_TYPE = {
    "collection": "payment",
    "payment":    "collection",
    "refund_in":  "refund_out",
    "refund_out": "refund_in",
}


def _wanted_cash_account(original, mirror):
    """The other book's cash account this payment's money went through, or None."""
    from .models_accounts import Payment

    if original is None or mirror.is_void or original.method not in Payment.CASH_METHODS:
        return None
    cash = original.mirror_cash_account
    if cash is None or cash.book_id != mirror.book_id:
        return None
    return cash


def sync_partner_payment(movement, mirror):
    """Give the other book a real payment when the money went through its cash.

    The mirror alone parks the other side in Inter-company Clearing. For a
    payment on the paired account that is wrong: Ergene handed Laleli the
    money, it is in Laleli's drawer, and a mirror that says nothing of it
    leaves the drawer short of what it holds. The original payment names
    the drawer (Payment.mirror_cash_account), and this makes the
    other book agree — a payment there, on the mirror row, through the
    cash account named. Through the payment, the drawer's balance, its
    cash journal and the ledger's cash line all follow the rules every
    payment already keeps. Idempotent: called on every sync of the mirror.
    """
    from .models_accounts import Payment
    from .services_posting import _payment_for, post_movement

    original = _payment_for(movement)
    partner = Payment.objects.filter(posted_movement=mirror).first()
    cash = _wanted_cash_account(original, mirror)
    if cash is None:
        if partner is not None:
            withdraw_partner_payment(partner)
            post_movement(mirror)
        return None

    old_cash_id = partner.cash_account_id if partner else None
    old_delta = partner.amount * Decimal(partner.cash_sign) if partner else ZERO
    ptype = PARTNER_TYPE[original.type]
    if partner is None:
        from .views_payment import _next_payment_number
        partner = Payment(book=mirror.book, current_account=mirror.current_account,
                          number=_next_payment_number(mirror.book, ptype),
                          status="confirmed", posted_movement=mirror, mirror_of=original)
    partner.type = ptype
    partner.method = original.method
    partner.date = original.date
    partner.amount = original.amount
    partner.currency_id = original.currency_id
    partner.exchange_rate = original.exchange_rate
    partner.account_exchange_rate = original.account_exchange_rate
    partner.cash_account = cash
    partner.description = _describe(movement)[:300]
    partner.created_by_id = original.created_by_id
    partner.save()

    new_delta = partner.amount * Decimal(partner.cash_sign)
    _shift_cash(old_cash_id, -old_delta)
    _shift_cash(partner.cash_account_id, new_delta)
    partner.sync_cash_entry()
    # The mirror was posted before this payment existed, to Clearing.
    post_movement(mirror)
    return partner


def withdraw_partner_payment(partner):
    """Take the other book's half back out of its cash: the money did not
    go there after all, or the original was cancelled. Kept, cancelled,
    under its number — what people quote stays findable."""
    if partner.status != "confirmed":
        return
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
