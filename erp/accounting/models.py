from django.db import models, transaction
from crm.models import Company, Contact
from erp.models import attachments_relation
from authentication.models import Member

# from operating.models import Product
from django.utils import timezone
from decimal import Decimal
from datetime import date, timedelta

from django.conf import settings

# from marketing.models import Product
from django.core.exceptions import ValidationError

# below two are for to make one model to point to different types of models.
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType


# Create your functions here.


def get_base_currency():
    BASE_CURRENCY_CODE = getattr(
        settings, "BASE_CURRENCY_CODE", "USD"
    )  # if default currency is not defined in settings.py then set it to USD
    currency_category, created = CurrencyCategory.objects.get_or_create(
        code=BASE_CURRENCY_CODE
    )
    return currency_category


# Define a function to calculate the default due date for the invoices


from django.db.models import Sum
from decimal import Decimal


# def get_total_base_currency_balance():
#     base_currency = get_base_currency()
#     total_in_base = Decimal("0.00")

#     # Sum all cash accounts already in the base currency
#     base_currency_accounts = CashAccount.objects.filter(currency=base_currency)
#     base_currency_total = base_currency_accounts.aggregate(Sum("balance"))[
#         "balance__sum"
#     ] or Decimal("0.00")
#     total_in_base += base_currency_total

#     # Get a list of all non-base currency accounts
#     other_currency_accounts = CashAccount.objects.exclude(currency=base_currency)
#     for account in other_currency_accounts:
#         rate = get_exchange_rate(account.currency.code, base_currency.code)
#         if rate:
#             converted_balance = (account.balance * rate).quantize(Decimal("0.01"))
#             total_in_base += converted_balance

#     return total_in_base


# not in use at the moment
def allowed_equity_models():
    # When filtering ContentType, use the lowercase model_name
    allowed_models = [
        "equitycapital",
        "equityrevenue",
        "equityexpense",
        "equitydivident",
        "intransfer",
        "currencyexchange",
        "assetaccountsreceivable",
        "liabilityaccountspayable",
        # A confirmed Payment moves cash too (models_accounts.Payment.post
        # updates CashAccount.balance directly), so it belongs in the cash
        # ledger alongside the equity movements.
        "payment",
    ]
    # allowed_cts = ContentType.objects.filter(model__in=allowed_models)
    return {
        "pk__in": ContentType.objects.filter(model__in=allowed_models).values_list(
            "pk", flat=True
        )
    }


def default_due_date():
    return timezone.now() + timedelta(days=15)


def invoice_items_default():
    return {
        "products": [
            {
                "id": 123,
                "price": 2,
                "quantity": 20,
            },
            {
                "id": 456,
                "price": 5,
                "quantity": 10,
            },
        ]
    }


# Create your models here.


# Fetched on demand by services.get_exchange_rate, one row per pair per day.
class CurrencyExchangeRate(models.Model):
    from_currency = models.CharField(max_length=3)  # e.g. 'USD'
    to_currency = models.CharField(max_length=3)  # e.g. 'EUR'
    # Eight places, like the payment rates read against it: six left a
    # tenge→dollar rate four significant digits, a cent off on 184,000 ₸.
    rate = models.DecimalField(max_digits=20, decimal_places=8)
    # The day this rate APPLIES to, which is not always the day it was
    # fetched. auto_now_add made those the same thing and so made history
    # unstorable: a rate looked up for the 17th was filed under today, and
    # the next backdated lookup found nothing and fetched again.
    date = models.DateField(default=date.today)

    class Meta:
        unique_together = ("from_currency", "to_currency", "date")

    def __str__(self):
        return f"1 {self.from_currency} = {self.rate} {self.to_currency} on {self.date}"


