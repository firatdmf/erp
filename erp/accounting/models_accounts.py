"""
Current Account module.

Phase 1: Core ledger primitives.
    - CurrentAccount    : Unified card per real-world counterparty (customer/supplier/both)
    - CurrentAccountMovement   : Atomic ledger row. Balance = SUM(amount) per current account.
    - CurrentAccountSettings   : Per-book counters & defaults (next code, next invoice no, etc.)

Phase 2: Invoicing.
    - Invoice        : Sales / purchase / return / proforma invoice header.
    - InvoiceItem    : Per-line item with quantity, price, KDV, discount.
                       Items recompute Invoice totals on save.
    - Issuing a non-draft, non-proforma invoice automatically creates a
      CurrentAccountMovement.
    - Cancelling a posted invoice DELETES its CurrentAccountMovement (terminal — no restore).

Phase 3: Payments (tahsilat / ödeme).
    - Payment           : Atomic money movement between Current account and a CashAccount.
    - PaymentAllocation : Optional M2M-style row linking the Payment to one or
                          more Invoices (partial / full / advance).
    - Confirming a Payment writes a CurrentAccountMovement, updates the linked CashAccount
      balance, and recomputes paid_amount/status for each allocated Invoice.
    - Cancelling a Payment creates the inverse CurrentAccountMovement, reverses the cash
      account update, and undoes the invoice allocations. Original rows are
      flagged 'cancelled' (audit-safe), not deleted.

Phase 5: Çek / Senet (check / promissory note).
    - CheckOrPromissoryNote: Portfolio-tracked negotiable instrument.
    - State machine:
          portfolio → endorsed | deposited | cleared | bounced | cancelled
          (received direction)
          portfolio → cleared | returned | cancelled
          (given direction)
    - Receiving a check from a customer creates a -X CurrentAccountMovement (their balance
      shrinks as if a collection happened) but DOES NOT touch cash. Clearing it
      finally moves cash into a CashAccount. Bouncing reverses the current account side.
    - Endorsing transfers the obligation to another current account (+X on that current account).
    - Giving a check to a supplier creates +X on that current account (their owed-by-us
      shrinks). Cash only moves when the supplier deposits and it clears.

Sign cheat sheet (paired CurrentAccountMovement + CashAccount delta):
    collection  (customer → us)    : CurrentAccountMovement.amount = -X, cash += X
    payment     (us → supplier)    : CurrentAccountMovement.amount = +X, cash -= X
    refund_in   (us → customer)    : CurrentAccountMovement.amount = +X, cash -= X
    refund_out  (supplier → us)    : CurrentAccountMovement.amount = -X, cash += X

Sign convention for CurrentAccountMovement.amount:
    positive (+)  → current account owes us / we are owed money
                    (e.g., sales invoice issued, interest charged)
    negative (-)  → we owe current account / current account paid us
                    (e.g., collection received, purchase invoice from supplier,
                     refund issued by us)

CurrentAccount.cached_balance follows the same sign convention.

A movement is the only record of what an account is owed or owes. It used
to copy itself into the old AssetAccountsReceivable / LiabilityAccountsPayable
tables as well, for dashboards that have since been removed; those tables
are gone, and cached_balance is the single answer.
"""
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.translation import gettext as _gettext, gettext_lazy as _
from erp.models import attachments_relation

from authentication.models import Member
from crm.models import Company, Contact

# Book and CurrencyCategory live in accounting/models.py, which imports THIS
# module at the end of its own body. Importing them by name here would be a
# circular import, so every FK to them is declared as a lazy "accounting.X"
# string reference instead.


# ---------------------------------------------------------------------------
# 1. CurrentAccount — the unified customer/supplier card
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _base_currency_symbol():
    """Symbol of the currency every stored balance is normalised to.

    Reads the same settings key _resolve_currency() uses, so there is one
    answer to "what is the base currency" rather than two that can drift.

    Cached because it is read once per row when a list of accounts renders.
    Falls back to the code, then to a bare "$", so a missing CurrencyCategory
    row degrades to a label rather than a 500.
    """
    from django.apps import apps  # resolved lazily — accounting.models
    # imports this module at the end of its own body, so a top-level import
    # of CurrencyCategory would be circular (same reason the FKs above are
    # declared as "accounting.X" strings).
    code = getattr(settings, "BASE_CURRENCY_CODE", "USD")
    cur = (apps.get_model("accounting", "CurrencyCategory").objects
           .filter(code=code).first())
    if not cur:
        return "$"
    return cur.symbol or cur.code


class CurrentAccount(models.Model):
    class Meta:
        verbose_name = _("Current Account")
        verbose_name_plural = _("Current Accounts")
        unique_together = ("book", "code")
        indexes = [
            models.Index(fields=["book", "is_active"]),
            models.Index(fields=["book", "type"]),
        ]
        constraints = [
            # At most one current account per (book, CRM record, currency).
            # A customer who trades in dollars and in euros keeps two
            # accounts under ONE record, rather than two records named
            # "(USD)" and "(EUR)" standing for the same person. Which of
            # them a document lands on is services_accounts.account_for.
            # Partial unique indexes (Postgres-only — works on our stack).
            models.UniqueConstraint(
                fields=["book", "contact", "default_currency"],
                name="uniq_current_account_book_contact_currency",
                condition=models.Q(contact__isnull=False),
            ),
            models.UniqueConstraint(
                fields=["book", "company", "default_currency"],
                name="uniq_current_account_book_company_currency",
                condition=models.Q(company__isnull=False),
            ),
        ]

    TYPE_CHOICES = [
        ("customer", _("Customer")),
        ("supplier", _("Supplier")),
        ("both",     _("Customer & Supplier")),
        ("staff",    _("Staff")),
        # One of our own books, not a client: Laleli's account for Ergene and
        # Ergene's for Laleli are two ends of the same debt. Marked so nobody
        # reads it as a customer, sells to it, or counts it as trade debt
        # without knowing. The mirror pairing below is what makes the two
        # halves agree; this is what says so on the page.
        ("intercompany", _("Inter-company")),
        ("other",    _("Other")),
    ]

    book = models.ForeignKey("accounting.Book", on_delete=models.CASCADE, related_name="current_account_accounts")

    code = models.CharField(max_length=20, help_text="e.g., ACC-001")
    name = models.CharField(max_length=200)
    type = models.CharField(max_length=20, choices=TYPE_CHOICES, default="customer")

    # CRM links — at most ONE of contact/company/supplier per current account (enforced in clean()).
    # Foreign keys (not OneToOne) so a single CRM entity can have one current account PER BOOK.
    # Per-book uniqueness is enforced via the constraint in Meta below.
    contact = models.ForeignKey(
        Contact,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="current_account_accounts",
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="current_account_accounts",
    )

    # Tax info (TR — e-Arşiv hazır)
    tax_office      = models.CharField(max_length=100, blank=True)
    tax_number      = models.CharField(max_length=11,  blank=True, help_text="Tax Number (VKN)")
    identity_number = models.CharField(max_length=11,  blank=True, help_text="ID Number (TCKN)")

    # Billing address (may differ from CRM)
    billing_address = models.TextField(blank=True)
    billing_city    = models.CharField(max_length=100, blank=True)
    # No default: a new account takes its country from the CRM record
    # (services_accounts._crm_country) and stays blank otherwise.
    billing_country = models.CharField(max_length=50, blank=True, default="")
    email           = models.EmailField(blank=True)
    phone           = models.CharField(max_length=30, blank=True)

    # Commercial terms
    default_currency = models.ForeignKey(
        "accounting.CurrencyCategory",
        on_delete=models.PROTECT,
        related_name="current_account_accounts",
    )
    payment_term_days = models.PositiveIntegerField(default=30, help_text="Payment term (days)")
    credit_limit      = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    discount_rate     = models.DecimalField(max_digits=5,  decimal_places=2, default=Decimal("0.00"),
                                            help_text="Customer-specific discount %")

    # Opening balance (carried forward from previous period)
    opening_balance      = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    opening_balance_date = models.DateField(null=True, blank=True)

    # Cached aggregate — kept in step by recompute_balance(). A sum over
    # this account's live movements, in the base currency.
    #
    # There used to be a cached_balance_base beside it holding the SAME
    # number, set from the same expression, with the account list summing
    # one while filtering on the other. Two columns for one value is how
    # a balance and a statement came to disagree one level up; the
    # duplicate was dropped in migration 0087.
    cached_balance   = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    last_movement_at = models.DateTimeField(null=True, blank=True)

    # ── Inter-company mirror ──────────────────────────────────────────
    # Two of our own books keep an account for each other: Laleli's
    # "DEMFIRAT KARVEN | ERGENE" and Ergene's "DEMFIRAT | LALELI" are one
    # debt seen from both ends. Kept by hand, the two drifted 14k apart
    # over three years. Paired, every movement posted on one is written
    # onto the other with the opposite sign (services_mirror.sync_mirror),
    # so there is nothing to keep in step.
    #
    # Set on BOTH accounts, each pointing at the other. `mirror_since` is
    # when the pairing started: rows created before it were reconciled by
    # hand and already have their counterpart, so they are never copied.
    mirror_account = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
        help_text="The other book's account for the same inter-company debt. "
                  "Movements posted here are mirrored there with the opposite sign.",
    )
    mirror_since = models.DateTimeField(
        null=True, blank=True,
        help_text="Movements created from this moment on are mirrored.",
    )

    # Meta
    is_active  = models.BooleanField(default=True)
    notes      = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="created_current_account_accounts")

    def __str__(self):
        return f"{self.code} | {self.name}"

    def clean(self):
        super().clean()
        if self.contact_id and self.company_id:
            raise ValidationError(
                "An account can be linked to only one of Contact or Company."
            )

    # ── The currency lock ─────────────────────────────────────────────
    # An account's currency is what its debt is kept in, and everything
    # already on it was entered against that choice: a lira account's
    # exchange differences are measured from it, and its invoices and
    # adjustments must be in it. Changing it afterwards would re-read that
    # history in a different currency — quietly, and for dates that may
    # already be closed. So it is chosen while the account is empty and
    # fixed from the first document on. A draft invoice counts: it has
    # posted no movement yet, but it is already in the account's currency.

    @property
    def currency_is_locked(self):
        """Whether default_currency can no longer change."""
        if not self.pk:
            return False
        return self.movements.exists() or self.invoices.exists()

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if self.pk and (update_fields is None or "default_currency" in update_fields):
            before = (CurrentAccount.objects.filter(pk=self.pk)
                      .values_list("default_currency_id", flat=True).first())
            if before is not None and before != self.default_currency_id and self.currency_is_locked:
                raise ValidationError(
                    _("The currency of an account can't be changed once it has movements or invoices."))
        super().save(*args, **kwargs)

    # ── CRM link ──────────────────────────────────────────────────────
    # Three nullable FKs hold one relationship, and clean() guarantees at
    # most one is set. The two properties below are that guarantee spelled
    # as a single answer, so a page asking "who is this account?" doesn't
    # have to re-derive it from three fields every time.
    #
    # Unlinked is an ORDINARY state, not a broken one: the accounts
    # carried in from the legacy Laleli ledger have no CRM record behind
    # them, and the links are SET_NULL besides — deleting a company
    # orphans its account rather than taking the ledger down with it.
    CRM_FIELDS = ("contact", "company")

    @property
    def crm_link_field(self):
        """"contact" or "company" — "" when nothing is linked."""
        for field in self.CRM_FIELDS:
            if getattr(self, f"{field}_id"):
                return field
        return ""

    @property
    def crm_link(self):
        """The CRM record this account stands for, or None."""
        field = self.crm_link_field
        return getattr(self, field) if field else None

    @property
    def country(self):
        """The country code lists show under this account's name: its CRM
        record's, else the billing one. Load contact and company with
        select_related, or each row costs a query."""
        link = self.crm_link
        return (link.country if link else "") or self.billing_country

    @property
    def city(self):
        """The city lists show beside that country: its CRM record's (the
        billing city is an invoice address, often the shop's own)."""
        link = self.crm_link
        return link.city if link else ""

    # ── One name per party ────────────────────────────────────────────
    # A linked account is called what its CRM record is called. The two
    # used to be typed separately and drifted ("OLEG" beside "OLEG
    # MOTUZENKO", "TATYANA VARŞOVA" beside "Tatyana Warsaw"), so the same
    # customer read differently on a statement and in the CRM. The record
    # holds the name; signals_accounts copies it onto every account, in
    # every book, and the account form renames the record.

    @property
    def crm_name(self):
        """The linked record's name, or "" when nothing is linked."""
        record = self.crm_link
        if record is None:
            return ""
        return (getattr(record, record.unique_name_field) or "").strip()

    def recompute_balance(self, save=True):
        """Recalculate cached_balance from movements. Safe to call any time.

        BOTH figures are the base-currency (USD) sum. `amount` is whatever
        currency the movement was entered in, so adding it across movements
        only works while an account never mixes currencies — the moment one
        does, summing `amount` adds EUR to USD and produces a number that is
        not money at all. A 608.26 USD order settled by a 540 EUR collection
        read as a balance of 68.26 when the real position was -6.91.

        `amount_base` is that same movement normalised at its own recorded
        exchange rate, so summing it is meaningful whatever mix of currencies
        an account holds. For a USD-only account the two are identical (rate
        1.0), which is why this changes nothing for almost every account.

        Voided rows are excluded, via the same .live() the statement uses.
        Both numbers therefore come from one rule instead of two that were
        only ever equal by argument.
        """
        # .live() — the same rule the statement asks, so the two can never
        # print different numbers for this account. See CurrentAccountMovementQuerySet.
        agg = self.movements.live().aggregate(
            total_base=Sum("amount_base"),
            last=models.Max("created_at"),
        )
        self.cached_balance   = (agg["total_base"] or Decimal("0.00"))
        self.last_movement_at = agg["last"]
        if save:
            CurrentAccount.objects.filter(pk=self.pk).update(
                cached_balance=self.cached_balance,
                last_movement_at=self.last_movement_at,
            )
        return self.cached_balance

    # What each type means, for the tooltip on the badge. The label alone
    # says "Inter-company" and leaves the reader to guess; this says what
    # follows from it — who the account is, and for a paired one, that the
    # other book carries the same entries the other way round.
    TYPE_EXPLANATIONS = {
        "customer":     _("Someone who buys from this book. A positive balance is money owed to us."),
        "supplier":     _("Someone this book buys from. A negative balance is money we owe."),
        "both":         _("Buys from us and sells to us; the balance is what is left after both."),
        "staff":        _("A member of staff: wages, advances and expenses paid on their behalf."),
        "intercompany": _("One of our own books, not a customer or supplier."),
        "other":        _("Anything that is not a customer, supplier, staff member or one of our books."),
    }

    @property
    def type_explanation(self):
        """One sentence on what this account's type means, plus its pairing."""
        text = self.TYPE_EXPLANATIONS.get(self.type, "")
        if self.type == "intercompany":
            if self.mirror_account_id:
                text = "%s %s" % (text, _(
                    "Paired with %(book)s · %(code)s: every entry here is written "
                    "there with the opposite sign, and entries can only be changed "
                    "on the side they were made.") % {
                        "book": self.mirror_account.book.name,
                        "code": self.mirror_account.code})
            else:
                text = "%s %s" % (text, _("Not paired with the other book's account yet."))
        return text

    @staticmethod
    def label_for(balance):
        """"Owes Us" / "We Owe" / "Closed" for a balance in any currency."""
        if balance > 0:
            return _("Owes Us")
        if balance < 0:
            return _("We Owe")
        return _("Closed")

    @property
    def balance_label(self):
        return self.label_for(self.cached_balance)

    @property
    def absolute_balance(self):
        return abs(self.cached_balance)

    @property
    def is_over_credit_limit(self):
        return self.credit_limit > 0 and self.cached_balance > self.credit_limit

    @property
    def display_currency_symbol(self):
        """Symbol for the figures shown beside it — the BASE currency.

        Every balance on this model (cached_balance, absolute_balance) is a
        base-currency sum, and credit_limit is compared against it directly in
        the over-limit filter, so all of them are USD regardless of which
        currency the account itself trades in. Returning default_currency here
        labelled a converted USD figure with the account's own symbol: the two
        TRY accounts rendered "₺47.73" for what is $47.73, having previously
        rendered "₺2,250.12" for the same position.

        Cached on the class — this runs once per row on a 50-row list page.
        """
        return _base_currency_symbol()

    # ── The balance in the account's own currency ─────────────────────
    # cached_balance stays the base-currency figure: lists add it up, the
    # credit limit is compared against it, and every other page reads it.
    # But an account that trades in lira wants its own page to say what it
    # owes in lira, and that is NOT cached_balance at today's rate — a
    # lira-only supplier would then owe a different sum every morning
    # without a single new movement. It is the ledger re-read in lira: a
    # lira row counts for exactly the lira on it, and only a row entered in
    # another currency is converted, at the rate on its own date.

    @property
    def own_currency(self):
        """The account's currency when that is not the base one, else None."""
        currency = self.default_currency
        if currency is None or currency.code == getattr(settings, "BASE_CURRENCY_CODE", "USD"):
            return None
        return currency

    def in_own_currency(self, movement):
        """`movement` in this account's own currency, as (amount, rate).

        A row entered in that currency is its own `amount`, with rate None:
        nothing was converted. A row whose document stated a rate toward
        this currency (`account_rate` — a rate typed on the payment form) is
        its `amount` at that rate. Any other row is its `amount_base` at the
        published base→own rate on the row's date — the same day save()
        converted it into base on. (None, None) when that rate cannot be had.

        The published fallback goes from amount_base rather than `amount`,
        so a row in a third currency passes through the figure the ledger
        actually holds.
        """
        currency = self.own_currency
        if movement.currency_id == currency.pk:
            return movement.amount, None
        if movement.account_rate:
            rate = movement.account_rate
            return (movement.amount * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), rate
        from accounting.services import get_exchange_rate
        base_code = getattr(settings, "BASE_CURRENCY_CODE", "USD")
        # base→own (USD→TRY ≈ 48.5), not own→base: the rate table keeps 6
        # decimals, and 0.020620 has too few significant figures to divide by.
        rate = get_exchange_rate(base_code, currency.code, on_date=movement.date)
        if not rate:
            return None, None
        rate = Decimal(str(rate))
        return (movement.amount_base * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), rate

    def own_currency_balance(self):
        """The balance in the account's own currency, or None.

        None for a base-currency account, whose cached_balance already is
        that figure, and None when any live row cannot be converted — a
        page should fall back to the base balance rather than print a lira
        total with a row missing from it.

        Counts the same .live() rows recompute_balance does.
        """
        currency = self.own_currency
        if currency is None:
            return None
        # An FX revaluation is a base-side entry by definition — it says
        # what the balance is worth to the book, not what the customer
        # owes — so it is left out of the figure that answers the latter.
        live = self.movements.live().exclude(movement_type="fx_adjustment")
        total = (live.filter(currency_id=currency.pk).aggregate(s=Sum("amount"))["s"]
                 or Decimal("0.00"))
        for movement in live.exclude(currency_id=currency.pk).only("amount", "amount_base", "account_rate", "currency", "date"):
            amount, rate = self.in_own_currency(movement)
            if amount is None:
                return None
            total += amount
        return total


