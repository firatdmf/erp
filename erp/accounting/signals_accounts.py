"""
Signals for the accounting current account ledger.

Three responsibilities:

1. Auto-assign the book's next account code when a CurrentAccount is
   being created without one.
2. Mirror collection/payment CurrentAccountMovements into Payment rows, so a movement
   entered anywhere still appears on the payments list.
3. Write every movement on a paired inter-company account onto its partner
   with the opposite sign (services_mirror).

There used to be a third: a one-way mirror of every movement into the old
AssetAccountsReceivable / LiabilityAccountsPayable tables, kept so the
legacy accounting dashboards would go on working. Those tables are gone.
They were append-only and lossy — a payable was skipped outright unless
the account happened to carry a supplier FK, and gross rows were never
netted — which is why the accounting equation stopped reading them long
before this. Receivables and payables are CurrentAccount.cached_balance now,
and that is the only place they are.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models.signals import pre_delete, pre_save, post_save, post_delete
from django.dispatch import receiver

from .models import CurrentAccount, CurrentAccountMovement, CurrentAccountSettings


# ---------------------------------------------------------------------------
# 1. Auto-generate the account code from the book's own prefix and counter
# ---------------------------------------------------------------------------
@receiver(pre_save, sender=CurrentAccount)
def assign_current_account_code(sender, instance, **kwargs):
    if instance.code:
        return
    if not instance.book_id:
        return
    settings_obj = CurrentAccountSettings.for_book(instance.book)
    instance.code = settings_obj.next_current_account_code()


# ---------------------------------------------------------------------------
# 1a. A linked account is called what its CRM record is called
#
#     Saved with a link, an account takes the record's name, whatever it
#     was given. Renamed in the CRM, a record passes its name to all of
#     its accounts, in every book. (A queryset .update() on a record goes
#     round both, like every other signal here.)
# ---------------------------------------------------------------------------
@receiver(pre_save, sender=CurrentAccount)
def name_account_after_its_record(sender, instance, **kwargs):
    name = instance.crm_name
    if name:
        instance.name = name


def _pass_name_to_accounts(sender, instance, **kwargs):
    if kwargs.get("raw"):
        return
    name = (getattr(instance, instance.unique_name_field) or "").strip()
    if not name:
        return
    field = {"Contact": "contact", "Company": "company"}[sender.__name__]
    (CurrentAccount.objects.filter(**{field: instance}).exclude(name=name)
     .update(name=name))


for _model in ("Contact", "Company"):
    post_save.connect(_pass_name_to_accounts, sender=f"crm.{_model}",
                      dispatch_uid=f"pass_name_to_accounts_{_model}")


# ---------------------------------------------------------------------------
# 1b. Suppliers deliberately DON'T auto-create a current account any more.
#
#     This used to fire on every Supplier post_save, which is how the
#     account list filled up with duplicates: the balances staff maintain
#     were imported from KARVEN as plain current accounts with no Supplier link, so
#     adding a supplier named after one of them minted a SECOND, empty
#     account (MARKISS #210 next to MARKİSS TEKSTİL #163) — and warehouse
#     intake, which resolved through the supplier FK, then posted alım
#     invoices to the empty one while the real balance sat untouched.
#
#     Purchases now post to a current account picked directly in the intake panel
#     (see operating.views_warehouse.WarehouseManualAdd), so nothing needs
#     a supplier→current account bridge. Suppliers remain a CRM/procurement concept.
#     Accounts are created explicitly: the accounting UI, or the intake
#     panel's inline "new account" box (warehouse_account_create).
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 2. Mirror collection/payment CurrentAccountMovements into Payment rows
#
# Without this, anything that creates a "collection" or "payment" type
# CurrentAccountMovement directly (Add Movement form, manual code, scripts, etc.)
# would be invisible on the /accounting/accounts/payments/ list, which reads from
# Payment — not from CurrentAccountMovement. We post_save here so EVERY entry
# point gets covered, not just the one explicit view.
# ---------------------------------------------------------------------------
@receiver(post_save, sender=CurrentAccountMovement)
def mirror_movement_to_payment(sender, instance, created, **kwargs):
    if not created:
        return
    if instance.movement_type not in ("collection", "payment"):
        return
    # Already linked from a Payment.confirm() call — that path created
    # the Payment first and then the movement, so we don't want to
    # double-up here.
    #
    # IMPORTANT: the OneToOne back-reference (`instance.payment`) is NOT
    # set yet at this point — confirm() creates the movement first and
    # only assigns posted_movement afterwards. So hasattr() alone races
    # and creates a duplicate Payment, which then fails the unique
    # constraint on posted_movement_id.
    #
    # The reliable signal is source_type/source_id: confirm() sets both
    # to the Payment that owns this movement. If either is present, skip.
    if hasattr(instance, "payment"):
        return
    try:
        from .models import Payment
        if (
            instance.source_type_id
            and instance.source_type.model_class() is Payment
            and instance.source_id
        ):
            return
    except Exception:
        # Defensive — if source_type lookup blows up, fall through to
        # mirror behaviour rather than crashing the save.
        pass
    # Skip during legacy backfills.
    if instance.movement_type in ("legacy_ar", "legacy_ap"):
        return

    try:
        from .views_payment import _next_payment_number
        from .models import Payment
        Payment.objects.create(
            current_account=instance.current_account,
            book=instance.book,
            number=_next_payment_number(instance.book, instance.movement_type),
            type=instance.movement_type,
            method="cash",
            status="confirmed",
            date=instance.date,
            amount=abs(instance.amount),
            currency=instance.currency,
            description=instance.description,
            notes=instance.reference,
            posted_movement=instance,
            created_by=instance.created_by,
        )
    except Exception as exc:
        import logging
        logging.getLogger("accounting.accounts").warning(
            "Mirror to Payment failed for CurrentAccountMovement %s: %s", instance.pk, exc,
        )


# ---------------------------------------------------------------------------
# 3. Keep a paired inter-company account's counterpart in step
#
# post_save rather than a call in each document's posting code, so every
# path that writes a movement — payments, invoices, transfers, expenses,
# the manual form — is covered by the same rule. Deleting the original
# needs nothing here: the mirror goes with it by CASCADE.
# ---------------------------------------------------------------------------
@receiver(post_save, sender=CurrentAccountMovement)
def mirror_intercompany_movement(sender, instance, raw=False, **kwargs):
    if raw or instance.mirror_of_id:
        return
    from .services_mirror import sync_mirror
    sync_mirror(instance)


@receiver(pre_delete, sender=CurrentAccountMovement)
def withdraw_partner_payment_with_mirror(sender, instance, **kwargs):
    """A mirror goes when its original does (a cancelled payment, a deleted
    or re-posted expense), and the other book's payment on it has to give
    its cash back first — read here, before the delete clears the payment's
    link to the row."""
    if not instance.mirror_of_id:
        return
    from .models import Payment
    from .services_mirror import withdraw_partner_payment
    for partner in Payment.objects.filter(posted_movement=instance, status="confirmed"):
        withdraw_partner_payment(partner)


@receiver(post_delete, sender=CurrentAccountMovement)
def recompute_after_delete(sender, instance, **kwargs):
    """A deleted movement leaves a balance that no longer counts it.

    This used to also delete the legacy AR/AP rows the movement mirrored
    into; those tables are gone, so recomputing is all that is left — and
    it is the part that always mattered, since cached_balance is what the
    account page and the accounting equation both read.
    """
    # Refresh cached balance on the parent current account (movement is gone now)
    if instance.current_account_id:
        try:
            instance.current_account.recompute_balance(save=True)
        except CurrentAccount.DoesNotExist:
            pass