# The books is to keep the separate entities apart for accounting, and operating purposes. Each business division can have its own book, and the accounting is done separately for each book.
class Book(models.Model):
    # Saving when the book was created
    created_at = models.DateTimeField(auto_now=True)
    # The name of the book, this is the name of the business division, or the project, or the company that the book is created for.
    name = models.CharField(max_length=50, unique=True)
    # How this book signs the documents it produces — invoices, order
    # confirmations and packing lists all print this, not `name`.
    #
    # They are different things. `name` is the internal handle for the
    # ledger ("DEMFIRAT"), short and unique because people pick a book
    # by it in dropdowns; this is the customer-facing lockup
    # ("DEMFIRAT® | Karven Home Collection"), which is longer, carries
    # its own casing and need not be unique — two books of one company
    # can well trade under the same name.
    #
    # Blank → falls back to the brand profile's display name, so a fresh
    # book still prints something sensible before anyone fills this in.
    brand_name = models.CharField(
        max_length=200, blank=True,
        help_text="Name printed on invoices, packing lists and order "
                  "emails. Blank → the brand default.",
    )
    # Where this business is, as an ISO 3166-1 alpha-2 code ("TR"). A
    # phone number typed in this book with no country of its own starts
    # on this one's calling code. Blank: none.
    country = models.CharField(
        max_length=2, blank=True, default="",
        help_text="Where this business is. A new phone number starts on "
                  "its calling code.",
    )
    # The business's postal address, as a CRM record's (with `country`
    # above): what the book's documents print under its name. A book with
    # none prints the brand profile's (house_address_lines).
    address = models.CharField(max_length=255, blank=True, default="")
    address_line2 = models.CharField(max_length=255, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    state = models.CharField(max_length=10, blank=True, default="")
    postal_code = models.CharField(max_length=20, blank=True, default="")
    # Number of shares available. Will be used to calculate stake of each owner based on their shares
    total_shares = models.PositiveIntegerField(default=10000000)

    # The currency this book reports in — what its totals are expressed in
    # and what every other currency is converted to.
    #
    # It belongs to the book, not to the deployment. It used to come from
    # settings.BASE_CURRENCY_CODE, one value for every book at once, which
    # is only tenable while every book happens to report in the same
    # currency. A book trading in lira should be able to keep its accounts
    # in lira without the deployment changing under the others.
    #
    # Blank falls back to settings.BASE_CURRENCY_CODE, so a book created
    # before this existed (or by code that does not set it) still reports
    # in something sensible. Read it through effective_base_currency
    # rather than directly.
    base_currency = models.ForeignKey(
        "CurrencyCategory",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="books_based_here",
        help_text="Currency this book's totals are reported in. "
                  "Blank → the deployment default.",
    )

    # Whose customers and suppliers this book's people work with — see
    # crm.Directory. Two books of one business point at the same one and
    # share a customer list; a book with its own directory sees only its
    # own, and is seen by nobody else.
    #
    # Left blank on a new book, it gets a directory of its own (save()
    # below). Walled off is the safe way to start: sharing a list later
    # is one change here, while un-sharing one means deciding record by
    # record whose each customer was.
    directory = models.ForeignKey(
        "crm.Directory",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="books",
        verbose_name="Customer and supplier list",
        help_text="Customer and supplier list this book works with. "
                  "Blank → a new one of its own.",
    )

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if self.directory_id is None and (
                update_fields is None or "directory" in update_fields):
            from crm.models import Directory
            # The very first book takes over the list that was kept
            # before there was any book to keep it for; after that a
            # book only ever gets a fresh one.
            unclaimed = None
            if not Book.objects.exists():
                unclaimed = Directory.objects.filter(books__isnull=True).order_by("id").first()
            self.directory = unclaimed or Directory.named_after(self.name)
        super().save(*args, **kwargs)

    @property
    def effective_base_currency(self):
        """The currency this book reports in, falling back to the default."""
        return self.base_currency or get_base_currency()

    @property
    def effective_trading_currency(self):
        """The currency this business sells in and is paid in.

        One of a book's two currencies, and separate from the one above on
        purpose: a branch can keep its books in dollars and charge its
        customers in tenge. A new customer account opens in this one (so
        every order raised for that customer is priced in it), the order
        form converts catalogue prices into it, and a new cash account
        starts in it. Kept in the book's current-account settings
        (CurrentAccountSettings.default_currency); where none is chosen it
        is the reporting currency, so a book that never thought about it
        charges in what it reports in.
        """
        if self.pk:
            from .models_accounts import CurrentAccountSettings
            row = (CurrentAccountSettings.objects.filter(book_id=self.pk)
                   .select_related("default_currency").first())
            if row is not None and row.default_currency_id:
                return row.default_currency
        return self.effective_base_currency

    @property
    def has_entries(self):
        """Whether anything has been recorded in this book's currency yet —
        once it has, the reporting currency is fixed: changing it would
        restate every figure without touching a single entry."""
        if not self.pk:
            return False
        from .models_accounts import CurrentAccountMovement
        from .models_ledger import JournalEntry
        return (JournalEntry.objects.filter(book_id=self.pk).exists()
                or CurrentAccountMovement.objects.filter(book_id=self.pk).exists()
                or CashTransactionEntry.objects.filter(book_id=self.pk).exists())

    # This is how a data entry gets displayed in the admin panel and forms
    def __str__(self):
        return self.name

    @property
    def effective_brand_name(self) -> str:
        """What to print. Same override-then-default shape as
        Product.effective_*: the book's own value wins, else the brand
        profile's name on documents (Settings page), else the book's
        internal name."""
        from erp.branding import brand
        return ((self.brand_name or "").strip()
                or brand("BRAND_DISPLAY_NAME")
                or self.name)


# We need the below model to link stakeholders to books. (A stakeholder is someone who has some ownership in one or more books)
class StakeholderBook(models.Model):
    # A stakeholder has to be a member (An employee or a partner that is registered in the system, and has a user account)
    member = models.ForeignKey(Member, on_delete=models.CASCADE, blank=True, null=True)
    # This is how you link the book to the stakeholder.
    book = models.ForeignKey(
        "Book", on_delete=models.CASCADE, related_name="stakeholders"
    )
    # This is the percentage of equity the stakeholder has in the book. (This is used to calculate the equity capital)
    shares = models.PositiveIntegerField(default=0)

    # This is to make sure that for each book, there is only one stakeholder with the same member (preventing redundancies and errors)
    class Meta:
        unique_together = ("member", "book")
        verbose_name_plural = "Stakeholder Books"

    def __str__(self):
        return f"{self.member.user.first_name + self.member.user.last_name} - {self.book.name} {self.shares}%"

    def recompute_shares(self, save=True):
        """Re-derive the holding from its issuance records.

        `shares` is a cache, the way CurrentAccount.cached_balance caches its
        movements. The issuances are the truth — every existing read of
        `.shares` keeps working, and nothing can change a holding without
        leaving a record of why.
        """
        total = self.issuances.aggregate(n=models.Sum("shares"))["n"] or 0
        self.shares = max(total, 0)
        if save:
            super().save(update_fields=["shares"])
        return self.shares

    @property
    def issued_total(self):
        """The raw sum, unclamped — a negative means the records are
        inconsistent and should be visible rather than silently floored."""
        return self.issuances.aggregate(n=models.Sum("shares"))["n"] or 0


class ShareIssuance(models.Model):
    """One movement of shares into or out of a holding.

    Ownership is legally significant, so it is not a number somebody
    overwrites: every change is a dated, attributed row, and the holding
    is the sum of them. Shares are signed — a buyback or a correction is
    a negative row, never a deletion, so the history stays readable.
    """

    class Meta:
        verbose_name_plural = "Share Issuances"
        ordering = ["-date", "-id"]
        indexes = [models.Index(fields=["stakeholder", "-date"])]

    REASONS = [
        ("opening", "Opening holding"),
        ("capital", "Capital contribution"),
        ("transfer", "Transfer between holders"),
        ("buyback", "Buyback / cancellation"),
        ("correction", "Correction"),
    ]

    stakeholder = models.ForeignKey(
        StakeholderBook, on_delete=models.PROTECT, related_name="issuances"
    )
    # Signed: positive issues shares, negative takes them back.
    shares = models.IntegerField()
    date = models.DateField()
    reason = models.CharField(max_length=20, choices=REASONS, default="capital")
    note = models.CharField(max_length=300, blank=True)

    # Set when the issuance was made against a capital contribution, so
    # the money and the equity it bought stay tied together.
    capital = models.ForeignKey(
        "EquityCapital", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="issuances",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        Member, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="recorded_share_issuances",
    )

    def __str__(self):
        sign = "+" if self.shares >= 0 else ""
        return f"{sign}{self.shares} to {self.stakeholder.member} on {self.date}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.stakeholder.recompute_shares(save=True)

    def delete(self, *args, **kwargs):
        stakeholder = self.stakeholder
        super().delete(*args, **kwargs)
        stakeholder.recompute_shares(save=True)


# We will use this to keep track of the currency of the cash accounts, and the transactions
class CurrencyCategory(models.Model):
    code = models.CharField(max_length=3, unique=True)  # e.g., USD, EUR, TRY
    name = models.CharField(
        max_length=50, unique=True
    )  # e.g., US Dollar, Euro, Turkish Lira
    symbol = models.CharField(max_length=5, blank=True, null=True)  # e.g., $, €, ₺

    def __str__(self):
        return f"{self.code} - {self.name}"

    class Meta:
        verbose_name_plural = "Currency Categories"


# Create cash model here, all cash transactions will be listed here.
# I do not think I need this model anymore
class AssetCash(models.Model):
    class Meta:
        verbose_name_plural = "Asset Cash"
        # ensuring there are no duplicate book and currency entries
        unique_together = ("book", "currency")

    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
    currency = models.ForeignKey(
        CurrencyCategory, on_delete=models.CASCADE, blank=False, null=False
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)

    # Each currency will dictate it's own balance
    balance = models.DecimalField(
        max_digits=10, decimal_places=2, blank=True, null=True
    )
    # balance in base currency from settings.py (in our case USD)
    balance_base = models.DecimalField(
        max_digits=10, decimal_places=2, blank=True, null=True
    )

    def __str__(self):
        return f"Balance: {self.currency.symbol}{self.balance} | ({self.book})"

    # def save(self, *args, **kwargs):
    #     self.balance += self.amount
    #     base_currency = get_base_currency()
    #     if self.currency == base_currency:
    #         balance_base = self.balance
    #     else:
    #         from .services import get_exchange_rate
    #         rate = get_exchange_rate(self.currency.code, base_currency.code)


# ------- Raw Material -------

from operating.models import RawMaterialGood


class AssetInventoryRawMaterial(models.Model):
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=True, null=True)
    # from operating module
    raw_material_good = models.ForeignKey(RawMaterialGood, on_delete=models.CASCADE)

    @property
    def total_value(self):
        # e.g. FIFO/average calculation using related items
        return sum(
            [
                item.unit_cost * item.quantity
                for item in self.raw_material_good.items.all()
            ]
        )

    # def __str__(self):
    #     return self.raw_material_good_item.raw_material_good.name

    def __str__(self):
        try:
            return self.raw_material_good.name
        except AttributeError:
            return f"Raw Material #{self.pk or 'unsaved'}"