# ---------------------------------------------------------------------------
# 2. CurrentAccountMovement — the atomic ledger row
# ---------------------------------------------------------------------------
class CurrentAccountMovementQuerySet(models.QuerySet):
    """The one definition of which rows count.

    Balances and statements are two views of the same ledger, and they
    used to decide membership separately: recompute_balance summed EVERY
    row, while the statement re-derived "is this half of a cancelled
    document's pair?" from the documents themselves on each render. The
    two agreed only while the excluded set happened to sum to zero, and
    a deleted payment broke that — the statement closed 150.00 below the
    account page it belonged to, with nothing in the code able to notice.

    Membership is now a stored fact on the row (`is_void`) rather than a
    predicate recomputed from elsewhere, and both callers ask here. They
    cannot disagree, because there is only one answer.
    """

    def live(self):
        """Rows that count toward a balance — everything not voided."""
        return self.filter(is_void=False)

    def void(self):
        """Rows kept for history but excluded from every total."""
        return self.filter(is_void=True)


class CurrentAccountMovement(models.Model):
    class Meta:
        verbose_name = _("Account Movement")
        verbose_name_plural = _("Account Movements")
        indexes = [
            models.Index(fields=["current_account", "-date"]),
            models.Index(fields=["book", "due_date"]),
            models.Index(fields=["movement_type"]),
        ]
        ordering = ["-date", "-id"]

    MOVEMENT_TYPES = [
        ("opening",          _("Opening Balance")),
        ("order_sale",       _("Sales Order")),
        ("invoice_sale",     _("Sales Invoice")),
        ("invoice_purchase", _("Purchase Invoice")),
        ("return_sale",      _("Sales Return")),
        ("return_purchase",  _("Purchase Return")),
        ("collection",       _("Collection")),
        ("payment",          _("Payment")),
        ("advance_in",       _("Advance Received")),
        ("advance_out",      _("Advance Given")),
        ("interest",         _("Interest / Late Fee")),
        ("discount",         _("Discount")),
        # A debt the book has given up on — a customer who will not pay and
        # has been let off. Its own type rather than an adjustment because
        # it is a loss, and a loss has to reach the P&L as one: filed under
        # "adjustment" it could only ever be parked in Suspense.
        ("write_off",        _("Bad Debt Written Off")),
        # The small difference left on an account once it is otherwise
        # settled — a customer who overpaid by a few lira and will not be
        # refunded, or underpaid by a few and has been let off. Either way
        # round, so the account can be brought to zero without parking the
        # difference in Suspense: kept, it is Other Income; let go, it is an
        # operating cost, too small and too ordinary to count as bad debt.
        ("balance_close",    _("Balance Closing Difference")),
        ("adjustment",       _("Offset / Adjustment")),
        # The book's valuation of a foreign-currency balance, brought up to
        # date. It moves what the balance is WORTH in base and never what
        # the customer owes: they owe the same euros before and after. Its
        # own type so "how much did the rate move us this year" is one line
        # (5900) rather than a search through adjustments.
        ("fx_adjustment",    _("Exchange Rate Difference")),
        ("check_in",         _("Check/Note Received")),
        ("check_out",        _("Check/Note Given")),
        # Import markers, stamped by migration 0086's backfill on rows
        # carried over from the old system. Unrelated to the removed
        # AssetAccountsReceivable / LiabilityAccountsPayable tables, and
        # kept because live rows still carry them. Never user-picked —
        # see views_accounts._HIDDEN_MOVEMENT_TYPES.
        ("legacy_ar",        _("Legacy - Receivable")),
        ("legacy_ap",        _("Legacy - Payable")),
        # The other book's half of a movement posted on a mirrored
        # inter-company account. Written by services_mirror, never picked
        # by a user, and deliberately none of the settling types: a mirrored
        # payment is not a payment in this book — no cash moved here — so it
        # must not reach the payments list or a cash box.
        ("intercompany",     _("Inter-company mirror")),
    ]

    current_account     = models.ForeignKey(CurrentAccount, on_delete=models.CASCADE, related_name="movements")
    book     = models.ForeignKey("accounting.Book", on_delete=models.CASCADE, related_name="current_account_movements")
    date     = models.DateField()
    due_date = models.DateField(null=True, blank=True)

    amount        = models.DecimalField(max_digits=14, decimal_places=2)
    currency      = models.ForeignKey("accounting.CurrencyCategory", on_delete=models.PROTECT)
    # 8 decimals, not 6. A rate is only ever read back multiplied by an
    # amount, and 6 decimals quantise the PRODUCT: at 43,940 TRY one step
    # of the sixth decimal moves the base total by 4.4 cents, so $913.00
    # was simply not reachable — 912.99 and 913.03 were. Whoever typed the
    # figure they actually converted at watched it come back as a different
    # one. max_digits widens in step so the integer range is unchanged;
    # every rate on the book is below 1.0 in any case, since these are
    # stored as currency→base (TRY→USD ≈ 0.0208).
    exchange_rate = models.DecimalField(max_digits=16, decimal_places=8, default=Decimal("1.00000000"),
                                        help_text="Rate from movement currency to base (USD)")
    amount_base   = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"),
                                        help_text="Amount normalized to base currency (USD)")
    # The same thing again toward the ACCOUNT's currency, for an account kept
    # in one other than the book's: a dollar payment to a lira supplier is
    # worth 1.0 in the book and ~48.5 on the supplier's account. Only set
    # where the posting document stated one — see CurrentAccount.in_own_currency,
    # which falls back to the published rate for the row's date.
    account_rate  = models.DecimalField(max_digits=16, decimal_places=8, null=True, blank=True,
                                        help_text="Rate from movement currency to the account's "
                                                  "own currency, when that is not the base. "
                                                  "Blank → the published rate for the date.")

    movement_type = models.CharField(max_length=20, choices=MOVEMENT_TYPES)

    source_type = models.ForeignKey(ContentType, on_delete=models.SET_NULL, null=True, blank=True)
    source_id   = models.PositiveIntegerField(null=True, blank=True)
    source      = GenericForeignKey("source_type", "source_id")

    description = models.CharField(max_length=300, blank=True)
    reference   = models.CharField(max_length=50,  blank=True, help_text="Invoice no, check no, etc.")
    # The order a hand-entered credit is against — a discount given for
    # faulty goods, say. Not `source`: a source owns its row and recomputes
    # it, where this only says which order the credit concerns, so its
    # credit note is numbered after that order (credit_note_number). A
    # sales return knows its order through `source` already.
    order = models.ForeignKey(
        "operating.Order", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="account_credits",
        help_text="The order this credit is against, when it concerns one.",
    )

    # Kept for history, excluded from every total. Set on both halves of
    # a cancelled document's pair — see CurrentAccountMovementQuerySet. Stored
    # rather than derived so a balance and a statement cannot reach
    # different answers about the same row; migration 0086 backfills it
    # from the predicate the statement used to recompute per render.
    is_void = models.BooleanField(
        default=False, db_index=True,
        help_text="Excluded from balances and statements, but kept on the "
                  "record — one half of a cancelled document's pair.",
    )

    # Set only on a mirror row: the movement on the paired account it copies.
    # CASCADE, so cancelling or deleting the original takes its mirror with
    # it. A mirror is changed only through its original — see save().
    mirror_of = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="mirror",
        editable=False,
        help_text="The movement on the paired inter-company account this row mirrors.",
    )
    # Set only on the row that takes a mirror's other side onto one of
    # this book's own accounts: Ergene moved Nadya's debt onto Laleli, and
    # Laleli says Nadya now owes Laleli (CurrentAccountTransfer
    # .mirror_current_account). Locked like the mirror, and gone with it.
    counterpart_of = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="counterpart",
        editable=False,
        help_text="The mirror row whose other side this row carries.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="created_current_account_movements")

    objects = CurrentAccountMovementQuerySet.as_manager()

    # Types that change what the account OWES, as opposed to settling it.
    # They are entered in the account's own currency, the way an invoice is:
    # a lira adjustment on a dollar account would be a lira debt the account
    # does not keep. Settling types — collections, payments, advances,
    # checks — stay free: paying a lira debt in dollars is ordinary, and
    # converting that is what the account's rate is for.
    DEBT_TYPES = frozenset({
        "opening", "order_sale", "invoice_sale", "invoice_purchase",
        "return_sale", "return_purchase", "interest", "discount", "write_off", "balance_close",
        "adjustment", "legacy_ar", "legacy_ap",
    })

    # Which way each type moves the balance, for the types that only ever go
    # one way. A sale is always owed more and a collection always owed less;
    # on the live books every row of these types agreed but one. Opening
    # balances and adjustments are absent because they genuinely go either
    # way, and so is a discount: one we give a customer is a credit, one a
    # supplier gives us a debit (services_posting.DEBIT_CONTRA_BY_TYPE). Checked on the hand-entry screens only — see
    # direction_problem — so documents that post their own rows are
    # untouched.
    DEBIT_ONLY_TYPES = frozenset({
        "order_sale", "invoice_sale", "interest", "payment", "advance_out",
        "return_purchase", "check_out",
    })
    CREDIT_ONLY_TYPES = frozenset({
        "collection", "invoice_purchase", "return_sale",
        "write_off", "advance_in", "check_in",
    })

    @property
    def is_credit_note(self):
        """Whether this row prints as a credit note: a credit that takes
        back a sale — its other leg is Sales (4000), as a credited
        discount's or a sales return's is. Kept rows only."""
        from .services_posting import CONTRA_BY_TYPE
        return (not self.is_void and self.amount is not None and self.amount < 0
                and CONTRA_BY_TYPE.get(self.movement_type) == "4000")

    @property
    def credit_order(self):
        """The order this credit note is against: the one named on the row,
        else the order that posted it (a sales return). None for neither."""
        if self.order_id:
            return self.order
        if self.source_id and self.source_type_id:
            model = self.source_type.model_class()
            if model is not None and model.__name__ == "Order":
                return model.objects.filter(pk=self.source_id).first()
        return None

    @classmethod
    def fixed_direction(cls, movement_type):
        """'debit', 'credit', or None when the type may go either way."""
        if movement_type in cls.DEBIT_ONLY_TYPES:
            return "debit"
        if movement_type in cls.CREDIT_ONLY_TYPES:
            return "credit"
        return None

    @classmethod
    def direction_problem(cls, movement_type, direction, existing=None):
        """Why this type cannot go this way, or None when it can.

        An existing row keeps the direction it already has as long as its
        type is unchanged, so opening an old row that went the other way to
        fix its description does not refuse to save.
        """
        fixed = cls.fixed_direction(movement_type)
        if fixed is None or fixed == direction:
            return None
        if existing is not None and existing.movement_type == movement_type:
            was = "debit" if existing.amount >= 0 else "credit"
            if was == direction:
                return None
        label = dict(cls.MOVEMENT_TYPES).get(movement_type, movement_type)
        if fixed == "debit":
            return _("A %(type)s always increases what the account owes, so it is a debit.") % {"type": label}
        return _("A %(type)s always reduces what the account owes, so it is a credit.") % {"type": label}

    # A closing difference is the few units left once an account is settled,
    # and it goes to 5100/4900 without anyone looking twice. So it is held to
    # 1% of what the account has traded, and never less than the floor: a
    # large amount let go is bad debt, and a large cut from a supplier is a
    # discount or a return — each with a line of its own in the P&L.
    CLOSING_LIMIT_SHARE = Decimal("0.01")
    CLOSING_LIMIT_FLOOR_BASE = Decimal("3.00")
    # What "traded" counts: what the account was invoiced or charged, plus
    # the balances it arrived with from the old system.
    TRADING_TYPES = frozenset({
        "order_sale", "invoice_sale", "invoice_purchase",
        "opening", "legacy_ar", "legacy_ap",
    })

    @classmethod
    def closing_limit_base(cls, current_account):
        """The largest closing difference this account allows, in base."""
        traded = sum(
            (abs(a) for a in current_account.movements.live()
             .filter(movement_type__in=cls.TRADING_TYPES)
             .values_list("amount_base", flat=True)),
            Decimal("0.00"),
        )
        limit = (traded * cls.CLOSING_LIMIT_SHARE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return max(limit, cls.CLOSING_LIMIT_FLOOR_BASE)

    @classmethod
    def closing_limit_problem(cls, current_account, movement_type, direction,
                              amount, currency, on_date, existing=None):
        """Why this closing difference is too large, or None when it is not.

        Compared in base, and reported in the account's own currency with the
        type that fits instead. An existing row saved with its type and
        amount unchanged is let through, so one entered before the limit can
        still have its description fixed.
        """
        if movement_type != "balance_close":
            return None
        amount = abs(Decimal(amount))
        if (existing is not None and existing.movement_type == movement_type
                and abs(existing.amount) == amount
                and existing.currency_id == currency.pk):
            return None

        from accounting.services import get_exchange_rate
        base_code = getattr(settings, "BASE_CURRENCY_CODE", "USD")
        if currency.code == base_code:
            amount_base = amount
        else:
            rate = get_exchange_rate(currency.code, base_code, on_date=on_date)
            if not rate:
                # Without a rate there is nothing to measure it against;
                # refusing would block every entry while the feed is down.
                return None
            amount_base = amount * Decimal(str(rate))

        limit_base = cls.closing_limit_base(current_account)
        if amount_base <= limit_base:
            return None

        # The limit as the user reads it: in the account's own currency.
        own = current_account.default_currency
        limit_shown, code_shown = limit_base, base_code
        if own is not None and own.code != base_code:
            rate = get_exchange_rate(base_code, own.code, on_date=on_date)
            if rate:
                limit_shown = (limit_base * Decimal(str(rate))).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP)
                code_shown = own.code
        limit_text = f"{limit_shown:,.2f} {code_shown}"

        # Which type fits depends on which way the difference moves the
        # balance, measured before this row.
        balance = current_account.cached_balance or Decimal("0.00")
        if existing is not None and not existing.is_void:
            balance -= existing.amount_base or Decimal("0.00")
        if balance > 0 and direction == "credit":
            hint = _("If the account will not pay it, use Bad Debt Written Off.")
        elif balance < 0 and direction == "debit":
            hint = _("If the supplier gave you a reduction, use Discount; "
                     "if goods went back, use Purchase Return.")
        else:
            hint = _("A closing difference brings a balance to zero; "
                     "this one moves it away.")
        return _("This is too large for a closing difference (limit: 1%% of the "
                 "account's trading, at least $3 — %(limit)s). %(hint)s") % {
            "limit": limit_text, "hint": hint}

    def __str__(self):
        sign = "+" if self.amount >= 0 else ""
        return f"{self.current_account.code} | {self.date} | {sign}{self.amount} {self.currency.code}"

    def entered_rate(self):
        """A rate the document that posted this row says applies.

        The same precedence CashTransactionEntry.resolve_exchange_rate has
        always used, which this model was missing: whoever recorded the
        transaction was there, and a cash exchange at the döviz bürosu is
        not the mid-market rate. Without this the rate typed on the payment
        form reached the cash ledger and stopped — the current account movement went on
        converting at the published rate, so the figure the operator
        corrected was not the figure their balance moved by.

        Only documents that opt in are asked, via `ledger_exchange_rate()`.
        Merely HAVING an exchange_rate field is not enough to be consulted:
        Invoice's carries a default of 1.000000 and no view ever sets it, so
        reading that field would convert every foreign-currency invoice at
        par — which is the very confusion between "unset" and "one to one"
        that Payment.exchange_rate is nullable to avoid.

        Returns None for "nobody said", which is what lets the published
        rate apply instead.
        """
        return self._stated_by_source("ledger_exchange_rate")

    def entered_account_rate(self):
        """`entered_rate`, toward the account's own currency instead of base.

        Asked through `ledger_account_rate()`, on the same opt-in terms.
        """
        return self._stated_by_source("ledger_account_rate")

    # Rows filed as an `adjustment` because no money moved through the book
    # (accounting.views._post_paid_by_account, CurrentAccountTransfer.post),
    # named on a statement by what they are rather than by the type they
    # were filed under.
    LABEL_BY_SOURCE = {
        "equityexpense": _("Expense"),
        "equitydivident": _("Dividend"),
        "currentaccounttransfer": _("Transfer"),
    }

    @property
    def type_label(self):
        """What a statement calls this row.

        The type, except where the document behind the row says more: an
        expense or a dividend somebody's account paid, or a transfer between
        two accounts (a customer paying Dad by hand), is an "Offset /
        Adjustment" by type, which reads as a correction when it is none.
        """
        if self.movement_type == "adjustment" and self.source_type_id:
            model = ContentType.objects.get_for_id(self.source_type_id).model
            if model in self.LABEL_BY_SOURCE:
                return self.LABEL_BY_SOURCE[model]
        return self.get_movement_type_display()

    def _stated_by_source(self, method):
        """The rate the posting document returns from `method`, or None."""
        if not (self.source_type_id and self.source_id):
            return None
        model = self.source_type.model_class()
        if model is None or not callable(getattr(model, method, None)):
            # Asked of the CLASS, so the common case — an invoice, an
            # order — costs no query at all.
            return None
        # Deliberately NOT self.source: the generic FK caches its target on
        # first access, and this method is what first accesses it. An edit
        # then re-saves the very same movement instance
        # (resync_posted_movement reuses payment.posted_movement), so the
        # cache would hand back the payment as it was BEFORE the new rate
        # was typed — and the correction would appear to save while the
        # balance kept the old figure.
        source = model.objects.filter(pk=self.source_id).first()
        if source is None:
            return None
        rate = getattr(source, method)()
        return Decimal(str(rate)) if rate else None

    def check_currency(self):
        """Refuse a manual debt-changing row in a currency other than the account's.

        Only rows nobody's document posted. A row with a source follows its
        document: an invoice is held to the same rule on Invoice, while a
        transfer posts both legs in one currency on purpose, and an order
        or an expense carries its own. An existing row that already broke
        the rule — fourteen lira adjustments on dollar accounts predate it —
        may be saved as it is; changing its currency, account or type
        brings it under the rule like a new one.
        """
        # A mirror follows its original's currency, whatever this account keeps.
        if (self.source_type_id or self.mirror_of_id or self.counterpart_of_id
                or self.movement_type not in self.DEBT_TYPES
                or not self.current_account_id
                or self.currency_id == self.current_account.default_currency_id):
            return
        if self.pk:
            before = (CurrentAccountMovement.objects.filter(pk=self.pk)
                      .values("currency_id", "current_account_id", "movement_type").first())
            if (before and before["currency_id"] == self.currency_id
                    and before["current_account_id"] == self.current_account_id
                    and before["movement_type"] in self.DEBT_TYPES):
                return
        raise ValidationError(
            _("%(type)s movements must be in the account's currency (%(currency)s). "
              "Only collections, payments, advances and checks can be in another currency.")
            % {"type": self.get_movement_type_display(),
               "currency": self.current_account.default_currency.code})

    # Raised when a mirror row is changed any way but through its original.
    MIRROR_LOCKED = _("This entry mirrors one in the other book. Change it "
                      "there and this one follows.")

    def save(self, *args, **kwargs):
        # A mirror edited on its own is how the two books drift apart, so
        # only services_mirror may write one, and it says so with the flag.
        if (self.mirror_of_id or self.counterpart_of_id) and not getattr(self, "_mirror_sync", False):
            raise ValidationError(self.MIRROR_LOCKED)
        self.check_currency()
        base_code = getattr(settings, "BASE_CURRENCY_CODE", "USD")
        if self.currency.code == base_code:
            self.exchange_rate = Decimal("1.000000")
            self.amount_base = self.amount.quantize(Decimal("0.01"))
        elif not self.amount_base:
            rate = self.entered_rate()
            if rate is None:
                from accounting.services import get_exchange_rate
                # The rate on the movement's own date — a backdated row is
                # worth what it was worth then.
                rate = get_exchange_rate(
                    self.currency.code, base_code, on_date=self.date
                ) or Decimal("1.000000")
            self.exchange_rate = Decimal(str(rate))
            self.amount_base = (self.amount * self.exchange_rate).quantize(Decimal("0.01"))

        # Re-asked on every save, as the base rate is on a resync: the
        # payment's currency or its rate may just have been edited. A row
        # already in the account's currency converts nothing, so holds none.
        own = self.current_account.own_currency if self.current_account_id else None
        if own is None or self.currency_id == own.pk:
            self.account_rate = None
        elif self.source_type_id:
            self.account_rate = self.entered_account_rate()

        if not self.book_id and self.current_account_id:
            self.book_id = self.current_account.book_id

        with transaction.atomic():
            super().save(*args, **kwargs)
            self.current_account.recompute_balance(save=True)

    def delete(self, *args, **kwargs):
        # Deleting the original removes its mirror by CASCADE, which does not
        # come through here. Deleting the mirror alone would unbalance the pair.
        if (self.mirror_of_id or self.counterpart_of_id) and not getattr(self, "_mirror_sync", False):
            raise ValidationError(self.MIRROR_LOCKED)
        return super().delete(*args, **kwargs)