# class RawMaterialGoodsReceipt(models.Model):
#     class Meta:
#         constraints = [
#             models.UniqueConstraint(
#                 fields=["supplier", "receipt_number"],
#                 name="unique_supplier_receipt_number",
#             )
#         ]

#     created_at = models.DateTimeField(auto_now_add=True)
#     book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
#     supplier = models.ForeignKey(
#         Supplier, on_delete=models.RESTRICT, null=False, blank=False
#     )
#     receipt_number = models.CharField(blank=False, null=False, max_length=50)
#     date = models.DateField(blank=True, null=True)
#     # True if paid
#     payment_status = models.BooleanField(default=False)
#     cash_account = models.ForeignKey(
#         "CashAccount", on_delete=models.CASCADE, blank=True, null=True
#     )

#     # make custom validation for payment type
#     def clean(self):
#         # Validation check
#         if self.payment_status and not self.cash_account:
#             raise ValidationError(
#                 {
#                     "cash_account": "You must select a cash account when payment status is marked as paid."
#                 }
#             )

#         # Call the parent's clean() method to run other validations
#         super().clean()

#     def save(self, *args, **kwargs):
#         # Ensure validations run
#         self.full_clean()

#         # Automatically set the date to today if not provided
#         if not self.date:
#             self.date = timezone.now().date()
#         if self.payment_status == False:
#             self.cash_account = None

#         super().save(*args, **kwargs)

#     def total_cost(self):
#         total = 0
#         for item in self.items.all():
#             total += item.cost()
#         return total

#     def __str__(self):
#         return f"{self.book} | {self.supplier} | {self.date.strftime('%d %B, %Y') if self.date else 'No Date'}"


# class RawMaterialGoodsReceiptItem(models.Model):
#     created_at = models.DateTimeField(auto_now_add=True)
#     receipt = models.ForeignKey(RawMaterialGoodsReceipt, on_delete=models.CASCADE, related_name="items")
#     raw_material = models.ForeignKey(AssetInventoryRawMaterial,on_delete=models.CASCADE)
#     quantity = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
#     unit_cost = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)

#     def cost(self):
#         return self.quantity * self.unit_cost

#     def __str__(self):
#         return f"{self.raw_material.book} | {self.raw_material.name} - {self.quantity} units"


# ------- Finished Goods -------