# ---------------------------------------------------------------------------
# 3. CurrentAccountSettings — per-book counters & defaults
# ---------------------------------------------------------------------------
class CurrentAccountSettings(models.Model):
    class Meta:
        verbose_name = "Account Settings"
        verbose_name_plural = "Account Settings"

    book = models.OneToOneField("accounting.Book", on_delete=models.CASCADE, related_name="current_account_settings")

    next_current_account_seq    = models.PositiveIntegerField(default=1)
    next_invoice_seq = models.PositiveIntegerField(default=1)
    next_payment_seq = models.PositiveIntegerField(default=1)

    # The year each sequence last issued in. A document number carries the
    # year (INV-2026-000108), and the sequence restarts when the year
    # turns, so these say whether the number about to be issued belongs to
    # the run in progress or opens a new one.
    #
    # Null means "never issued under this rule". A book that has issued
    # nothing simply starts, and the migration stamps the CURRENT year on
    # the books that have — without it, the first document after the
    # deploy would read the null as a new year and restart a sequence
    # that is at 109, straight into a number already on a customer's
    # invoice.
    #
    # There is deliberately no year on the current-account counter: an
    # account code is ACC-088, with no year in it, so restarting it would
    # hand out a code the book already has.
    invoice_seq_year = models.PositiveSmallIntegerField(null=True, blank=True)
    payment_seq_year = models.PositiveSmallIntegerField(null=True, blank=True)

    # ACC, not the old Turkish abbreviation: that term was dropped from the
    # interface, and a book created today should not start minting codes in it. Per-book, so
    # a book already running another prefix keeps it — and the codes it has
    # already issued are never rewritten.
    current_account_code_prefix  = models.CharField(max_length=10, default="ACC")
    current_account_code_padding = models.PositiveSmallIntegerField(default=3)

    default_tax_rate          = models.DecimalField(max_digits=5, decimal_places=2,
                                                    default=Decimal("20.00"))
    default_payment_term_days = models.PositiveIntegerField(default=30)
    default_currency = models.ForeignKey(
        "accounting.CurrencyCategory",
        on_delete=models.PROTECT,
        null=True, blank=True,
        related_name="current_account_settings_default",
    )


    def __str__(self):
        return f"Current account settings ({self.book.name})"

    def next_current_account_code(self):
        """Generate the next account code and bump the counter atomically."""
        with transaction.atomic():
            locked = CurrentAccountSettings.objects.select_for_update().get(pk=self.pk)
            code = f"{locked.current_account_code_prefix}-{str(locked.next_current_account_seq).zfill(locked.current_account_code_padding)}"
            locked.next_current_account_seq += 1
            locked.save(update_fields=["next_current_account_seq"])
            return code

    def next_invoice_number(self, series="INV"):
        """
        Generate the next invoice number using the brand prefix + 4-digit
        year + zero-padded sequence (e.g. KRV20250000013). Falls back to
        the dashed `INV-YEAR-NNNNNN` shape when no brand prefix is set
        (the default for the demfirat brand) so numbers stay readable.

        Counter is per book — all series share the same sequence so the
        number is globally unique within a book regardless of the
        invoice type.
        """
        from django.utils import timezone

        with transaction.atomic():
            locked = CurrentAccountSettings.objects.select_for_update().get(pk=self.pk)
            year = timezone.now().year
            # A new year opens a new run. Numbers already issued keep the
            # year they were issued under, so nothing collides: INV-2027-
            # 000001 is free however far 2026 got.
            if locked.invoice_seq_year != year:
                locked.next_invoice_seq = 1
                locked.invoice_seq_year = year
            seq = locked.next_invoice_seq
            number = f"{series}-{year}-{str(seq).zfill(6)}"
            locked.next_invoice_seq += 1
            locked.save(update_fields=["next_invoice_seq", "invoice_seq_year"])
            return number

    @classmethod
    def for_book(cls, book):
        obj, _ = cls.objects.get_or_create(book=book)
        return obj