class AssetInventoryFinishedGood(models.Model):
    class Meta:
        verbose_name_plural = "Asset Inventory Goods"

    # product = models.ForeignKey(Product,models.RESTRICT, blank=True, null=True)
    STATUS_CHOICES = [("wip", "Work in Progress"), ("finished", "Finished Good")]

    created_at = models.DateTimeField(auto_now_add=True)
    # Set this to when the inventory moved from work in progress to finished.
    # Later will be used to measure the speed and efficiency.
    modified_at = models.DateField(blank=True, null=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
    name = models.CharField(max_length=300, unique=True)

    # Default is USD, maybe I will delete this later.
    currency = models.ForeignKey(
        CurrencyCategory, on_delete=models.CASCADE, blank=False, null=False, default=1
    )
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    # Maybe you sell by the meter, or in kilograms instead of units, so this will not be an integer field.
    # quantity = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)

    # Unavailable (used for another order), Comitted (on the way coming), Available (ready to ship)
    stock_type = models.CharField(null=True, blank=True)

    # Product status, could be in progress, or finished. I probably will need more status
    status = models.CharField(choices=STATUS_CHOICES)

    # You can have multiple inventory entries with the same product because they might be at different warehouses or locations
    warehouse = models.CharField(null=True, blank=True)
    location = models.CharField(null=True, blank=True)

    @property
    def unit_price(self):
        return self.unit_cost * 2


class FinishedGoodsReceipt(models.Model):
    # class Meta:
    #     constraints = [
    #         models.UniqueConstraint(
    #             fields=["supplier", "receipt_number"],
    #             name="unique_supplier_receipt_number",
    #         )
    #     ]

    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
    receipt_number = models.CharField(blank=False, null=False, max_length=50)
    date = models.DateField(blank=True, null=True)

    payment_status = models.BooleanField(default=False)
    cash_account = models.ForeignKey(
        "CashAccount", on_delete=models.CASCADE, blank=True, null=True
    )

    # make custom validation for payment type
    def clean(self):
        # Validation check
        if self.payment_status and not self.cash_account:
            raise ValidationError(
                {
                    "cash_account": "You must select a cash account when payment status is marked as paid."
                }
            )

    def save(self, *args, **kwargs):
        # Automatically set the date to today if not provided
        if not self.date:
            self.date = timezone.now().date()
        if self.payment_status == False:
            self.cash_account = None
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def total_cost(self):
        total = 0
        for item in self.items.all():
            total += item.unit_cost * item.quantity
        return total

    def __str__(self):
        return f"{self.book} | {self.receipt_number} | {self.date.strftime('%d %B, %Y') if self.date else 'No Date'}"


class FinishedGoodsReceiptItem(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    goods_receipt = models.ForeignKey(
        FinishedGoodsReceipt, on_delete=models.CASCADE, related_name="items"
    )
    finished_good = models.ForeignKey(
        AssetInventoryFinishedGood, on_delete=models.RESTRICT, blank=True, null=True
    )
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    unit_cost = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)

    def __str__(self):
        return f"{self.goods_receipt.book} | {self.finished_good.name} - {self.quantity} units"


# ----------------------------------------------------------------------------------------------------------------


class AssetFixedAsset(models.Model):
    class Meta:
        verbose_name_plural = "Fixed Assets"

    CATEGORY_CHOICES = [
        ("real_estate", "Real Estate"),
        ("vehicle", "Vehicle"),
        ("equipment", "Equipment"),
        ("furniture", "Furniture"),
        ("other", "Other"),
    ]

    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE)
    name = models.CharField(max_length=100)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default="other")
    currency = models.ForeignKey(CurrencyCategory, on_delete=models.CASCADE, default=1)
    value = models.DecimalField(max_digits=12, decimal_places=2)
    description = models.TextField(blank=True, null=True)

    def __str__(self):
        return f"{self.name} - {self.currency.symbol}{self.value} ({self.book})"