# ---------------------------------------------------------------------------
# 4. Invoice
# ---------------------------------------------------------------------------
class Invoice(models.Model):
    # A purchase's documents (erp.Attachment): the supplier's invoice,
    # delivery notes, photos of the goods.
    attachments = attachments_relation()

    class Meta:
        verbose_name = _("Invoice")
        verbose_name_plural = _("Invoices")
        unique_together = ("book", "series", "number")
        indexes = [
            models.Index(fields=["book", "-date"]),
            models.Index(fields=["current_account", "-date"]),
            models.Index(fields=["status"]),
            models.Index(fields=["due_date"]),
        ]
        ordering = ["-date", "-id"]

    INVOICE_TYPES = [
        ("sales",           _("Sales Invoice")),
        ("purchase",        _("Purchase Invoice")),
        ("sales_return",    _("Sales Return")),
        ("purchase_return", _("Purchase Return")),
        ("proforma",        _("Proforma")),
    ]
    # A purchase is ordered, then received (the supplier is charged) or
    # cancelled. Payments settle the supplier's account, not one purchase,
    # so there is no paid status.
    STATUS_CHOICES = [
        ("ordered",   _("Ordered")),
        ("received",  _("Received")),
        ("cancelled", _("Cancelled")),
    ]

    current_account   = models.ForeignKey(CurrentAccount, on_delete=models.PROTECT, related_name="invoices")
    book   = models.ForeignKey("accounting.Book", on_delete=models.PROTECT, related_name="invoices")

    series = models.CharField(max_length=10, default="INV")
    number = models.CharField(max_length=30)
    type   = models.CharField(max_length=20, choices=INVOICE_TYPES, default="sales")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="ordered")

    date          = models.DateField()
    due_date      = models.DateField()
    delivery_date = models.DateField(null=True, blank=True)
    # Purchases: the day the goods arrived. A purchase ORDER is dated when
    # it was placed, but nothing is owed until the goods come in, so the
    # supplier is charged on this date (posting_date), not on `date`.
    received_on   = models.DateField(null=True, blank=True)
    # Why it was cancelled. Required for every cancel: typed by whoever
    # cancels a purchase, or naming the customer order that took it with it.
    cancel_reason = models.TextField(blank=True, default="")

    # Optional link to an existing sales order
    order = models.ForeignKey(
        "operating.Order", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="invoices",
    )

    currency      = models.ForeignKey("accounting.CurrencyCategory", on_delete=models.PROTECT)
    exchange_rate = models.DecimalField(max_digits=14, decimal_places=6,
                                        default=Decimal("1.000000"))

    # ── Purchases: the two-step order → goods-receipt flow ────────────
    # A purchase is entered as a DRAFT order first (no stock, no debt) and
    # only becomes real stock when it is confirmed. These two fields are
    # what carries it across that gap; both stay set afterwards.
    #
    # intake_warehouse — the depot this purchase is (or was) received into.
    #   Previously re-derived from surviving rolls, which quietly made a
    #   purchase uneditable once its roll links were orphaned, and can't
    #   work at all for a draft that has no rolls yet.
    # intake_plan — the receipt exactly as the goods-receipt page posts it
    #   (products → variants → rolls, with the intended SKUs and any typed
    #   barcodes). Draft: this IS the document, replayed on confirm.
    #   Confirmed: kept as the record of what was received.
    intake_warehouse = models.ForeignKey(
        "operating.Warehouse", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="purchase_invoices",
    )
    intake_plan = models.JSONField(null=True, blank=True)

    # for_order — the CUSTOMER order a purchase is bought for, when stock
    # is ordered in because a client asked for something the shelves don't
    # have. Purchases only. Deliberately not `order` above: an invoice with
    # `order` set skips its ledger posting (the order's own billing covers
    # it), which on a purchase would silently drop what we owe the supplier.
    # On receipt, the rolls this purchase brings in are reserved for it —
    # see operating.order_purchases.
    for_order = models.ForeignKey(
        "operating.Order", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="supplier_purchases",
    )

    # Totals (auto-recomputed from items)
    subtotal        = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    discount_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    tax_amount      = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    other_charges   = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    total           = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))

    # Payment tracking (set by allocations in Phase 3)
    paid_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    balance     = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))

    # The CurrentAccountMovement that posted this invoice to the ledger (set on issue()).
    # Cancellation DELETES the movement (SET_NULL clears this pointer).
    posted_movement = models.OneToOneField(
        CurrentAccountMovement, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="invoice",
    )

    # e-Archive / e-Invoice integration placeholders
    earsiv_uuid    = models.CharField(max_length=50, blank=True)
    earsiv_status  = models.CharField(max_length=20, blank=True)
    earsiv_pdf_url = models.URLField(blank=True)

    # ── Consignee snapshot (overrides current account values on THIS invoice).
    # Blank → fall back to invoice.current account.* in the template. Letting
    # users edit these per-invoice means they can correct typos or
    # use a different shipping address without polluting the current account
    # master record.
    bill_to_name        = models.CharField(max_length=200, blank=True)
    bill_to_address     = models.TextField(blank=True)
    bill_to_city        = models.CharField(max_length=100, blank=True)
    bill_to_country     = models.CharField(max_length=50,  blank=True)
    bill_to_phone       = models.CharField(max_length=30,  blank=True)
    bill_to_email       = models.CharField(max_length=200, blank=True)
    bill_to_tax_office  = models.CharField(max_length=100, blank=True)
    bill_to_tax_number  = models.CharField(max_length=20,  blank=True)

    # ── Issuer snapshot (overrides BRAND_* settings on THIS invoice). #
    issuer_name        = models.CharField(max_length=200, blank=True)
    issuer_address     = models.TextField(blank=True)
    issuer_phone       = models.CharField(max_length=30,  blank=True)
    issuer_fax         = models.CharField(max_length=30,  blank=True)
    issuer_email       = models.CharField(max_length=200, blank=True)
    issuer_tax_office  = models.CharField(max_length=100, blank=True)
    issuer_tax_number  = models.CharField(max_length=20,  blank=True)

    notes      = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="created_invoices")

    def __str__(self):
        return f"{self.display_number} | {self.current_account.name} | {self.total} {self.currency.code}"

    # -- helpers -----------------------------------------------------------
    @property
    def issuer_display_name(self):
        """Who this invoice says it is from.

        Precedence: the per-invoice snapshot, then the issuing book's
        name — the same one every other document of that book signs
        with (Book.effective_brand_name).
        """
        explicit = (self.issuer_name or "").strip()
        if explicit:
            return explicit
        from accounting.services_accounts import brand_name_for
        return brand_name_for(self.book if self.book_id else None)

    @property
    def display_number(self):
        """How this invoice is named on screen and in ledger descriptions.

        next_invoice_number() already bakes the series into the number
        ("FAT-2026-000071"), so the long-standing habit of rendering
        `series`-`number` printed it twice — "FAT-FAT-2026-000071", and
        once purchases were renamed, "Purchase-Purchase-2026-000072".

        Joining is kept as the fallback for rows whose number does NOT
        embed the series: hand-typed numbers, and the old brand-prefix
        shape (BLN20260000013)."""
        num = (self.number or "").strip()
        series = (self.series or "").strip()
        if not num:
            return series
        if not series or num.upper().startswith(series.upper() + "-"):
            return num
        return f"{series}-{num}"

    @property
    def is_outgoing(self):
        """True for sales-side invoices (we send them to customer)."""
        return self.type in ("sales", "proforma", "purchase_return")

    @property
    def is_incoming(self):
        """True for purchase-side invoices (we receive them from supplier)."""
        return self.type in ("purchase", "sales_return")

    @property
    def ledger_sign(self):
        """
        Sign applied when posting to CurrentAccountMovement.
            sales / proforma           → +  (current account owes us more)
            purchase                   → −  (we owe current account more)
            sales_return               → −  (we owe back to customer)
            purchase_return            → +  (supplier owes back to us)
        Proforma is excluded from posting at the call site, but kept here
        for completeness.
        """
        return +1 if self.type in ("sales", "proforma", "purchase_return") else -1

    @property
    def movement_type(self):
        return {
            "sales":           "invoice_sale",
            "purchase":        "invoice_purchase",
            "sales_return":    "return_sale",
            "purchase_return": "return_purchase",
            "proforma":        "invoice_sale",
        }[self.type]

    @property
    def posting_date(self):
        """The date this invoice is charged to its account on: a purchase
        on the day its goods arrived, everything else on its own date."""
        return self.received_on or self.date

    def check_currency(self):
        """Refuse an invoice in a currency other than its account's.

        An invoice is what the account owes, and the account keeps its debt
        in one currency — see CurrentAccount.currency_is_locked. Every path
        that makes one already follows this (a goods receipt restates its
        lines, an order's invoice takes the account's currency); this is the
        guard for the ones that let a person pick. An existing invoice left
        as it is always saves, so no old document becomes unsaveable.
        """
        if (not self.current_account_id or not self.currency_id
                or self.currency_id == self.current_account.default_currency_id):
            return
        if self.pk:
            before = (Invoice.objects.filter(pk=self.pk)
                      .values("currency_id", "current_account_id").first())
            if (before and before["currency_id"] == self.currency_id
                    and before["current_account_id"] == self.current_account_id):
                return
        raise ValidationError(
            _("An invoice must be in its account's currency (%(currency)s).")
            % {"currency": self.current_account.default_currency.code})

    def save(self, *args, **kwargs):
        self.check_currency()
        super().save(*args, **kwargs)

    # -- totals ------------------------------------------------------------
    def recompute_totals(self, save=True):
        agg = self.items.aggregate(
            sub=Sum("subtotal"),
            disc=Sum("discount_amount"),
            tax=Sum("tax_amount"),
            tot=Sum("total"),
        )
        self.subtotal        = agg["sub"]  or Decimal("0.00")
        self.discount_amount = agg["disc"] or Decimal("0.00")
        self.tax_amount      = agg["tax"]  or Decimal("0.00")
        items_total          = agg["tot"]  or Decimal("0.00")
        self.total           = items_total + (self.other_charges or Decimal("0.00"))
        self.balance         = self.total - (self.paid_amount or Decimal("0.00"))
        if save:
            Invoice.objects.filter(pk=self.pk).update(
                subtotal=self.subtotal,
                discount_amount=self.discount_amount,
                tax_amount=self.tax_amount,
                total=self.total,
                balance=self.balance,
            )

    def recompute_payment(self, save=True):
        """
        Recalculate paid_amount and balance from PaymentAllocations.
        Called after a Payment is confirmed/cancelled and after each allocation save.
        The status is left alone: being paid is not a stage of a purchase.
        """
        agg = self.allocations.filter(payment__status="confirmed").aggregate(
            paid=Sum("amount"),
        )
        self.paid_amount = agg["paid"] or Decimal("0.00")
        self.balance     = self.total - self.paid_amount

        if save:
            Invoice.objects.filter(pk=self.pk).update(
                paid_amount=self.paid_amount,
                balance=self.balance,
            )

    # -- lifecycle ---------------------------------------------------------
    def receive(self, user=None):
        """Ordered → Received.

        Sign / amount rules:
        - Standalone invoice (no linked order) → posts +/- total to the
          ledger. This invoice IS the financial event.
        - Invoice from an existing Order → posts amount = 0 to the
          ledger. The order_sale movement created when the order was
          placed already accounts for the receivable; we just want a
          row in the statement that says "Sales Invoice FAT-XXX
          issued" as a paper-trail marker, with no double counting.
        """
        if self.status != "ordered":
            raise ValidationError(f"Only an ordered purchase can be received (current status: {self.status}).")
        if self.type == "proforma":
            # Proforma doesn't hit the ledger — only flips status
            self.status = "received"
            self.save(update_fields=["status", "updated_at"])
            return None
        if not self.items.exists():
            raise ValidationError("Cannot receive a purchase with no items.")

        # An invoice raised against an order posts NOTHING. The order_sale
        # movement already carries the receivable, so this used to write a
        # 0.00 row purely to record that a document existed — a line on the
        # statement that could never explain how the balance got from the
        # row above it to the row below, which is the only job a statement
        # row has. Invoices are listed on the account page in their own
        # card, which is where "was this invoiced?" belongs.
        #
        # A STANDALONE invoice is a different animal and still posts: for a
        # purchase receipt or a sale with no order behind it, this movement
        # IS the debt and nothing else would create it.
        if self.order_id:
            self.status = "received"
            self.save(update_fields=["status", "updated_at"])
            return None

        amount_signed = self.total * Decimal(self.ledger_sign)

        movement = CurrentAccountMovement.objects.create(
            current_account=self.current_account,
            book=self.book,
            date=self.posting_date,
            due_date=self.due_date,
            amount=amount_signed,
            currency=self.currency,
            movement_type=self.movement_type,
            description=f"{self.get_type_display()} {self.display_number}",
            reference=f"{self.display_number}",
            source_type=ContentType.objects.get_for_model(Invoice),
            source_id=self.pk,
            created_by=user.member if user and hasattr(user, "member") else None,
        )
        self.posted_movement = movement
        self.status = "received"
        self.save(update_fields=["status", "posted_movement", "updated_at"])
        return movement

    def resync_posted_movement(self, user=None):
        """Refresh the ledger row after totals/date/currency change on an
        already-received purchase. Order-attached invoices post no row at all
        (the order carries the receivable); standalone invoices get
        amount/desc/date refreshed in place on the SAME CurrentAccountMovement
        (never delete+recreate — that would break anything referencing it
        by id).

        If `posted_movement` is somehow missing on a received
        invoice (should not happen in normal flow, since issue() always sets
        it in the same transaction as status→received), post a fresh one
        instead of silently doing nothing — a purchase/sales edit that
        changes the total must never leave the current account balance stale.
        """
        if self.status != "received":
            return None
        # Nothing to keep in step for an order-attached invoice — it posts
        # no row. Returning early matters as much as issue() not creating
        # one: the `mv is None` branch below exists to repost a movement
        # that went missing, and without this guard every edit would
        # resurrect exactly the 0.00 row we stopped writing.
        if self.order_id:
            return None

        amount = self.total * Decimal(self.ledger_sign)

        mv = self.posted_movement
        if mv is None:
            mv = CurrentAccountMovement.objects.create(
                current_account=self.current_account, book=self.book, date=self.posting_date,
                due_date=self.due_date,
                amount=amount, currency=self.currency, movement_type=self.movement_type,
                description=f"{self.get_type_display()} {self.display_number}",
                reference=f"{self.display_number}",
                source_type=ContentType.objects.get_for_model(Invoice),
                source_id=self.pk,
                created_by=user.member if user and hasattr(user, "member") else None,
            )
            self.posted_movement = mv
            self.save(update_fields=["posted_movement", "updated_at"])
            return mv

        mv.amount = amount
        mv.amount_base = Decimal("0")    # force recompute on save
        mv.date = self.posting_date
        mv.due_date = self.due_date
        mv.currency = self.currency
        mv.description = f"{self.get_type_display()} {self.display_number}"
        mv.reference = f"{self.display_number}"
        mv.save()   # CurrentAccountMovement.save() already calls recompute_balance
        return mv

    def cancel(self, user=None, reason=""):
        """
        Cancel a purchase. A received one DELETES its posted CurrentAccountMovement outright
        (mirroring reverse_order_movement's semantics for orders) so the
        current account history shows no trace of the dead invoice, then recomputes
        the balance. An order-attached invoice has no movement to delete —
        it never posted one — so this is a no-op for those beyond the
        status flip.

        Cancellation is TERMINAL — there is no restore path (restore()
        below refuses), which is exactly why deleting beats posting an
        audit counter-pair here: the ledger rows would never be needed
        again and only clutter the current account statement.
        """
        if self.status == "cancelled":
            return
        if self.status == "ordered":
            self.status = "cancelled"
            self.save(update_fields=["status", "updated_at"])
            return

        from django.db import transaction as _tx
        with _tx.atomic():
            # Atomic so a failure between the delete and the status flip
            # can't leave a 'received' purchase with no ledger row (which a
            # later edit would silently re-post via resync_posted_movement).
            self._delete_posted_movement()
            self.status = "cancelled"
            self.save(update_fields=["status", "posted_movement", "updated_at"])

    def unreceive(self, user=None):
        """Received → ordered: the receipt taken back, as if the goods had
        not come in yet. Its ledger row is deleted the way cancel() deletes
        it — the debt never existed, rather than a counter-pair saying it
        was owed and then not — and the received date goes with it. The
        stock it brought in is the caller's to remove first
        (accounting.views_purchase.undo_purchase_receipt)."""
        if self.status != "received":
            raise ValidationError(_gettext("Only a received purchase can have its receipt undone."))
        from django.db import transaction as _tx
        with _tx.atomic():
            self._delete_posted_movement()
            self.status = "ordered"
            self.received_on = None
            self.save(update_fields=["status", "received_on", "posted_movement", "updated_at"])

    def _delete_posted_movement(self):
        """Delete the ledger row this purchase posted, if any, and bring its
        account's balance back in step."""
        if not self.posted_movement_id:
            return
        mv = self.posted_movement
        current_account = mv.current_account
        mv.delete()   # OneToOne is SET_NULL → self.posted_movement clears
        self.posted_movement = None
        if current_account:
            current_account.recompute_balance(save=True)

    def restore(self, user=None, reason=""):
        """
        Cancelled invoices are TERMINAL and can never be reopened: cancel()
        deletes the posted ledger movement (and, for order-attached ones,
        the order itself is terminally cancelled; for purchases the stock
        was hard-deleted), so there is nothing consistent to restore to.
        Kept only so any stale caller fails loudly instead of half-reviving
        an invoice.
        """
        raise ValidationError(_gettext("A cancelled invoice can't be re-opened."))


# ---------------------------------------------------------------------------
# 5. InvoiceItem
# ---------------------------------------------------------------------------
class InvoiceItem(models.Model):
    class Meta:
        verbose_name = _("Invoice Item")
        verbose_name_plural = _("Invoice Items")
        ordering = ["invoice", "line_no", "id"]

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="items")
    line_no = models.PositiveIntegerField(default=1)

    # Optional product/variant link — items can also be free-text
    product = models.ForeignKey(
        "marketing.Product", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="invoice_items",
    )
    variant = models.ForeignKey(
        "marketing.ProductVariant", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="invoice_items",
    )

    # For auto-issued sales invoices (create_invoice_for_order): the
    # order line this item mirrors, so the invoice can show exactly
    # which physical stock items (OrderStockReservation) fulfilled it — same
    # traceability WarehouseProductItem.purchase_invoice_item gives
    # purchase invoices, mirrored for the sales side.
    order_item = models.ForeignKey(
        "operating.OrderItem", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="invoice_items",
    )

    description = models.CharField(max_length=300)
    quantity    = models.DecimalField(max_digits=12, decimal_places=3, default=Decimal("1.000"))
    unit        = models.CharField(max_length=20, default="pcs")

    # 6 decimals, for the reason WarehouseProduct.cost_usd already gives: a
    # price that arrives through an FX division carries genuine sub-cent
    # value, and rounding it AT REST costs real money once meters are
    # multiplied back in. TRY 100.00/m at 0.02077833 is $2.077833 — held as
    # $2.08 it billed $913.95 for a 439.40 m line whose true cost was
    # $913.00. A hand-typed price is still entered in cents; only a
    # converted one uses the room, and compute() still rounds the LINE to
    # cents, which is where rounding belongs. max_digits widens in step so
    # the integer range is unchanged.
    unit_price    = models.DecimalField(max_digits=18, decimal_places=6, default=Decimal("0.00"),
                                        help_text="Unit price excluding VAT")
    discount_rate = models.DecimalField(max_digits=5,  decimal_places=2, default=Decimal("0.00"),
                                        help_text="Discount %")
    tax_rate      = models.DecimalField(max_digits=5,  decimal_places=2, default=Decimal("20.00"),
                                        help_text="VAT %")

    # Computed
    subtotal        = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    discount_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    tax_amount      = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    total           = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))

    def __str__(self):
        return f"#{self.line_no} {self.description[:40]} — {self.total}"

    def compute(self):
        """Recompute the four derived amounts from inputs. Does not save.

        Rounds half UP, explicitly. Decimal's default is ROUND_HALF_EVEN
        (banker's rounding), which sends an exact half to the nearest EVEN
        cent — so 56.90 m × $2.45 = $139.405 billed as $139.40, and the
        same line at a price ending .35 would have gone up instead. Half
        cases are common here because meter quantities carry two decimals
        against a two-decimal price, and "half goes up" is the rule people
        check invoices against. The same rounding is applied to each
        amount, discount included."""
        qty   = self.quantity   or Decimal("0")
        price = self.unit_price or Decimal("0")
        sub   = (qty * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        disc_rate = (self.discount_rate or Decimal("0")) / Decimal("100")
        disc      = (sub * disc_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        net       = sub - disc
        tax_rate  = (self.tax_rate or Decimal("0")) / Decimal("100")
        tax       = (net * tax_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        self.subtotal        = sub
        self.discount_amount = disc
        self.tax_amount      = tax
        self.total           = net + tax

    def save(self, *args, **kwargs):
        self.compute()
        with transaction.atomic():
            super().save(*args, **kwargs)
            if self.invoice_id:
                self.invoice.recompute_totals(save=True)


# Recompute parent on item delete too
from django.db.models.signals import post_delete
from django.dispatch import receiver as _receiver

@_receiver(post_delete, sender=InvoiceItem)
def _invoice_item_deleted(sender, instance, **kwargs):
    try:
        instance.invoice.recompute_totals(save=True)
    except Invoice.DoesNotExist:
        pass


# ---------------------------------------------------------------------------
# 6. Payment — collection / payment
# ---------------------------------------------------------------------------
class Payment(models.Model):
    # Its papers (erp.Attachment): the bank slip, the card slip.
    attachments = attachments_relation()

    class Meta:
        verbose_name = _("Collection / Payment")
        verbose_name_plural = _("Collections / Payments")
        unique_together = ("book", "number")
        indexes = [
            models.Index(fields=["book", "-date"]),
            models.Index(fields=["current_account", "-date"]),
            models.Index(fields=["status"]),
        ]
        ordering = ["-date", "-id"]

    PAYMENT_TYPES = [
        ("collection", _("Collection (from customer)")),
        ("payment",    _("Payment (to supplier)")),
        ("refund_in",  _("Refund to Customer")),
        ("refund_out", _("Refund from Supplier")),
    ]
    METHOD_CHOICES = [
        ("cash",            _("Cash")),
        ("bank_transfer",   _("Bank Transfer / EFT")),
        ("credit_card",     _("Credit Card (POS)")),
        ("check",           _("Check")),
        ("promissory_note", _("Promissory Note")),
        ("offset",          _("Offset")),
        ("other",           _("Other")),
    ]
    STATUS_CHOICES = [
        ("draft",     _("Draft")),
        ("confirmed", _("Confirmed")),
        ("cancelled", _("Cancelled")),
    ]

    current_account = models.ForeignKey(CurrentAccount, on_delete=models.PROTECT, related_name="payments")
    book = models.ForeignKey("accounting.Book", on_delete=models.PROTECT, related_name="payments")

    number = models.CharField(max_length=30)
    type   = models.CharField(max_length=20, choices=PAYMENT_TYPES, default="collection")
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default="bank_transfer")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="draft")

    date          = models.DateField()
    amount        = models.DecimalField(max_digits=14, decimal_places=2,
                                        help_text="Always positive — sign comes from `type`")
    currency      = models.ForeignKey("accounting.CurrencyCategory", on_delete=models.PROTECT)
    # The rate the person recording this payment says applies, to the book's
    # base currency. Null means they did not say, and the published rate for
    # `date` is used instead.
    #
    # Nullable rather than defaulting to 1.000000, because a default is
    # indistinguishable from a deliberate entry: a payment in lira carrying
    # "1.000000" would otherwise read as an instruction to treat one lira as
    # one dollar. Null says nothing, which is what an untouched field means.
    #
    # Eight places, the same as published_rate: at six, a tenge→dollar rate
    # kept four significant digits, so a rate left as fetched came back a
    # cent off the published one and posted a "loss" on 5900.
    exchange_rate = models.DecimalField(max_digits=16, decimal_places=8,
                                        null=True, blank=True,
                                        help_text="Rate to the book's base "
                                                  "currency. Blank → the "
                                                  "published rate for the date.")
    # Toward the ACCOUNT's currency instead, when the account is kept in one
    # other than the book's and this payment is not in it — the rate at
    # which a dollar payment to a lira supplier came off what we owe them.
    # At most one of the two is typed: see set_stated_rate.
    account_exchange_rate = models.DecimalField(
        max_digits=16, decimal_places=8, null=True, blank=True,
        help_text="Rate to the account's own currency, when that is not the "
                  "base. Blank → the published rate for the date.")
    # The published rate for `date`, toward the book's base, photographed
    # whenever a rate is typed toward it. The typed rate says what the
    # money SETTLED on the account; the published one says what the money
    # was WORTH. They differ exactly when somebody gave or got a rate, and
    # that gap is a realised exchange gain or loss the ledger records on
    # its own — see services_fx.realised_fx and the 5900 line in
    # services_posting.lines_for_movement. Stored rather than re-asked so
    # the line it produced can still be explained after the rate table has
    # been corrected. Null when nothing was typed toward base, or the
    # payment is in base already: nothing was overridden, so there is
    # nothing to compare.
    published_rate = models.DecimalField(
        max_digits=16, decimal_places=8, null=True, blank=True,
        help_text="The published rate for the date, kept beside a typed one.")

    # Cash side — money lands here (or leaves here)
    cash_account = models.ForeignKey(
        "accounting.CashAccount", on_delete=models.PROTECT,
        null=True, blank=True, related_name="current_account_payments",
    )

    # Posted CurrentAccountMovement (set on confirm)
    posted_movement = models.OneToOneField(
        CurrentAccountMovement, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="payment",
    )

    # On an inter-company account the money moved in the OTHER book too:
    # Ergene handing Laleli 1,000 puts it in Laleli's drawer. Paying
    # something of Laleli's is not this — Laleli records that itself, as an
    # expense paid by Ergene or a transfer from its supplier's account, and
    # an Ergene payment beside it would count the debt twice. So a payment
    # on the paired account is always a handover, and names the other
    # book's cash account it went through. Left empty (an older payment, a
    # hand-typed movement, a cheque) the mirror waits in Inter-company
    # Clearing, as every mirror did before. See
    # services_mirror.sync_partner_payment.
    mirror_cash_account = models.ForeignKey(
        "accounting.CashAccount", on_delete=models.PROTECT,
        null=True, blank=True, related_name="mirrored_payments",
        help_text="Inter-company only: the other book's cash account the money went through.",
    )
    # The other book's half: the payment written into it for a payment
    # whose money went through one of its cash accounts. Kept by the
    # original and changed only through it. An expense or a dividend the
    # other book paid has a half too, with no payment to point at: see
    # is_mirror.
    mirror_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="mirrors",
    )
    # Where the other book's half was entered, kept on it for good. The
    # links above go when what they point at goes — a cancelled payment's
    # movement is deleted, a deleted expense takes its mirror row along —
    # and a half kept as cancelled must still say where it came from and
    # stay locked. Set by services_mirror.sync_partner_payment.
    entered_in_book = models.ForeignKey(
        "accounting.Book", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    entered_as = models.CharField(max_length=300, blank=True, default="")

    description = models.CharField(max_length=300, blank=True)
    notes       = models.TextField(blank=True)
    created_at  = models.DateTimeField(auto_now_add=True)
    updated_at  = models.DateTimeField(auto_now=True)
    created_by  = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="created_payments")

    # -- helpers -----------------------------------------------------------
    # Methods that move real money through a kasa or a bank. For these the
    # books need to know which one, or the cash account ends up holding
    # money no cash box shows — 51 of the first 80 confirmed payments did.
    #
    # Enforced by the payment screens, not by confirm(): the order form's
    # "deposit received" box confirms a cash payment and has no picker for
    # a cash box, and refusing there would lose the deposit altogether.
    CASH_METHODS = frozenset({"cash", "bank_transfer", "credit_card"})

    NEEDS_CASH_ACCOUNT = _("Choose the cash box or bank account the money went through.")

    @property
    def needs_cash_account(self):
        """Whether this payment is missing the kasa or bank it moved through."""
        return self.method in self.CASH_METHODS and not self.cash_account_id

    NEEDS_MIRROR_CHOICE = _("Choose the other book's cash account the money "
                            "went into or came out of.")
    MIRROR_IS_LOCKED = _("This payment was entered in %(book)s: %(what)s. "
                         "Change or cancel it there.")

    @property
    def partner_account(self):
        """The paired account in the other book, or None."""
        account = self.current_account
        if account.mirror_account_id and account.mirror_since:
            return account.mirror_account
        return None

    @property
    def needs_mirror_choice(self):
        """Whether this inter-company payment has not said which of the
        other book's cash accounts its money went through. Only money that
        moves through a cash box or a bank can land in one; a cheque or an
        offset cannot."""
        return (not self.is_mirror
                and self.method in self.CASH_METHODS
                and self.partner_account is not None
                and not self.mirror_cash_account_id)

    @property
    def original_movement(self):
        """For the other book's half: the row in the book it was entered in."""
        movement = self.posted_movement
        return movement.mirror_of if movement is not None and movement.mirror_of_id else None

    @property
    def is_mirror(self):
        """Whether this is the other book's half of a payment, expense or
        dividend entered in its paired book — changed only through that,
        and, once cancelled there, never again."""
        return (bool(self.entered_in_book_id) or bool(self.mirror_of_id)
                or self.original_movement is not None)

    @property
    def entered_in(self):
        """(book, what) for the other book's half, or None."""
        if self.entered_in_book_id:
            return self.entered_in_book, self.entered_as
        if self.mirror_of_id:
            return self.mirror_of.book, self.mirror_of.number
        original = self.original_movement
        if original is None:
            return None
        return original.book, (original.reference or original.description
                               or original.get_movement_type_display())

    def mirror_lock_message(self):
        book, what = self.entered_in
        return self.MIRROR_IS_LOCKED % {"book": book.name, "what": what}

    @property
    def partner_payment(self):
        """The other book's half of this payment — cancelled with it, if
        this one was cancelled."""
        return self.mirrors.order_by("-pk").first()

    @property
    def ledger_sign(self):
        """Sign applied to CurrentAccountMovement.amount."""
        return -1 if self.type in ("collection", "refund_out") else +1

    @property
    def cash_sign(self):
        """Sign applied to CashAccount.balance delta."""
        return +1 if self.type in ("collection", "refund_out") else -1

    @property
    def movement_type(self):
        return {
            "collection": "collection",
            "payment":    "payment",
            "refund_in":  "payment",
            "refund_out": "collection",
        }[self.type]

    @property
    def allocated_amount(self):
        return self.allocations.aggregate(s=Sum("amount"))["s"] or Decimal("0.00")

    @property
    def unallocated_amount(self):
        return (self.amount or Decimal("0.00")) - self.allocated_amount

    def __str__(self):
        return f"{self.number} | {self.current_account.name} | {self.amount} {self.currency.code}"

    def ledger_exchange_rate(self):
        """The rate this payment's ledger row converts at.

        None means nobody typed one and the published rate for the date
        applies — see CurrentAccountMovement.entered_rate, which is what asks.
        """
        return self.exchange_rate

    def cash_ledger_rate(self):
        """The rate this payment's CASH row converts at.

        Not the typed rate: that is what the money settled on the account,
        and the kasa holds the money itself, worth what it was worth that
        day. Asked by CashTransactionEntry.resolve_exchange_rate. The two
        rates agree whenever nothing was typed, so only a payment taken at
        a rate of its own has a cash side that differs from its account
        side — and the difference reaches 5900 (services_fx.realised_fx).
        """
        return self.published_rate or self.exchange_rate

    def realised_fx(self):
        """What the typed rate did, against the published one, or None.

        See services_fx.realised_fx for the dict.
        """
        from accounting.services_fx import realised_fx
        return realised_fx(self)

    # The fields a change to which can alter which published rate applies.
    _RATE_FIELDS = frozenset({"date", "currency", "amount", "exchange_rate",
                              "account_exchange_rate"})

    def save(self, *args, **kwargs):
        # Re-photographed on every save of a CONFIRMED payment that could
        # change which published rate applies: the edit screen saves the
        # payment and then resyncs its rows, which read the snapshot back.
        # A draft has posted nothing and is compared with nothing, so it
        # carries none — confirm() takes the photograph on the way in.
        update_fields = kwargs.get("update_fields")
        if self.status == "confirmed" and (
                update_fields is None or self._RATE_FIELDS & set(update_fields)):
            self.published_rate = self._published_rate_for_date()
            if update_fields is not None:
                kwargs["update_fields"] = list(set(update_fields) | {"published_rate"})
        super().save(*args, **kwargs)

    def _published_rate_for_date(self):
        """The published rate this payment would have converted at had
        nobody typed one — None when nobody did, or when the payment is in
        base already, since then there is nothing to hold the typed rate
        against."""
        if self.exchange_rate is None or not self.currency_id or not self.date:
            return None
        base_code = getattr(settings, "BASE_CURRENCY_CODE", "USD")
        if self.currency.code.upper() == base_code.upper():
            return None
        from accounting.services import get_exchange_rate
        rate = get_exchange_rate(self.currency.code, base_code, on_date=self.date)
        return Decimal(str(rate)) if rate else None

    def ledger_account_rate(self):
        """The rate this payment's ledger row converts at toward the account's
        own currency — asked by CurrentAccountMovement.entered_account_rate."""
        return self.account_exchange_rate

    @property
    def rate_is_toward_account(self):
        """Whether this payment's rate converts into the ACCOUNT's currency.

        True for an account kept in a currency other than the book's, when
        the payment is not in that currency. A lira account tracks lira, so
        a dollar payment to it converts into lira — the mirror of a lira
        payment on a dollar account converting into dollars. A lira payment
        on that account still states its rate toward the book, which needs
        one to put it in dollars.
        """
        own = self.current_account.own_currency
        return own is not None and self.currency_id != own.pk

    def set_stated_rate(self, rate):
        """File a rate typed in the form's one box under the right field,
        clearing the other so a rate never outlives the currency it was for."""
        if self.rate_is_toward_account:
            self.account_exchange_rate, self.exchange_rate = rate, None
        else:
            self.exchange_rate, self.account_exchange_rate = rate, None

    @property
    def stated_rate(self):
        """What the form's one rate box holds for this payment."""
        return self.account_exchange_rate if self.rate_is_toward_account else self.exchange_rate

    # -- lifecycle ---------------------------------------------------------
    def confirm(self, user=None):
        """Draft → Confirmed. Posts to CurrentAccountMovement and CashAccount."""
        if self.status == "confirmed":
            return
        if self.status == "cancelled":
            raise ValidationError("A cancelled payment cannot be confirmed.")
        if self.amount is None or self.amount <= 0:
            raise ValidationError("Amount must be greater than zero.")

        with transaction.atomic():
            # 0) The published rate for the day, photographed before the
            #    movement exists: posting the movement reads this payment
            #    back from the database and holds the typed rate against
            #    it (services_fx.realised_fx), so it has to be there first.
            self.published_rate = self._published_rate_for_date()
            self.save(update_fields=["published_rate", "updated_at"])

            # 1) Current account ledger entry
            movement = CurrentAccountMovement.objects.create(
                current_account=self.current_account,
                book=self.book,
                date=self.date,
                amount=self.amount * Decimal(self.ledger_sign),
                currency=self.currency,
                movement_type=self.movement_type,
                description=f"{self.get_type_display()} — {self.number}",
                reference=self.number,
                source_type=ContentType.objects.get_for_model(Payment),
                source_id=self.pk,
                created_by=user.member if user and hasattr(user, "member") else None,
            )

            # 2) Cash account balance update (raw UPDATE to bypass CashAccount.clean)
            if self.cash_account_id:
                from accounting.models import CashAccount
                delta = self.amount * Decimal(self.cash_sign)
                CashAccount.objects.filter(pk=self.cash_account_id).update(
                    balance=models.F("balance") + delta
                )

            # 3) Mark confirmed
            self.posted_movement = movement
            self.status = "confirmed"
            self.save(update_fields=["status", "posted_movement", "updated_at"])

            # 4) Record the cash movement in the cash ledger. After the
            #    balance shift above and the status flip, so the row stamps
            #    the position the payment leaves behind.
            self.sync_cash_entry()

            # 4) Re-derive paid_amount/status on every allocated invoice
            for alloc in self.allocations.select_related("invoice").all():
                if alloc.invoice_id:
                    alloc.invoice.recompute_payment(save=True)

        return movement

    def sync_cash_entry(self):
        """Make the cash ledger row match this payment's cash effect.

        A payment moves cash by writing straight to CashAccount.balance —
        confirm() does it, the edit view does it, cancel() reverses it. None
        of them used to record anything in CashTransactionEntry, so money
        moved that the transactions page never showed and its running total
        never counted. That is how book 2 came to read $59.60 against a real
        $1,804.98.

        Call this AFTER the balance has been shifted: the entry stamps the
        account balance and the book total as it finds them.

        Idempotent, and covers every direction — a payment that gains a cash
        account gets a row, one that loses it (or is cancelled, or reverts to
        draft) has its row removed, and an edited amount updates in place
        rather than leaving a second row behind.
        """
        from accounting.models import CashTransactionEntry

        content_type = ContentType.objects.get_for_model(Payment)
        existing = CashTransactionEntry.objects.filter(
            content_type=content_type, content_pk=self.pk
        ).first()

        # Only a confirmed payment against a cash account moves cash.
        if self.status != "confirmed" or not self.cash_account_id:
            if existing:
                existing.delete()
            return None

        entry = existing or CashTransactionEntry(
            content_type=content_type, content_pk=self.pk
        )
        entry.book = self.book
        entry.amount = self.amount
        entry.is_amount_positive = self.cash_sign > 0
        entry.currency = self.currency
        entry.cash_account_id = self.cash_account_id
        entry.date = self.date
        # Reconverted on purpose: the amount, the currency or the rate may
        # have just changed, so what the row is worth in base currency has
        # to be worked out again rather than carried over. Blanking the rate
        # too lets a newly entered one take effect — resolve_exchange_rate
        # would otherwise keep the rate already on the row, which is the
        # right answer everywhere except here.
        entry.amount_in_base_currency = None
        entry.exchange_rate = None
        entry.save()
        return entry

    def resync_posted_movement(self, user=None):
        """Refresh the ledger row after an edit to an already-confirmed payment.

        The SAME CurrentAccountMovement is updated in place — never delete+recreate,
        because `posted_movement` and the statement both reference it by
        id. Draft payments have posted nothing yet and cancelled ones are
        terminal, so both are no-ops.

        If `posted_movement` is somehow missing on a confirmed payment
        (confirm() always sets it in the same transaction, so this should
        not happen), post a fresh one rather than silently leaving the
        current account balance stale.
        """
        if self.status != "confirmed":
            return None

        amount = self.amount * Decimal(self.ledger_sign)
        description = f"{self.get_type_display()} — {self.number}"

        mv = self.posted_movement
        if mv is None:
            mv = CurrentAccountMovement.objects.create(
                current_account=self.current_account,
                book=self.book,
                date=self.date,
                amount=amount,
                currency=self.currency,
                movement_type=self.movement_type,
                description=description,
                reference=self.number,
                source_type=ContentType.objects.get_for_model(Payment),
                source_id=self.pk,
                created_by=user.member if user and hasattr(user, "member") else None,
            )
            self.posted_movement = mv
            self.save(update_fields=["posted_movement", "updated_at"])
            return mv

        mv.amount = amount
        mv.amount_base = Decimal("0")   # force recompute on save
        mv.date = self.date
        mv.currency = self.currency
        mv.movement_type = self.movement_type
        mv.description = description
        mv.reference = self.number
        mv.save()   # CurrentAccountMovement.save() already calls recompute_balance
        return mv

    def cancel(self, user=None, reason=""):
        """Cancel a confirmed payment. Removes the CurrentAccountMovement, reverses
        cash, and re-derives the invoice allocations.

        The posted movement is DELETED rather than reversed with a
        counter-row, matching Invoice.cancel(): cancellation is terminal
        (no restore path exists for either), so the pair would never be
        needed again and only made every cancelled payment read as two
        lines on the statement. The audit trail lives on the Payment,
        which keeps its number, dates and status=cancelled.
        """
        if self.status == "cancelled":
            return
        if self.is_mirror:
            raise ValidationError(self.mirror_lock_message())
        if self.status == "draft":
            self.status = "cancelled"
            self.save(update_fields=["status", "updated_at"])
            return

        with transaction.atomic():
            # 1) Drop the current account ledger row. A mirrored one takes
            #    the other book's half with it (services_mirror).
            if self.posted_movement_id:
                mv = self.posted_movement
                current_account = mv.current_account
                mv.delete()   # OneToOne is SET_NULL → posted_movement clears
                self.posted_movement = None
                if current_account:
                    current_account.recompute_balance(save=True)

            # 2) Reverse cash
            if self.cash_account_id:
                from accounting.models import CashAccount
                delta = self.amount * Decimal(self.cash_sign)
                CashAccount.objects.filter(pk=self.cash_account_id).update(
                    balance=models.F("balance") - delta
                )

            # 3) Flip status (allocations now no longer count, because Invoice.recompute_payment
            #    filters by payment.status == 'confirmed')
            self.status = "cancelled"
            self.save(update_fields=["status", "posted_movement", "updated_at"])

            # The cash went back, so the cash ledger row goes with it —
            # sync_cash_entry drops it now that the status is cancelled.
            self.sync_cash_entry()

            # 4) Re-derive invoices
            for alloc in self.allocations.select_related("invoice").all():
                if alloc.invoice_id:
                    alloc.invoice.recompute_payment(save=True)