# List all your cash accounts: bank, and on hand. Each account has its own currency, and balance.
class CashAccount(models.Model):
    class Meta:
        verbose_name_plural = "Cash Accounts"

        # This makes sure for each book, there are unique named cash accounts, so we won't have reduntant accounts
        constraints = [
            models.UniqueConstraint(
                fields=["book", "name", "currency"],
                name="unique_book_cashaccount_currency",
            )
        ]

    # Each book will have its own set of cash accounts. No default: a
    # cash account belongs to the book it was created from, and a
    # default would let a caller that forgets to say which one attach it
    # to book 1 instead of failing.
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)

    name = models.CharField(max_length=50, blank=False, null=False)  # Chase USD

    # Same reasoning — an unnamed currency is a bug, not "US Dollars".
    currency = models.ForeignKey(
        CurrencyCategory, on_delete=models.CASCADE, blank=False, null=False
    )

    # We will keep updating it so that the most recent entries balance will be our current cash balance of that account.
    balance = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    def __str__(self):
        return f"{self.label} | {self.currency.code} | Balance: {self.currency.symbol}{self.balance} ({self.book})"

    @property
    def label(self):
        """The name as the reader's language has it.

        A cash account is named by whoever opens it, so most names have no
        translation and read as typed. The till is the exception — every
        book has one, called the same thing — and the catalogue carries it
        under this context, apart from the "Drawer" who writes a check.
        Shown, never stored: anything written to the ledger takes .name.
        """
        from django.utils.translation import pgettext
        return pgettext("cash account name", self.name)

    @property
    def is_in_use(self):
        """True when anything at all references this account.

        Walked generically over the reverse relations rather than a hand
        written list: fourteen models point at CashAccount today and the
        list only grows, and one missed here would mean quietly letting a
        live account be re-denominated.
        """
        for rel in self._meta.related_objects:
            accessor = rel.get_accessor_name()
            if rel.one_to_one:
                if hasattr(self, accessor):
                    return True
            elif getattr(self, accessor).exists():
                return True
        return False

    def clean(self):
        if self.balance < 0:
            raise ValidationError({"balance": "balance cannot be less than zero."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


# This is when a stakeholder makes a contribution to the business, and the cash account is credited with the amount.
# test with negative numbers,
class EquityCapital(models.Model):
    class Meta:
        verbose_name_plural = "Equity Capitals"

    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)

    # For each capital received, there is a member (stakeholder) who deposited it.
    member = models.ForeignKey(
        Member, on_delete=models.CASCADE, blank=False, null=False
    )
    date_invested = models.DateField()

    # What the owner handed over. Money is the usual case; goods are the
    # other one — a business can be started with a shipment of stock as
    # easily as with a bank transfer, and that stock is capital exactly
    # as the transfer would have been.
    PAID_IN_CASH, PAID_IN_GOODS = "cash", "goods"
    PAID_IN = [(PAID_IN_CASH, "Cash"), (PAID_IN_GOODS, "Goods")]
    paid_in = models.CharField(max_length=5, choices=PAID_IN, default=PAID_IN_CASH)

    # The cash account the money went into. Empty for capital paid in
    # goods, which touches no cash account at all.
    cash_account = models.ForeignKey(
        CashAccount, on_delete=models.CASCADE, blank=True, null=True
    )
    # For capital paid in goods: the warehouse the goods are standing in.
    # The contribution IS that warehouse's stock that is not in Inventory
    # yet — nobody bought it and no earlier contribution booked it. Its
    # value is read off the shelves, not typed, so the ledger's Inventory
    # and the shelves cannot be made to disagree by a figure entered here
    # (services_posting.post_capital_in_goods).
    warehouse = models.ForeignKey(
        "operating.Warehouse", on_delete=models.PROTECT, blank=True, null=True,
        related_name="capital_contributions",
    )
    currency = models.ForeignKey(
        CurrencyCategory,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
    )
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
    )
    # Defaults to 0: most capital entries are cash going into the book,
    # not an equity round. Holdings can be set directly on the book page,
    # so forcing a share count on every deposit only invites a wrong one.
    new_shares_issued = models.PositiveIntegerField(default=0, blank=True)

    # The rate to the book's base currency that whoever recorded this says
    # applies. Null means they did not say, and the published rate for the
    # date is used instead — see CashTransactionEntry.resolve_exchange_rate.
    exchange_rate = models.DecimalField(
        max_digits=20, decimal_places=6, blank=True, null=True,
        help_text="Rate to the book's base currency. "
                  "Blank → the published rate for the date.",
    )

    note = models.TextField(null=True, blank=True)

    @property
    def in_goods(self):
        return self.paid_in == self.PAID_IN_GOODS

    def clean(self):
        super().clean()
        if self.amount is None or self.amount <= 0:
            raise ValidationError({"amount": "Amount must be greater than 0."})
        if self.in_goods:
            if self.cash_account_id:
                raise ValidationError(
                    {"cash_account": "Capital paid in goods goes into no cash account."})
            if not self.warehouse_id:
                raise ValidationError(
                    {"warehouse": "Say which warehouse the goods are in."})
            if self.warehouse.accounting_book_id != self.book_id:
                raise ValidationError(
                    {"warehouse": "That warehouse belongs to another book."})
        else:
            if not self.cash_account_id:
                raise ValidationError(
                    {"cash_account": "Please select a valid cash account."})
            if self.warehouse_id:
                raise ValidationError(
                    {"warehouse": "A cash deposit names no warehouse."})

    def __str__(self):
        return f"Capital | {self.currency}{self.amount} {self.member}"

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