# ---------------------------------------------------------------------------
# 7. PaymentAllocation — matching a payment to an invoice
# ---------------------------------------------------------------------------
class PaymentAllocation(models.Model):
    class Meta:
        verbose_name = _("Payment Allocation")
        verbose_name_plural = _("Payment Allocations")
        indexes = [models.Index(fields=["invoice"]), models.Index(fields=["payment"])]
        ordering = ["payment", "id"]

    payment = models.ForeignKey(Payment, on_delete=models.CASCADE, related_name="allocations")
    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, null=True, blank=True,
        related_name="allocations",
        help_text="Leave empty to keep as account advance.",
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2,
                                 help_text="Always positive — the portion of the payment applied here.")

    def __str__(self):
        target = self.invoice.number if self.invoice_id else "ADVANCE"
        return f"{self.payment.number} → {target} : {self.amount}"

    def clean(self):
        super().clean()
        if self.amount is None or self.amount <= 0:
            raise ValidationError({"amount": "Amount must be greater than zero."})
        if self.invoice_id and self.invoice.current_account_id != self.payment.current_account_id:
            raise ValidationError({"invoice": "Invoice's account must be the same as the payment's account."})

    def save(self, *args, **kwargs):
        with transaction.atomic():
            super().save(*args, **kwargs)
            if self.invoice_id and self.payment.status == "confirmed":
                self.invoice.recompute_payment(save=True)