# There are two types of revenues: Revenue generated from sales, and from others (refunds issued to you, and cash rewards you received etc)
class EquityRevenue(models.Model):
    from operating.models import Order

    REVENUE_TYPES = [("sales", "Sales"), ("other", "Other")]

    class Meta:
        verbose_name_plural = "Equity Revenues"

    def __str__(self):
        return f"{self.currency.symbol}{self.amount} | {self.cash_account.name}"

    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
    cash_account = models.ForeignKey(
        CashAccount, on_delete=models.CASCADE, blank=False, null=False
    )
    currency = models.ForeignKey(
        CurrencyCategory,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    date = models.DateField()
    description = models.CharField(max_length=200, unique=False, blank=True)
    # you link the sales here, if it does not have invoice number, then it is other income, not sales income (could be refunds issued to you, or cash rewards you received from your bank)
    order = models.ForeignKey(Order, on_delete=models.RESTRICT, blank=True, null=True)
    revenue_type = models.CharField(choices=REVENUE_TYPES, default="sales")

    # def delete(*args,**kwargs):


class ExpenseCategory(models.Model):
    name = models.CharField(max_length=100, unique=True)

    def __str__(self):
        # The stored name is English and is the msgid: the categories are a
        # short fixed list, so the catalogue carries them by name. One the
        # catalogue has not met reads as it was typed. Anything written to
        # the ledger takes .name, never this.
        from django.utils.translation import gettext
        return gettext(self.name)

    class Meta:
        verbose_name_plural = "Expense Categories"


class EquityExpense(models.Model):
    """An expense, and the one thing that funded it.

    Every expense has a credit somewhere, and until now that credit could
    only be cash: the row demanded a cash account and
    handle_equity_transaction always took the money out of it. An expense
    somebody else settled on the book's behalf had no way in. Recording it
    against a cash account credited money that never moved, and the
    matching debt to whoever paid — already on their current account —
    left the entry with two credits against a single debit.

    So the funding source is now one of two, and exactly one: a cash
    account, or the current account of whoever paid. The second leaves
    cash alone and posts the credit to that account instead, which is
    where the book already says it owes them. The check constraint is what
    makes "exactly one" a fact about the table rather than a convention
    the views happen to keep.
    """

    # Its receipt (erp.Attachment).
    attachments = attachments_relation()

    class Meta:
        verbose_name_plural = "Equity Expenses"
        constraints = [
            models.CheckConstraint(
                check=(
                    models.Q(cash_account__isnull=False,
                             paid_by_current_account__isnull=True)
                    | models.Q(cash_account__isnull=True,
                               paid_by_current_account__isnull=False)
                ),
                name="equityexpense_one_funding_source",
            )
        ]

    def __str__(self):
        try:
            return f"Book: {self.book} - {self.amount} {self.currency} - {self.date.strftime('%d %B, %Y')} - {self.category.name}"
        except AttributeError:
            return f"Book: {self.book} - {self.amount} {self.currency} - {self.date.strftime('%m/%d/%Y')}"

    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
    category = models.ForeignKey(
        ExpenseCategory, on_delete=models.CASCADE, blank=True, null=True
    )
    # Nullable now, and only because paid_by_current_account can stand in its place —
    # see the constraint above. An expense funded by neither is rejected.
    cash_account = models.ForeignKey(
        CashAccount, on_delete=models.CASCADE, blank=True, null=True
    )
    # The account of whoever settled this out of their own pocket. PROTECT
    # rather than CASCADE: deleting the account they are owed through must
    # not quietly delete the expense that explains the debt.
    paid_by_current_account = models.ForeignKey(
        "accounting.CurrentAccount",
        on_delete=models.PROTECT,
        blank=True, null=True,
        related_name="funded_expenses",
        verbose_name="Paid by (current account)",
        help_text="Somebody settled this for the book. Leave the cash "
                  "account blank; the book ends up owing them instead.",
    )
    # When the account that paid is the other book's inter-company account,
    # the money left that book's cash. Its cash account, so the other book
    # shows the payment it made (services_mirror.sync_partner_payment).
    mirror_cash_account = models.ForeignKey(
        CashAccount, on_delete=models.PROTECT, blank=True, null=True,
        related_name="+",
        verbose_name="Paying book's cash account",
        help_text="Inter-company only: the other book's cash account the money came out of.",
    )
    currency = models.ForeignKey(
        CurrencyCategory,
        on_delete=models.CASCADE,
        blank=False,
        null=False,
        default=1,
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    date = models.DateField()
    # The rate to the book's base currency that whoever recorded this says
    # applies. Null means they did not say, and the published rate for the
    # date is used instead — see CashTransactionEntry.resolve_exchange_rate.
    exchange_rate = models.DecimalField(
        max_digits=20, decimal_places=6, blank=True, null=True,
        help_text="Rate to the book's base currency. "
                  "Blank → the published rate for the date.",
    )
    description = models.CharField(max_length=200, unique=False, blank=True)
    # account_balance = models.DecimalField(
    #     max_digits=10, decimal_places=2, unique=False, blank=True
    # )

    def clean(self):
        """Exactly one funding source, said once.

        The check constraint is the guarantee; this is the sentence a
        person reads. Both errors are keyed to a real field on purpose:
        Model.full_clean skips constraint validation for fields that
        already failed, so keying them here is what stops the same
        problem being reported twice — once in these words and once as
        "constraint equityexpense_one_funding_source is violated".
        """
        super().clean()
        if self.cash_account_id and self.paid_by_current_account_id:
            raise ValidationError(
                {
                    "cash_account": "An expense is funded once. Name the cash "
                                    "account it left, or the current account "
                                    "of whoever paid it — not both."
                }
            )
        if not self.cash_account_id and not self.paid_by_current_account_id:
            raise ValidationError(
                {
                    "cash_account": "Say what funded this expense: a cash "
                                    "account, or the current account of "
                                    "whoever paid it for the book."
                }
            )

    def ledger_exchange_rate(self):
        """The rate the current account movement this expense posts converts at.

        None means nobody typed one and the published rate for the date
        applies — see CurrentAccountMovement.entered_rate, which is what asks. Only
        reached on the paid_by_current_account path; an expense taken out of cash
        posts no movement to convert.
        """
        return self.exchange_rate


class EquityDivident(models.Model):
    """Money an owner takes out of the book, and where it came from.

    Usually a cash account. But an owner can also be paid by somebody who
    owes the book — a marketplace paying the seller's payout straight into
    the owner's own bank, say. No cash account of the book's ever holds
    that money, so the dividend is funded by that party's current account
    instead: what they owe the book goes down by what they paid the owner.
    Exactly one of the two, the same rule EquityExpense keeps.
    """

    class Meta:
        verbose_name_plural = "Equity Dividents"
        constraints = [
            models.CheckConstraint(
                check=(
                    models.Q(cash_account__isnull=False,
                             paid_by_current_account__isnull=True)
                    | models.Q(cash_account__isnull=True,
                               paid_by_current_account__isnull=False)
                ),
                name="equitydivident_one_funding_source",
            )
        ]

    def __str__(self):
        symbol = self.currency.symbol if self.currency_id else ""
        return f"{self.book} | {self.member} is paid {symbol}{self.amount} Divident on {self.date} "

    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
    member = models.ForeignKey(Member, on_delete=models.CASCADE, blank=True, null=True)
    # Nullable only because paid_by_current_account can stand in its
    # place — see the constraint above.
    cash_account = models.ForeignKey(
        CashAccount, on_delete=models.CASCADE, blank=True, null=True
    )
    # Whoever paid the owner on the book's behalf. PROTECT for the reason
    # EquityExpense gives: deleting the account must not quietly delete
    # the dividend that explains its balance.
    paid_by_current_account = models.ForeignKey(
        "accounting.CurrentAccount",
        on_delete=models.PROTECT,
        blank=True, null=True,
        related_name="funded_dividends",
        verbose_name="Paid by (current account)",
        help_text="Somebody who owes the book paid the owner directly. "
                  "Leave the cash account blank; what they owe goes down instead.",
    )
    # See EquityExpense.mirror_cash_account.
    mirror_cash_account = models.ForeignKey(
        CashAccount, on_delete=models.PROTECT, blank=True, null=True,
        related_name="+",
        verbose_name="Paying book's cash account",
        help_text="Inter-company only: the other book's cash account the money came out of.",
    )
    currency = models.ForeignKey(
        CurrencyCategory,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    date = models.DateField()
    # The rate to the book's base currency that whoever recorded this says
    # applies. Null means they did not say, and the published rate for the
    # date is used instead — see CashTransactionEntry.resolve_exchange_rate.
    exchange_rate = models.DecimalField(
        max_digits=20, decimal_places=6, blank=True, null=True,
        help_text="Rate to the book's base currency. "
                  "Blank → the published rate for the date.",
    )
    description = models.CharField(max_length=200, unique=False, blank=True)

    def clean(self):
        """Exactly one funding source — EquityExpense.clean, said for a dividend."""
        super().clean()
        if self.cash_account_id and self.paid_by_current_account_id:
            raise ValidationError(
                {
                    "cash_account": "A dividend is paid once. Name the cash "
                                    "account it left, or the current account "
                                    "of whoever paid it — not both."
                }
            )
        if not self.cash_account_id and not self.paid_by_current_account_id:
            raise ValidationError(
                {
                    "cash_account": "Say what paid this dividend: a cash "
                                    "account, or the current account of "
                                    "whoever paid the owner for the book."
                }
            )

    def ledger_exchange_rate(self):
        """The rate the current account movement this dividend posts converts at.

        See EquityExpense.ledger_exchange_rate; only asked on the
        paid_by_current_account path.
        """
        return self.exchange_rate


# Used in transfers between cash accounts within the same book.
class InTransfer(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
    from_cash_account = models.ForeignKey(
        CashAccount, on_delete=models.CASCADE, related_name="source"
    )
    to_cash_account = models.ForeignKey(
        CashAccount, on_delete=models.CASCADE, related_name="destination"
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.ForeignKey(
        CurrencyCategory, on_delete=models.CASCADE, default=get_base_currency
    )
    date = models.DateField(blank=True, null=True)
    description = models.CharField(max_length=200, blank=True, null=True)

    def __str__(self):
        return f"{self.from_cash_account.name} -> {self.to_cash_account.name} | {self.currency.symbol}{self.amount}"

    def clean(self):
        # Guarded on the *_id, not the relation: reaching through an unset
        # non-nullable FK raises RelatedObjectDoesNotExist, not None, so
        # submitting the form with one account left blank used to 500 here
        # instead of coming back with "this field is required".
        if not self.from_cash_account_id or not self.to_cash_account_id:
            return

        self.currency = self.from_cash_account.currency
        if self.from_cash_account.currency != self.to_cash_account.currency:
            raise ValidationError(
                "The currencies of the source and destination accounts must match."
            )

        # return cleaned_data
        # return super().clean()

        # # if isinstance(self.from_cash_account, int):
        # #     self.from_cash_account = CashAccount.objects.get(pk=self.from_cash_account)
        # if self.from_cash_account and not self.currency_id:
        #     self.currency = self.from_cash_account.currency
        # if self.from_cash_account.currency.code != self.to_cash_account.currency.code:
        #     raise ValidationError(
        #         {
        #             "currency": "The currencies of the accounts must be same to make in transfer"
        #         }
        #     )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class CurrencyExchange(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
    from_cash_account = models.ForeignKey(
        CashAccount, on_delete=models.CASCADE, related_name="currency_exchange_source"
    )
    to_cash_account = models.ForeignKey(
        CashAccount,
        on_delete=models.CASCADE,
        related_name="currency_exchange_destination",
    )
    # currency_rate = amount = models.DecimalField(max_digits=10, decimal_places=5)
    from_amount = models.DecimalField(max_digits=10, decimal_places=2)
    to_amount = models.DecimalField(max_digits=10, decimal_places=2)
    date = models.DateField(blank=True, null=True)

    def __str__(self):
        return f"Exchange {self.from_cash_account.currency.symbol}{self.from_amount} | {self.from_cash_account.name} -> {self.to_cash_account.currency.symbol}{self.to_amount} | {self.to_cash_account.name} "

    def clean(self):
        # Validation check
        if self.from_cash_account == self.to_cash_account:
            # Keyed to a field the form has: an unknown key made Django's
            # ModelForm raise ValueError instead of showing the message.
            raise ValidationError(
                {
                    "to_cash_account": "You cannot pick the same cash account for both accounts"
                }
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


# Keeping logs of all transactions
class CashTransactionEntry(models.Model):

    class Meta:
        verbose_name_plural = "Cash Transaction Entries"

    # content_type stores which model it points to (EquityCapital, EquityRevenue, etc).
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        limit_choices_to=allowed_equity_models,
        null=False,
        blank=False,
    )
    # object_id stores the primary key of that model instance.
    content_pk = models.PositiveIntegerField(null=False, blank=False)
    # related_object lets you access the actual related instance.
    content = GenericForeignKey("content_type", "content_pk")

    # you assign like this:
    # entry.equity = some_equity_capital_instance
    # entry.save()

    # and you filter like this:
    # TransactionEntry.objects.filter(content_type=ContentType.objects.get_for_model(EquityCapital), equity_pk=some_id)

    created_at = models.DateTimeField(auto_now_add=True)

    # When the money actually moved — NOT when the row was typed in.
    #
    # These are different dates and the ledger used to show only the second
    # one, because created_at was all it had. An exchange entered on the 26th
    # for the 21st filed itself under the 26th, and the list said so however
    # carefully the date had been picked on the form.
    #
    # Every source that moves cash carries its own date (CurrencyExchange,
    # InTransfer, Payment and the equity models all do), so this is derived
    # from the content object rather than asked of each caller — one place to
    # be right, and the existing call sites need no change. Nullable only so
    # the column could be added to a live table; save() always fills it.
    date = models.DateField(blank=True, null=True)

    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=False, null=False)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    is_amount_positive = models.BooleanField()
    currency = models.ForeignKey(CurrencyCategory, on_delete=models.CASCADE, default=1)
    cash_account = models.ForeignKey(
        CashAccount, on_delete=models.CASCADE, blank=True, null=True
    )

    # ------------------- below are calculated automatically. -------------------------
    # The running account balance and book total used to be stored here, one
    # snapshot per row. They are gone: a snapshot is only true until
    # something earlier in the sequence changes, and backdating, editing and
    # cancelling all change earlier things. The transactions page derives
    # both from the rows on every render (views.running_cash_balances).

    # What this amount was worth in base currency (e.g. USD) on the day it
    # moved. Converted once and kept — see save().
    amount_in_base_currency = models.DecimalField(
        max_digits=12, decimal_places=2, blank=True, null=True
    )

    # The rate that conversion used, kept so the arithmetic can be checked
    # and so nothing has to guess it again later. Null when the entry is
    # already in the book's base currency — there was no conversion, and a
    # rate of 1 would be a fact about nothing.
    exchange_rate = models.DecimalField(
        max_digits=20, decimal_places=6, blank=True, null=True
    )

    # --------------------------------------------

    def __str__(self):
        return (
            f"Books:{self.book}, {self.content} | {self.currency.symbol}{self.amount}"
        )

    # def get_base_currency_symbol_for_template():
    #     # return str(get_base_currency().symbol)
    #     return "hello"

    # Where each source keeps the date the money moved. Anything not listed
    # (the legacy AR/AP mirrors) has no date of its own and falls back to
    # when the row was recorded.
    SOURCE_DATE_FIELDS = ("date", "date_invested")

    def derive_date(self):
        """The date the money moved, read off the source row."""
        content = self.content
        if content is not None:
            for field in self.SOURCE_DATE_FIELDS:
                value = getattr(content, field, None)
                if value:
                    return value
        # No dated source: the moment it was recorded is the best we have.
        # created_at is unset until the first save, hence the now() fallback.
        return (self.created_at or timezone.now()).date()

    def resolve_exchange_rate(self, base_currency):
        """The rate to use, in order of who has the better claim to know it.

        1. A rate set on this entry — nothing overrides a rate already here.
        2. A rate entered on the source. Whoever recorded the transaction
           was there; a cash exchange at the döviz bürosu is not the
           mid-market rate, and their figure beats any API's. A source
           that keeps a separate rate for its cash side — a Payment, whose
           typed rate says what the money settled rather than what it was
           worth — is asked for that one (`cash_ledger_rate()`).
        3. The published rate for the day the money moved — not today's,
           which is a fact about a different day.
        """
        if self.exchange_rate:
            return self.exchange_rate

        content = self.content
        for_cash = getattr(content, "cash_ledger_rate", None)
        entered = for_cash() if callable(for_cash) else getattr(content, "exchange_rate", None)
        if entered:
            return Decimal(entered)

        from .services import get_exchange_rate

        return get_exchange_rate(
            self.currency.code, base_currency.code, on_date=self.date
        )

    def save(self, *args, **kwargs):
        if self.date is None:
            self.date = self.derive_date()

        # What this amount was worth in base currency.
        #
        # Converted once, when the row is first written, and then left alone.
        # It used to be re-derived on every save at whatever rate the API
        # happened to return that minute, so merely re-saving a row — linking
        # a cash account to an old payment, say — silently restated what a
        # past transaction had been worth. A transaction's value in base
        # currency is a fact about the day it happened, not about today.
        #
        # Set it explicitly to None to have it reconverted on purpose (an
        # edit that changes the amount does exactly that).
        if self.amount_in_base_currency is None:
            base_currency = self.book.effective_base_currency
            if self.currency_id == base_currency.pk:
                # Already the book's own currency: nothing was converted, so
                # there is no rate to record.
                self.amount_in_base_currency = self.amount
                self.exchange_rate = None
            else:
                rate = self.resolve_exchange_rate(base_currency)
                if not rate:
                    raise ValidationError(
                        {"currency_rate": "Currency rate failed to compute."}
                    )
                self.exchange_rate = rate
                self.amount_in_base_currency = (self.amount * rate).quantize(
                    Decimal("0.01")
                )

        super().save(*args, **kwargs)


# This model will be used to track the KPIs daily
# not working yet.
# later
class Metric(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    book = models.ForeignKey(Book, on_delete=models.CASCADE, blank=True, null=True)
    balance = models.DecimalField(max_digits=12, decimal_places=2)
    money_in = models.DecimalField(max_digits=12, decimal_places=2)
    money_out = models.DecimalField(max_digits=12, decimal_places=2)
    burn = models.DecimalField(max_digits=12, decimal_places=2)
    inventory = models.DecimalField(max_digits=12, decimal_places=2)
    accounts_receivable = models.DecimalField(max_digits=12, decimal_places=2)
    accounts_payable = models.DecimalField(max_digits=12, decimal_places=2)
    runway = models.DecimalField(max_digits=12, decimal_places=1)
    growth_rate = models.DecimalField(max_digits=12, decimal_places=1)
    default_alive = models.BooleanField(default=True)


# ---------------------------------------------------------------------------
# Current-account (current account) ledger — CurrentAccount, CurrentAccountMovement, CurrentAccountSettings,
# Invoice, InvoiceItem, Payment, PaymentAllocation, CheckOrPromissoryNote.
#
# Defined in models_accounts.py to keep this file navigable, and imported here
# at the END of the module body so Book/CurrencyCategory above are already
# bound. Django resolves their app_label from the package, so they register as
# accounting.* models exactly as if they were declared inline.
# ---------------------------------------------------------------------------
from .models_accounts import *  # noqa: E402,F401,F403

# The general ledger, same arrangement and for the same reason. It sits
# after models_accounts because a JournalLine points at a CurrentAccount.
from .models_ledger import *  # noqa: E402,F401,F403

# Goods handed between two books. After both: it points at an Invoice and
# is the source of a JournalEntry.
from .models_transfer import *  # noqa: E402,F401,F403

# Our own rolls sent to a supplier to be worked on, as purchase lines.
from .models_processing import *  # noqa: E402,F401,F403
from .models_charges import *  # noqa: E402,F401,F403