@_receiver(post_delete, sender=PaymentAllocation)
def _alloc_deleted(sender, instance, **kwargs):
    if instance.invoice_id:
        try:
            instance.invoice.recompute_payment(save=True)
        except Invoice.DoesNotExist:
            pass


# ---------------------------------------------------------------------------
# 8. CheckOrPromissoryNote — Çek / Senet
# ---------------------------------------------------------------------------
class CheckOrPromissoryNote(models.Model):
    class Meta:
        verbose_name = _("Check / Promissory Note")
        verbose_name_plural = _("Checks / Promissory Notes")
        indexes = [
            models.Index(fields=["book", "status"]),
            models.Index(fields=["current_account", "-due_date"]),
            models.Index(fields=["due_date"]),
        ]
        ordering = ["-due_date", "-id"]

    INSTRUMENT_TYPES = [
        ("check",            _("Check")),
        ("promissory_note",  _("Promissory Note")),
    ]
    DIRECTION_CHOICES = [
        ("received", _("Received from Customer")),
        ("given",    _("Given to Supplier")),
    ]
    STATUS_CHOICES = [
        ("portfolio", _("In Portfolio")),
        ("endorsed",  _("Endorsed")),
        ("deposited", _("Deposited to Bank")),
        ("cleared",   _("Cleared")),
        ("bounced",   _("Bounced")),
        ("returned",  _("Returned")),
        ("cancelled", _("Cancelled")),
    ]

    book = models.ForeignKey("accounting.Book", on_delete=models.PROTECT, related_name="checks")
    current_account = models.ForeignKey(CurrentAccount, on_delete=models.PROTECT, related_name="checks",
                             help_text="Account that gave or received the instrument")

    instrument = models.CharField(max_length=20, choices=INSTRUMENT_TYPES, default="check")
    direction  = models.CharField(max_length=10, choices=DIRECTION_CHOICES, default="received")
    status     = models.CharField(max_length=20, choices=STATUS_CHOICES, default="portfolio")

    serial_no = models.CharField(max_length=50)
    bank      = models.CharField(max_length=100, blank=True, help_text="Bank name (for check)")
    branch    = models.CharField(max_length=100, blank=True, help_text="Branch (for check)")
    account_no= models.CharField(max_length=50,  blank=True)
    drawer    = models.CharField(max_length=200, blank=True, help_text="Drawer name")

    amount   = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.ForeignKey("accounting.CurrencyCategory", on_delete=models.PROTECT)

    issue_date = models.DateField()
    due_date   = models.DateField()

    # When endorsed to another current account
    endorsed_to = models.ForeignKey(
        CurrentAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="endorsed_checks",
    )

    # Current account ledger row that recorded the original transfer (receive/give)
    posted_movement = models.OneToOneField(
        CurrentAccountMovement, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="check_initial",
    )
    # Current account ledger row that recorded the endorsement (received → endorsed)
    endorse_movement = models.OneToOneField(
        CurrentAccountMovement, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="check_endorsement",
    )
    # CashAccount that received/lost money on clear
    cleared_cash_account = models.ForeignKey(
        "accounting.CashAccount", on_delete=models.PROTECT, null=True, blank=True,
        related_name="cleared_checks",
    )

    notes      = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="created_checks")

    def __str__(self):
        return f"{self.get_instrument_display()} #{self.serial_no} | {self.amount} {self.currency.code} | {self.current_account.name}"

    # ---- lifecycle: initial post --------------------------------------
    def _post_initial_movement(self, user=None):
        """
        Post the first CurrentAccountMovement when the instrument enters the portfolio.
        - received: amount = -X on current account (their balance shrinks, like a collection)
        - given   : amount = +X on current account (their balance moves toward zero, like a payment)
        """
        sign = -1 if self.direction == "received" else +1
        mv = CurrentAccountMovement.objects.create(
            current_account=self.current_account,
            book=self.book,
            date=self.issue_date,
            due_date=self.due_date,
            amount=self.amount * Decimal(sign),
            currency=self.currency,
            movement_type="check_in" if self.direction == "received" else "check_out",
            description=f"{self.get_instrument_display()} — {self.get_direction_display()} #{self.serial_no}",
            reference=self.serial_no,
            source_type=ContentType.objects.get_for_model(CheckOrPromissoryNote),
            source_id=self.pk,
            created_by=user.member if user and hasattr(user, "member") else None,
        )
        self.posted_movement = mv
        self.save(update_fields=["posted_movement", "updated_at"])
        return mv

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        super().save(*args, **kwargs)
        if is_new and self.posted_movement_id is None:
            self._post_initial_movement()

    # ---- state transitions --------------------------------------------
    def endorse(self, to_current_account, user=None):
        """Hand a received check over to another account (typically a supplier)."""
        if self.direction != "received":
            raise ValidationError("Only received checks/notes can be endorsed.")
        if self.status != "portfolio":
            raise ValidationError(f"Cannot endorse from status: {self.status}")
        if to_current_account.book_id != self.book_id:
            raise ValidationError("Endorsed account must be in the same book.")

        with transaction.atomic():
            # New CurrentAccountMovement: +X on the endorsed-to current account (we 'paid' them with the check)
            mv = CurrentAccountMovement.objects.create(
                current_account=to_current_account,
                book=self.book,
                date=timezone.now().date(),
                due_date=self.due_date,
                amount=self.amount,
                currency=self.currency,
                movement_type="check_out",
                description=f"Endorsement — {self.get_instrument_display()} #{self.serial_no} (source: {self.current_account.code})",
                reference=f"ENDORSE {self.serial_no}",
                source_type=ContentType.objects.get_for_model(CheckOrPromissoryNote),
                source_id=self.pk,
                created_by=user.member if user and hasattr(user, "member") else None,
            )
            self.endorsed_to = to_current_account
            self.endorse_movement = mv
            self.status = "endorsed"
            self.save(update_fields=["endorsed_to", "endorse_movement", "status", "updated_at"])
        return mv

    def deposit(self, user=None):
        """Mark a received check as deposited to bank (awaiting clearance)."""
        if self.direction != "received":
            raise ValidationError("Only received checks can be deposited.")
        if self.status != "portfolio":
            raise ValidationError(f"Cannot deposit from status: {self.status}")
        self.status = "deposited"
        self.save(update_fields=["status", "updated_at"])

    def clear(self, cash_account=None, user=None):
        """
        Mark the instrument as cleared.
        - received: money lands in cash_account (cash += amount).
        - given   : money leaves cash_account (cash -= amount).
        """
        if self.status not in ("portfolio", "deposited"):
            raise ValidationError(f"Cannot clear (current status: {self.status})")
        if not cash_account:
            raise ValidationError("Cash account is required.")
        if cash_account.book_id != self.book_id:
            raise ValidationError("Cash account must be in the same book.")

        from accounting.models import CashAccount
        with transaction.atomic():
            delta = self.amount if self.direction == "received" else -self.amount
            CashAccount.objects.filter(pk=cash_account.pk).update(
                balance=models.F("balance") + delta
            )
            self.cleared_cash_account = cash_account
            self.status = "cleared"
            self.save(update_fields=["cleared_cash_account", "status", "updated_at"])

    def bounce(self, user=None, reason=""):
        """
        Received check came back unpaid.
        Reverse the original current account posting (+X back to drawer).
        If it was already deposited or endorsed, we still reverse the drawer
        side — operator decides downstream how to chase the funds.
        """
        if self.direction != "received":
            raise ValidationError("Only received checks can bounce.")
        if self.status in ("bounced", "cancelled"):
            return
        with transaction.atomic():
            CurrentAccountMovement.objects.create(
                current_account=self.current_account,
                book=self.book,
                date=timezone.now().date(),
                amount=self.amount,  # +X — drawer owes us again
                currency=self.currency,
                movement_type="adjustment",
                description=f"BOUNCED — {self.get_instrument_display()} #{self.serial_no}"
                            + (f" ({reason})" if reason else ""),
                reference=f"BOUNCE {self.serial_no}",
                source_type=ContentType.objects.get_for_model(CheckOrPromissoryNote),
                source_id=self.pk,
                created_by=user.member if user and hasattr(user, "member") else None,
            )
            self.status = "bounced"
            self.save(update_fields=["status", "updated_at"])

    def cancel(self, user=None, reason=""):
        """Cancel the instrument and remove every ledger row it posted.

        The rows are DELETED rather than reversed with counter-movements,
        matching Payment.cancel() and Invoice.cancel(): cancellation is
        terminal for all three (none has a restore path), so a
        counter-pair would never be needed again and only made a
        cancelled instrument read as two lines on the statement.

        Three rows can be involved — the initial receipt/hand-over, an
        endorsement onto another account, and a bounce. The bounce goes
        too: cancelling the instrument undoes both the receipt and the
        come-back, which leaves each account exactly where it stood
        before the check was entered. `reason` is no longer recorded on
        the ledger (there is no row to carry it) — the instrument's own
        status and notes are where that belongs.
        """
        if self.status == "cancelled":
            return
        with transaction.atomic():
            touched = []

            # Initial movement (this current account) and the endorsement (the current account
            # it was handed to). Both are OneToOne SET_NULL, so deleting
            # the row clears the FK — assign None as well so the instance
            # in hand matches what was just saved.
            for field in ("posted_movement", "endorse_movement"):
                mv = getattr(self, field)
                if mv is None:
                    continue
                touched.append(mv.current_account)
                mv.delete()
                setattr(self, field, None)

            # The BOUNCED counter-row, if this one came back unpaid.
            bounced = CurrentAccountMovement.objects.filter(
                source_type=ContentType.objects.get_for_model(CheckOrPromissoryNote),
                source_id=self.pk,
                reference__startswith="BOUNCE",
            )
            touched.extend(mv.current_account for mv in bounced)
            bounced.delete()

            # De-duplicate by pk: the same account can own more than one
            # of the rows above, and recomputing it twice is wasted work.
            for current_account in {c.pk: c for c in touched if c}.values():
                current_account.recompute_balance(save=True)

            self.status = "cancelled"
            self.save(update_fields=["status", "posted_movement",
                                     "endorse_movement", "updated_at"])



# ---------------------------------------------------------------------------
# CurrentAccountTransfer — move a balance from one current account to another
# ---------------------------------------------------------------------------
class CurrentAccountTransfer(models.Model):
    """A virman: the debt moves, the money does not.

    Transferring X from A to B posts -X on A and +X on B, so whatever A
    owed us is now owed by B and the book's total receivable is
    unchanged. Nothing touches a CashAccount — no cash has moved, only
    the question of who owes it.

    Both legs are posted in ONE currency on ONE date, which is what makes
    them cancel: CurrentAccountMovement derives its base-currency amount from the
    rate of its own date, so a pair sharing both fields converts at the
    same rate and nets to zero in USD as well as in the currency typed.
    Posting each leg in its own account's default currency would leave a
    silent FX residue on the book.

    The two movements are kept on the transfer so `unpost()` can take
    back exactly the rows it wrote rather than guessing from a
    description.
    """

    class Meta:
        verbose_name = _("Account Transfer")
        verbose_name_plural = _("Account Transfers")
        ordering = ["-date", "-id"]
        indexes = [
            models.Index(fields=["book", "-date"]),
        ]

    book = models.ForeignKey("accounting.Book", on_delete=models.CASCADE,
                             related_name="current_account_transfers")
    date = models.DateField()

    from_current_account = models.ForeignKey(CurrentAccount, on_delete=models.PROTECT,
                                  related_name="transfers_out")
    to_current_account   = models.ForeignKey(CurrentAccount, on_delete=models.PROTECT,
                                  related_name="transfers_in")

    amount   = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.ForeignKey("accounting.CurrencyCategory",
                                 on_delete=models.PROTECT,
                                 related_name="current_account_transfers")

    # The rate the person recording this transfer says applies, to the
    # book's base currency. Null means they did not say, and the published
    # rate for `date` is used instead.
    #
    # Nullable rather than defaulting to 1.000000, for the same reason
    # Payment.exchange_rate is: a default cannot be told apart from a
    # deliberate entry, so a transfer in lira carrying "1.000000" would
    # read as an instruction to treat one lira as one dollar. Null says
    # nothing, which is what an untouched field means.
    # 8 decimals for the reason CurrentAccountMovement.exchange_rate gives — and it
    # has to match that column, since post() stamps this straight onto both
    # legs. Widening one without the other would round the rate right back
    # on the way into the ledger.
    exchange_rate = models.DecimalField(max_digits=16, decimal_places=8,
                                        null=True, blank=True,
                                        help_text="Rate to the book's base "
                                                  "currency. Blank → the "
                                                  "published rate for the date.")

    description = models.CharField(max_length=300, blank=True)

    # When one side is an inter-company account, where the money went in
    # the other book — exactly one of these. Into one of its cash
    # accounts: Nadya paid Laleli, and the money is in Laleli's drawer.
    # Onto one of its own accounts: Laleli took Nadya's debt over, and
    # Nadya now owes Laleli. Either way the other book's half of the
    # transfer has its other side, and nothing waits in Inter-company
    # Clearing. See services_mirror.sync_partner_payment / sync_counterpart.
    mirror_cash_account = models.ForeignKey(
        "accounting.CashAccount", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+",
        help_text="Inter-company only: the other book's cash account the money went through.",
    )
    mirror_current_account = models.ForeignKey(
        CurrentAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+",
        help_text="Inter-company only: the other book's account the debt moved onto.",
    )

    # The rows this transfer wrote — set by post(), cleared by unpost().
    from_movement = models.OneToOneField(CurrentAccountMovement, on_delete=models.SET_NULL,
                                         null=True, blank=True,
                                         related_name="transfer_from")
    to_movement   = models.OneToOneField(CurrentAccountMovement, on_delete=models.SET_NULL,
                                         null=True, blank=True,
                                         related_name="transfer_to")

    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL,
                                   null=True, blank=True,
                                   related_name="created_current_account_transfers")

    def __str__(self):
        return (f"{self.from_current_account.code} → {self.to_current_account.code} | "
                f"{self.amount} {self.currency.code}")

    @property
    def reference(self):
        """How this transfer is cited on the two rows it writes.

        The same shape as every other document on the ledger —
        COL-2026-000052, PUR-2026-000093 — because the Reference column is
        read down a statement, and "TRANSFER 4" beside those was the one
        entry that said neither what it was nor when.

        Numbered from the pk rather than a counter of its own. Undo DELETES
        a transfer (see unpost), so a strict sequence would carry gaps
        regardless, and the pk is already the identity both legs point at
        through source_id — a counter would be a second name for the same
        thing, free to disagree with it. The year is the transfer's own, so
        a backdated one reads with the year it belongs to.
        """
        return f"TRA-{self.date.year}-{str(self.pk).zfill(6)}"

    def clean(self):
        super().clean()
        if self.from_current_account_id and self.from_current_account_id == self.to_current_account_id:
            raise ValidationError(
                _("Pick two different accounts — a transfer to itself moves nothing.")
            )
        if self.amount is not None and self.amount <= 0:
            raise ValidationError({"amount": _("Amount must be greater than zero.")})
        # Zero would convert the whole transfer to nothing; negative would
        # flip which side of the book each leg lands on.
        if self.exchange_rate is not None and self.exchange_rate <= 0:
            raise ValidationError({
                "exchange_rate": _("Exchange rate must be greater than zero.")
            })
        # The page is per-book and the balances are per-book, so a transfer
        # spanning two books would silently move a balance out of one set of
        # books and into another.
        if self.book_id:
            for field in ("from_current_account", "to_current_account"):
                current_account = getattr(self, field, None)
                if current_account and current_account.book_id != self.book_id:
                    raise ValidationError({
                        field: _("This account belongs to another book.")
                    })

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @transaction.atomic
    def post(self, user=None):
        """Write the two ledger rows. Idempotent — a second call is a no-op."""
        if self.from_movement_id and self.to_movement_id:
            return

        member = getattr(user, "member", None) if user else self.created_by
        source_type = ContentType.objects.get_for_model(CurrentAccountTransfer)
        label = self.description or _("Account transfer")
        rate = self.resolved_rate()

        def leg(current_account, signed, other):
            mv = CurrentAccountMovement(
                current_account=current_account,
                book=self.book,
                date=self.date,
                amount=signed,
                currency=self.currency,
                movement_type="adjustment",
                description=f"{label} — {other.code} {other.name}",
                reference=self.reference,
                source_type=source_type,
                source_id=self.pk,
                created_by=member,
            )
            # Both legs are stamped from ONE rate, resolved once above,
            # rather than each fetching its own. Same currency and same
            # date would normally get the same answer, but "normally" is
            # not good enough here: if the two lookups ever disagreed —
            # a cache expiring between them, a rate source flapping — the
            # pair would stop cancelling and leave a residue on the book
            # that nobody entered.
            mv.exchange_rate = rate
            mv.amount_base = (signed * rate).quantize(Decimal("0.01"))
            mv.save()
            return mv

        # The debt moves: the source owes us less, the destination more.
        self.from_movement = leg(self.from_current_account, -self.amount, self.to_current_account)
        self.to_movement   = leg(self.to_current_account,    self.amount, self.from_current_account)
        # update_fields, so full_clean() in save() is not re-run on rows the
        # form has already validated.
        super().save(update_fields=["from_movement", "to_movement"])

    def ledger_exchange_rate(self):
        """The rate this transfer's legs convert at, for any path that
        recomputes one. post() stamps both legs directly, so this is a
        floor rather than the normal route — but a leg recomputed without
        it would fall back to the published rate and stop cancelling
        against its pair.
        """
        return self.exchange_rate

    def resolved_rate(self):
        """The rate these legs convert at: the one typed, or the published
        rate for the date when nobody typed one.

        Falls back to 1.0 only when the lookup itself comes back empty,
        which is what CurrentAccountMovement.save() does on its own — a transfer
        should not be blocked because a rate source is unreachable.
        """
        base_code = getattr(settings, "BASE_CURRENCY_CODE", "USD")
        if self.currency.code == base_code:
            return Decimal("1.000000")
        if self.exchange_rate:
            return Decimal(str(self.exchange_rate))
        from accounting.services import get_exchange_rate
        rate = get_exchange_rate(
            self.currency.code, base_code, on_date=self.date
        ) or Decimal("1.000000")
        return Decimal(str(rate))

    @transaction.atomic
    @transaction.atomic
    def repost(self, user=None):
        """Rewrite the two ledger rows this transfer already has, in place.

        Correcting a transfer used to be unpost() then post() — delete both
        rows, write two new ones. Arithmetically identical, and it renumbered
        the ledger every time: a leg linked to as movement #1158 came back as
        #1169, so every link into it died on a save that changed nothing but
        the amount. Ledger rows are cited, from an invoice, a note, a
        colleague's message; an id that moves under them is an id nobody can
        use.

        So the rows keep their identity and their fields are rewritten. The
        invariant post() exists to protect is unchanged and for the same
        reason: ONE rate resolved once here, stamped on both legs together
        with one date, so the pair still converts at the same rate and nets
        to zero in base currency as well as in the currency typed.

        Rewriting rather than deleting is also why the accounts a leg moved
        AWAY from have to be recomputed by name. CurrentAccountMovement.save() refreshes
        the account the row belongs to NOW; the one it just left keeps a
        cached balance still counting a row that is no longer there.

        An unposted transfer has nothing to rewrite, so it is simply posted.
        """
        if not (self.from_movement_id and self.to_movement_id):
            self.post(user=user)
            return

        label = self.description or _("Account transfer")
        rate = self.resolved_rate()
        touched = []

        def leg(mv, current_account, signed, other):
            # Where the row was, before it is pointed anywhere else.
            touched.append(mv.current_account)
            mv.current_account = current_account
            mv.book = self.book
            mv.date = self.date
            mv.amount = signed
            mv.currency = self.currency
            mv.description = f"{label} — {other.code} {other.name}"
            mv.reference = self.reference
            # Stamped, not left to CurrentAccountMovement.save() to derive: it only
            # fills amount_base when falsy and would otherwise re-look-up a
            # rate per leg, which is the pair drifting apart — see post().
            mv.exchange_rate = rate
            mv.amount_base = (signed * rate).quantize(Decimal("0.01"))
            mv.save()
            touched.append(current_account)

        # created_by is left alone on purpose: whoever entered the row still
        # entered it. A correction is not a re-entry.
        leg(self.from_movement, self.from_current_account, -self.amount, self.to_current_account)
        leg(self.to_movement, self.to_current_account, self.amount, self.from_current_account)

        for current_account in {c.pk: c for c in touched if c}.values():
            current_account.recompute_balance(save=True)

    def unpost(self):
        """Delete both legs and re-derive the two balances.

        Deleted rather than reversed with counter-movements, matching
        Payment.cancel() and CheckOrPromissoryNote.cancel(): an undone
        transfer should leave both statements as if it never happened,
        not as two lines that cancel.
        """
        touched = [self.from_current_account, self.to_current_account]
        for field in ("from_movement", "to_movement"):
            mv = getattr(self, field)
            if mv:
                mv.delete()
                setattr(self, field, None)
        super().save(update_fields=["from_movement", "to_movement"])
        for current_account in {c.pk: c for c in touched if c}.values():
            current_account.recompute_balance(save=True)


class PurchaseChange(models.Model):
    """Audit row for a purchase — one entry per meaningful change, the
    purchase-side twin of operating.OrderChange, so a purchase's page
    shows how it came to say what it says.

    A purchase is edited as one JSON plan rewritten whole on every save,
    so its changes can't be picked up by model signals the way an
    order's are: the save view, the receipt, the cancel and the
    order↔purchase mirror log through accounting.purchase_audit by hand.
    `origin` says which page the change was made on — a quantity changed
    on the customer's order lands here as "from the order"."""

    ACTION_CHOICES = [
        ("created", _("Purchase created")),
        ("status", _("Status changed")),
        ("item_added", _("Item added")),
        ("item_removed", _("Item removed")),
        ("item_updated", _("Item updated")),
        ("field", _("Field updated")),
    ]
    ORIGIN_CHOICES = [
        ("purchase", _("on the purchase")),
        ("order", _("from the customer order")),
    ]

    invoice = models.ForeignKey(
        Invoice, related_name="change_logs", on_delete=models.CASCADE,
    )
    action = models.CharField(max_length=16, choices=ACTION_CHOICES, db_index=True)
    field = models.CharField(max_length=64, blank=True, null=True)
    item_label = models.CharField(max_length=255, blank=True, null=True)
    old_value = models.TextField(blank=True, null=True)
    new_value = models.TextField(blank=True, null=True)
    origin = models.CharField(max_length=16, choices=ORIGIN_CHOICES, default="purchase")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    created_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="purchase_changes",
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["invoice", "-created_at"])]

    def __str__(self):
        return f"{self.action} · purchase #{self.invoice_id} · {self.created_at:%Y-%m-%d %H:%M}"
