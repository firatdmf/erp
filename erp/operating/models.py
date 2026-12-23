import traceback
from decimal import Decimal
from functools import lru_cache

from django.contrib.postgres.fields import ArrayField
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.shortcuts import get_object_or_404
from crm.models import Contact, Company
from erp.models import attachments_relation

# from accounting.models import (
#     AssetInventoryRawMaterial,
#     # RawMaterialGoodsReceipt,
#     Book,
#     # RawMaterialGoodsReceiptItem,
# )
from marketing import units
from marketing.models import Product, ProductVariant
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext_lazy as _, pgettext_lazy

# from accounting.models import AssetInventoryRawMaterial
# uuid is used to generate unique identifiers for models.
import uuid

# below is to assign api_keys to machines
import secrets


class WorkInProgressGood(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    modified_at = models.DateField(blank=True, null=True)
    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="wip_goods"
    )
    product_variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="wip_goods",
    )
    order = models.ForeignKey(
        "Order", on_delete=models.CASCADE, related_name="wip_goods"
    )


# Raw material
class RawMaterialGood(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    modified_at = models.DateField(auto_now=True)

    raw_type = models.CharField(
        choices=[("direct", "Direct"), ("indirect", "Indirect")],
        default=("direct"),
    )

    name = models.CharField(null=False, blank=False)
    # later add image
    # image = models.ImageField(
    #     upload_to="raw_materials/",  # folder inside MEDIA_ROOT
    #     null=True,
    #     blank=True,
    # )

    supplier_sku = models.CharField(null=True, blank=True)
    sku = models.CharField(null=False, blank=False)
    unit_of_measurement = models.CharField(
        choices=[
            ("units", "Unit"),
            ("m", "Meter"),
            ("kg", "Kilogram"),
            ("l", "Liter"),
            ("bx", "Box"),
        ],
        null=True,
        blank=True,
        default=("units"),
    )

    quantity = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )

    # If the user does not enter a sku, make the sku equal to the id of the object created.
    # preopulate it with the next available sku
    def save(self, *args, **kwargs):
        is_new_instance = self.pk is None
        super().save(*args, **kwargs)  # Save first to get an ID
        if is_new_instance and not self.sku:
            self.sku = str(self.pk)
            super().save(update_fields=["sku"])  # Save again with sku set

    def __str__(self):
        return (
            f"{self.name} | {(self.sku) if self.sku != self.pk else self.supplier_sku}"
        )

    @property
    def unit_cost(self):
        # Fetch the latest cost from receipts
        latest_item = self.items.select_related('receipt').order_by('-receipt__date', '-id').first()
        return latest_item.unit_cost if latest_item else 0


# when we save this model, we create an libability accounts payable
class RawMaterialGoodReceipt(models.Model):
    from accounting.models import Book, CurrencyCategory

    # should be approved by accounting, and operating supervisor for quality.
    book = models.ForeignKey(Book, on_delete=models.CASCADE, null=True, blank=True)
    currency = models.ForeignKey(
        CurrencyCategory, on_delete=models.CASCADE, null=True, blank=True
    )
    date = models.DateField(blank=True, null=True)
    receipt_number = models.CharField(blank=True, null=True, max_length=50)
    invoice_number = models.CharField(blank=True, null=True, max_length=50)
    # approved = models.BooleanField(default=False)

    # commented out because currencies might change
    @property
    def amount(self):
        return sum(item.quantity * item.unit_cost for item in self.items.all())

    def __str__(self):
        return f"{self.book} | on: {self.date} Receipt #: {self.receipt_number}"


class RawMaterialGoodItem(models.Model):

    # asset_inventory_raw_material = models.ForeignKey(AssetInventoryRawMaterial, on_delete=models.CASCADE, related_name="items")

    raw_material_good = models.ForeignKey(
        RawMaterialGood,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="items",
    )
    receipt = models.ForeignKey(
        RawMaterialGoodReceipt,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="items",
    )

    # this should be invisible field to the staff.
    quantity = models.DecimalField(
        max_digits=10, decimal_places=2, null=False, blank=False
    )

    unit_cost = models.DecimalField(
        max_digits=10, decimal_places=2, null=False, blank=False
    )

    def __str__(self):
        currency_symbol = self.receipt.currency.symbol if self.receipt.currency else ""
        return f"{self.raw_material_good.name} from {self.receipt.supplier} | {self.quantity}@{currency_symbol}{self.unit_cost}"

    def save(self, *args, **kwargs):

        self.full_clean()
        # try:
        #     # asset_inventory_raw_material = get_object_or_404(AssetInventoryRawMaterial, sku=self.raw_material_good.sku)
        #     asset_inventory_raw_material = AssetInventoryRawMaterial.objects.get(
        #         sku=self.raw_material_good.sku
        #     )
        # except AssetInventoryRawMaterial.DoesNotExist:
        #     asset_inventory_raw_material = AssetInventoryRawMaterial.objects.create(
        #         sku=self.raw_material_good.sku,
        #         book=self.receipt.book,
        #         unit_cost=self.unit_cost,
        #     )
        # if self.raw_material_good.raw_type == "direct":
        # asset_inventory_raw_material, created = (
        #     AssetInventoryRawMaterial.objects.update_or_create(
        #         sku=self.raw_material_good.sku,
        #         defaults={
        #             "sku": self.raw_material_good.sku,
        #             "book": self.receipt.book,
        #             "unit_cost": self.unit_cost,
        #         },
        #     )
        # )
        # elif self.raw_material_good.raw_type == "indirect":
        #     from accounting.models import EquityExpense, ExpenseCategory

        #     expense_category = ExpenseCategory.objects.get(name="Overhead")
        #     equity_expense, created = EquityExpense.objects.create(
        #         book=self.receipt.book,
        #         category=expense_category,
        #     )

        try:
            if self.raw_material_good.quantity is None:
                self.raw_material_good.quantity = self.quantity
            else:
                self.raw_material_good.quantity += self.quantity
            self.raw_material_good.save(update_fields=["quantity"])
        except Exception as e:
            raise ValueError({"error": "raw_material_good quantity did not update"})

        return super().save(*args, **kwargs)


class BillOfMaterials(models.Model):
    """
    Connects a Product to its Manufacturing Recipe.
    """
    product = models.OneToOneField(
        Product, 
        on_delete=models.CASCADE, 
        related_name="bill_of_materials"
    )
    track_manufacturing = models.BooleanField(
        default=False, 
        help_text="If enabled, this product can be manufactured from raw materials."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"BOM: {self.product.title}"


class BillOfMaterialsItem(models.Model):
    """
    A single raw material item within a BOM.
    """
    bill_of_materials = models.ForeignKey(
        BillOfMaterials, 
        on_delete=models.CASCADE, 
        related_name="items"
    )
    raw_material = models.ForeignKey(
        RawMaterialGood, 
        on_delete=models.CASCADE,
        related_name="bom_usages"
    )
    # Quantity required to produce 1 unit of the Product
    quantity = models.DecimalField(
        max_digits=10, 
        decimal_places=4, 
        help_text="Amount of raw material used to produce 1 unit of the product"
    )
    
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.raw_material.name} ({self.quantity} {self.raw_material.unit_of_measurement}) for {self.bill_of_materials.product.title}"


STATUS_CHOICES = [
    ("pending", "Pending"),
    ("scheduled", "Scheduled"),
    ("in_production", "In Production"),
    ("quality_check", "Quality Check"),
    ("in_repair", "In Repair"),
    ("ready", "Ready for Shipment"),
    ("shipped", "Shipped"),
    ("completed", "Completed"),
    ("cancelled", "Cancelled"),
]

# Order status choices for customer-facing order tracking.
# Labels go through gettext_lazy so the .po file controls the
# displayed text (English source, Turkish translations).
# The primary 4-stage flow the UI surfaces is:
#   pending → preparing → packaging → shipped
# The other statuses (confirmed, in_transit, …) remain for backward
# compatibility with existing orders and the web-checkout API.
ORDER_STATUS_CHOICES = [
    ("pending",          _("Pending")),
    ("confirmed",        _("Confirmed")),
    ("preparing",        _("Preparing")),
    ("packaging",        _("Packaging")),
    ("shipped",          _("Shipped")),
    ("in_transit",       _("In Transit")),
    ("out_for_delivery", _("Out for Delivery")),
    ("delivered",        _("Delivered")),
    ("cancelled",        _("Cancelled")),
    ("returned",         _("Returned")),
]
# The three stages we surface on the order detail page as a progress
# bar. Order matters — left to right is the natural flow:
#   pending  → Open              (order just created, nothing deducted)
#   packaging→ Paketleniyor      (rolls scanned & reserved during packing)
#   shipped  → Shipped           (cargo info entered → stock actually cut)
# The other status keys (confirmed, preparing, in_transit, …) stay in
# ORDER_STATUS_CHOICES for backward-compat / web-checkout but are no
# longer part of the manual 3-step flow.
ORDER_PRIMARY_STAGES = ("pending", "packaging", "shipped")

# Statuses that "consume" catalog stock. While an order sits in these
# states the catalog `quantity` / `variant_quantity` for each item is
# considered allocated. Pre-fulfilment statuses (pending / preparing /
# packaging / confirmed) and terminal-cancel statuses (cancelled /
# returned) DO NOT consume stock — the goods either haven't left or
# have come back. The Order pre_save/post_save signals deduct/restore
# atomically when the status crosses this boundary.
STOCK_DEDUCT_STATUSES = frozenset({
    "shipped", "in_transit", "out_for_delivery", "delivered",
})

# The carriers the list started with — the seed for the Carrier table
# (migration 0099), not the list itself: that lives in the table now, so
# a carrier typed on the order page joins it. "other" stays for the orders
# that were saved under it, but is no longer offered.
CARRIER_CHOICES = [
    ("yurtici", "Yurtiçi Kargo"),
    ("mng", "MNG Kargo"),
    ("aras", "Aras Kargo"),
    ("ptt", "PTT Kargo"),
    ("ups", "UPS"),
    ("other", _("Other")),
]


def _fold_carrier(text):
    """Case- and Turkish-accent-blind form of a carrier name, so "yurtici",
    "YURTİÇİ" and "Yurtiçi Kargo" are one carrier, not three."""
    import unicodedata
    t = (text or "").strip().replace("İ", "i").replace("I", "ı").lower().replace("ı", "i")
    t = unicodedata.normalize("NFD", t)
    return " ".join("".join(ch for ch in t if not unicodedata.combining(ch)).split())


class Carrier(models.Model):
    """A shipping company an order can go out with.

    Orders store the `code`; the page shows the `name`. The list grows
    from the order page: a name typed there that matches no carrier is
    added on save and offered from then on (see `resolve`).
    """

    code = models.SlugField(max_length=50, unique=True)
    name = models.CharField(max_length=100)
    # Off = kept so orders already saved under it still read right, but
    # not offered for new ones.
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="carriers_added",
    )

    class Meta:
        ordering = ["pk"]

    def __str__(self):
        return self.name

    @classmethod
    def choices(cls):
        """(code, name) for the carriers offered on the order pages."""
        return list(cls.objects.filter(is_active=True).values_list("code", "name"))

    @classmethod
    def label_for(cls, code):
        """The name to show for a stored code — the code itself when no
        carrier carries it, so nothing an order says is ever hidden."""
        if not code:
            return ""
        return cls.objects.filter(code=code).values_list("name", flat=True).first() or code

    @classmethod
    def resolve(cls, value, user=None):
        """The code to store for what the order page posted.

        `value` is a known code (picked from the list) or a name the
        operator typed. A name matching a carrier already on the list —
        ignoring case and accents — is that carrier; any other name is
        added as a new one. Blank gives None.
        """
        from django.utils.text import slugify

        value = " ".join((value or "").split())[:100]
        if not value:
            return None
        found = cls.objects.filter(code=value).first()
        if found:
            return found.code
        key = _fold_carrier(value)
        for c in cls.objects.all():
            if _fold_carrier(c.name) == key or _fold_carrier(c.code) == key:
                if not c.is_active:
                    c.is_active = True
                    c.save(update_fields=["is_active"])
                return c.code
        base = slugify(key)[:44] or "carrier"
        code, n = base, 2
        while cls.objects.filter(code=code).exists():
            code, n = f"{base}-{n}", n + 1
        cls.objects.create(
            code=code, name=value,
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )
        return code


# Create your models here.
class OrderNumberSequence(models.Model):
    """The single counter behind ORD-0001.

    Global, unlike the invoice and account counters, which live per book on
    CurrentAccountSettings. Two reasons it cannot follow them: Order.
    order_number is unique across the whole table, so a per-book counter
    would mint ORD-0001 in each book and the second insert would fail; and
    an Order carries no book column of its own — it reaches its book through
    a current account that is attached AFTER the row exists, so at the
    moment a number is needed there is no book to ask.

    One row. take() locks it, so two orders saved at the same instant get
    two numbers rather than one number twice — which is what the previous
    generator did, reading MAX and adding one outside any lock.
    """

    # Which row holds which series. ORD has always been pk=1.
    SERIES_ROW = {"ORD": 1, "QUO": 2}

    prefix  = models.CharField(max_length=10, default="ORD")
    padding = models.PositiveSmallIntegerField(default=6)
    next_seq = models.PositiveIntegerField(default=1)
    # The year this sequence last issued in; see take(). Null on a counter
    # that has issued nothing, which simply starts.
    seq_year = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        verbose_name = "Order number sequence"
        verbose_name_plural = "Order number sequence"

    def __str__(self):
        return f"{self.peek()} next"

    def peek(self):
        from django.utils import timezone
        return (f"{self.prefix}-{timezone.now().year}-"
                f"{str(self.next_seq).zfill(self.padding)}")

    @classmethod
    def take(cls, prefix="ORD"):
        """The next number in `prefix`'s series, consumed. Never returns
        the same twice. One row per series: orders take ORD, quotes QUO.

        Shaped like every other document this business issues —
        COL-2026-000101, INV-2026-000108, PUR-2026-000105 — so an order
        reference is recognisable as one of the same family rather than as
        the one series that reads differently.

        The sequence restarts when the year turns, as the collection and
        invoice counters do, so an order's tail counts that year's orders
        rather than every order ever taken. Numbers already issued keep the
        year they were issued under, so nothing collides: ORD-2027-000001
        is free however far 2026 got.
        """
        from django.db import transaction
        from django.utils import timezone
        with transaction.atomic():
            # One fixed row per series, found by primary key: two callers
            # arriving at an empty table both try to insert pk=1, one wins
            # and get_or_create hands the other that same row. Looking the
            # row up by prefix instead let both insert their own, and the
            # two rows then counted the same number twice.
            row, _ = cls.objects.get_or_create(
                pk=cls.SERIES_ROW[prefix], defaults={"prefix": prefix})
            locked = cls.objects.select_for_update().get(pk=row.pk)
            year = timezone.now().year
            if locked.seq_year != year:
                locked.next_seq = 1
                locked.seq_year = year
            number = (f"{locked.prefix}-{year}-"
                      f"{str(locked.next_seq).zfill(locked.padding)}")
            locked.next_seq += 1
            locked.save(update_fields=["next_seq", "seq_year"])
            return number


@lru_cache(maxsize=1)
def _dollar_labels():
    """How an order that carries no currency of its own is printed.

    Orders raised before the `currency` column existed were all entered
    under the dollar convention, so they read as USD (see the field's
    own comment). Looking that row up per order cost one query per row on
    every list that prints a total — 571 of them on a 44-order page, which
    is what made the list take half a minute against a remote database.
    Cached for the process, like _base_currency_symbol() in
    accounting.models_accounts, which caches the same kind of answer for
    the same reason. Falls back to a bare "$" so a missing
    CurrencyCategory row degrades to a label rather than a 500.
    """
    from django.apps import apps

    cur = (apps.get_model("accounting", "CurrencyCategory").objects
           .filter(code="USD").first())
    return ("USD", (cur.symbol if (cur and cur.symbol) else "$"))


class Order(models.Model):
    # Its files (erp.Attachment): the customer's PO, a proforma,
    # sketches and photos they sent.
    attachments = attachments_relation()

    # Who raised this record. Stamped automatically on first save by
    # erp.ownership.stamp_creator, from the request-scoped user. NULL on
    # rows that predate this column (and on anything created outside a
    # request); erp.ownership.can_edit treats those as admin-only.
    created_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="created_%(class)ss",
        editable=False,
    )


    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # User-facing date shown on invoices, prints, and lists. Defaults to
    # today on create; only admins may change it afterwards (for backdating
    # accounting entries or fixing late data entry). Separate from
    # created_at so the audit trail stays intact.
    order_date = models.DateField(blank=True, null=True, db_index=True)

    # Customer can be: contact (B2B), company (B2B), or web_client (B2C)
    contact = models.ForeignKey(
        Contact, on_delete=models.SET_NULL, blank=True, null=True
    )
    company = models.ForeignKey(
        Company, on_delete=models.SET_NULL, blank=True, null=True
    )
    web_client = models.ForeignKey(
        'authentication.WebClient', 
        on_delete=models.SET_NULL, 
        blank=True, 
        null=True,
        related_name='orders'
    )
    
    # Printed on the customer's copy — the order PDF, the emailed PDF, the
    # Excel and the sales invoice all carry it.
    notes = models.TextField(blank=True, null=True)
    # For the team only: shown on the order page, never printed or sent.
    internal_notes = models.TextField(blank=True, default="")

    qr_code_url = models.URLField(blank=True, null=True)
    
    # Payment Information (for web orders)
    payment_id = models.CharField(max_length=100, blank=True, null=True)
    payment_method = models.CharField(max_length=50, blank=True, null=True)  # 'iyzico_card', 'bank_transfer', etc.
    payment_status = models.CharField(
        max_length=20,
        choices=[
            ('pending', 'Pending'),
            ('success', 'Success'),
            ('failed', 'Failed'),
            ('refunded', 'Refunded'),
        ],
        blank=True,
        null=True
    )
    
    # Pricing Information
    original_currency = models.CharField(max_length=3, blank=True, null=True)  # 'USD', 'EUR', etc.
    original_price = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)
    paid_currency = models.CharField(max_length=3, blank=True, null=True)  # 'TRY'
    paid_amount = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)
    exchange_rate = models.DecimalField(max_digits=10, decimal_places=4, blank=True, null=True)
    
    # Card Information (last 4 digits only)
    card_type = models.CharField(max_length=50, blank=True, null=True)
    card_association = models.CharField(max_length=50, blank=True, null=True)
    card_last_four = models.CharField(max_length=4, blank=True, null=True)
    
    # Delivery Address
    delivery_address_title = models.CharField(max_length=100, blank=True, null=True)
    delivery_address = models.TextField(blank=True, null=True)
    delivery_city = models.CharField(max_length=100, blank=True, null=True)
    delivery_country = models.CharField(max_length=100, blank=True, null=True)
    delivery_phone = models.CharField(max_length=20, blank=True, null=True)
    
    # Billing Address
    billing_address_title = models.CharField(max_length=100, blank=True, null=True)
    billing_address = models.TextField(blank=True, null=True)
    billing_city = models.CharField(max_length=100, blank=True, null=True)
    billing_country = models.CharField(max_length=100, blank=True, null=True)
    billing_phone = models.CharField(max_length=20, blank=True, null=True)
    
    # Guest Order Information
    is_guest_order = models.BooleanField(default=False, help_text="True if order was placed by guest (non-registered user)")
    is_retail_order = models.BooleanField(default=False, help_text="True if order was created via the retail (walk-in) toggle on the create-order form")
    guest_email = models.EmailField(blank=True, null=True, help_text="Email address for guest orders")
    guest_phone = models.CharField(max_length=20, blank=True, null=True, help_text="Phone number for guest orders")
    guest_first_name = models.CharField(max_length=100, blank=True, null=True, help_text="First name for guest orders")
    guest_last_name = models.CharField(max_length=100, blank=True, null=True, help_text="Last name for guest orders")
    
    # Shipping Tracking
    tracking_number = models.CharField(max_length=100, blank=True, null=True)
    shipped_at = models.DateTimeField(blank=True, null=True)
    delivered_at = models.DateTimeField(blank=True, null=True)
    
    # e-Archive invoice tracking
    ettn = models.CharField(
        max_length=36,
        null=True,
        blank=True,
        help_text=_("e-Archive invoice identification number (ETTN)")
    )
    invoice_date = models.DateField(
        null=True,
        blank=True,
        help_text=_("Date the e-Archive invoice was created")
    )
    
    # Order Tracking for Web Orders
    order_number = models.CharField(
        max_length=20,
        unique=True,
        null=True,
        blank=True,
        help_text="Customer-facing order reference, e.g. ORD-2026-000001"
    )
    # The order's one status.
    status = models.CharField(
        max_length=32,
        choices=ORDER_STATUS_CHOICES,
        default="pending",
        help_text=_("The order status shown to the customer")
    )
    # Set the moment the catalog stock is first deducted for this
    # order's items (the post_save signal handles it on status change
    # into STOCK_DEDUCT_STATUSES). NULL means stock not yet consumed.
    stock_consumed_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When catalog stock was deducted for this order's items."
    )
    # When True, the customer (contact / company / web client / guest)
    # is emailed an order confirmation on create and every meaningful
    # status change (preparing, shipped + tracking, delivered, etc.).
    # Off by default — opt-in at create time, toggleable on detail.
    notify_customer = models.BooleanField(
        default=False,
        help_text="Send transactional emails to the customer for this order."
    )
    # A Carrier.code — kept as plain text rather than a foreign key so the
    # orders saved before the table existed keep their value untouched.
    carrier = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        help_text=_("Carrier")
    )

    # The billable quantity of every line, frozen at the moment the order
    # shipped — {order_item_id (as str): quantity (as str)}.
    #
    # Without this, billable_value() re-derives what a line bills from
    # get_billable_line_quantities(), which asks whether the line's SKU
    # has a WarehouseProduct TODAY. A line with no warehouse presence
    # bills its full ordered quantity ("nothing could ever be scanned");
    # the day someone receives stock for that SKU it becomes scannable,
    # and a shipped order — which will never be scanned again — silently
    # drops that line to 0 and the customer's receivable shrinks. Order
    # #240 lost 245.00 across three lines that way, weeks after shipping,
    # purely because unrelated stock arrived.
    #
    # So: the ship is the moment of truth. Freeze what each line billed
    # then, and never let later warehouse activity rewrite history.
    # Cleared on un-ship, since the order goes back to the packing floor
    # and its lines are genuinely open to change again.
    billed_line_quantities = models.JSONField(null=True, blank=True)
    billed_quantities_frozen_at = models.DateTimeField(null=True, blank=True)

    # One customer request, split across books. Stock belongs to the book
    # that owns its warehouse, so a client who wants goods off two books'
    # shelves cannot be served by one order: that would promise a second
    # business's asset and bill it to the first book's current account.
    # They get one order per book instead — each billing its own current
    # account, each reserving only its own stock — and this id is what
    # says the two are the same request rather than a coincidence.
    # NULL on the ordinary single-book order, which is nearly all of them.
    split_group = models.UUIDField(null=True, blank=True, db_index=True)

    # Part of the order shipped and the rest stayed behind: the rest is
    # this order, a follow-up with its own number, and this points at the
    # order that shipped (operating.partial_shipment). Each order still
    # ships once, so the sale, the stock cut and the customer's notice
    # work as they do for any order. NULL on an order that is no one's rest.
    continued_from = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="continuations",
        help_text="The order that shipped part of this request; this one holds the rest.",
    )

    # Current-account link — auto-populated on save() for manual orders
    # so current account pages can list this order's movements and so we don't
    # double-create a current account for the same customer. Web orders skip this.
    current_account = models.ForeignKey(
        "accounting.CurrentAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders",
        help_text="Linked current account (auto-resolved from contact/company)"
    )
    # A contact filed under a company is charged to the COMPANY's account
    # unless whoever took the order picked "personally" — a choice shown on
    # the order, never made silently. Every re-resolve of the account
    # (edit, customer card, split halves) reads it, so none reverts it.
    charge_contact_personally = models.BooleanField(default=False)

    # What this order's prices are IN. Orders used to have no currency at
    # all: every price was taken to be dollars, by a convention written
    # down in services_accounts._resolve_currency and nowhere the operator
    # could see. A customer whose account trades in euros was then quoted
    # in euros, stored as dollars and billed as dollars — the figure on
    # the order, on its print and in the ledger all agreed with each other
    # and with nothing the customer had agreed to.
    #
    # Set from the customer's own account when the order is raised. NULL on
    # the orders that predate this column; every one of them was entered
    # under the dollar convention, so `order_currency` reads NULL as USD
    # rather than pretending the question was answered.
    currency = models.ForeignKey(
        "accounting.CurrencyCategory",
        on_delete=models.PROTECT,
        null=True, blank=True,
        related_name="orders",
        help_text="The currency this order's prices are in (the customer's own).",
    )
    # What one unit of `currency` was worth in base (USD) when the order
    # was raised, so the ledger posts what the sale was worth on the day
    # and a later rate move doesn't rewrite history. NULL = nobody stated
    # one; the published rate for the order's date applies.
    #
    # NOT the `exchange_rate` field above: that one belongs to the
    # web-checkout block (original_currency → paid_currency), and says what
    # the shopper was charged in at the till. This one is about what the
    # order itself is denominated in.
    currency_rate = models.DecimalField(
        max_digits=16, decimal_places=8, null=True, blank=True,
        help_text="Rate from this order's currency to base, as at the order date.",
    )

    def get_carrier_display(self):
        """The carrier's name. Django wrote this method while the field had
        fixed choices; the list is a table now (Carrier), so it is written
        out here and the pages and emails that call it read the same."""
        return Carrier.label_for(self.carrier)

    @property
    def currency_code(self):
        """The code this order's figures are quoted in, never None."""
        if self.currency_id:
            return self.currency.code
        return _dollar_labels()[0]

    @property
    def currency_symbol(self):
        """What to print in front of this order's figures."""
        if self.currency_id:
            return self.currency.symbol or "$"
        return _dollar_labels()[1]

    def ledger_exchange_rate(self):
        """The rate the ledger converts this order's movement at.

        The opt-in hook CurrentAccountMovement.entered_rate() looks for
        (see its docstring): stating it here is what keeps a euro order's
        balance from being counted as dollars at par.

        The same rate the order states everywhere else — today's while it
        is open, the stamped one once it has completed — so the balance
        and the order page never disagree about what the sale is worth.
        An order in base says nothing and lets the ledger be.
        """
        if not self.currency_id:
            return None
        return self.rate_to_base()

    def rate_to_base(self):
        """What one unit of this order's currency is worth in base.

        The rule the whole app follows: an order is SHOWN in the
        customer's currency and RECORDED to the book in base. This is the
        one number that carries a figure across that line.

        It floats while the order is open and freezes when the order
        completes, because those are two different things:

          * an OPEN order is a commitment — nothing delivered, nothing
            billed. What it is worth to the book is what it would be
            worth today, so it follows the published rate and the
            dashboards move with the market;
          * a COMPLETED order is a receivable the customer holds a
            document for. The rate is stamped at that moment (see
            freeze_billable_quantities, which freezes the quantities in
            the same breath — the ship is the moment of truth), and a
            later rate move must never restate a sale already made.

        A payment is its own event at its own rate; the gap between it and
        the frozen rate is an FX gain or loss on the receivable, not a
        reason to rewrite the sale.
        """
        from decimal import Decimal

        if self.currency_rate:
            return Decimal(str(self.currency_rate))
        # Held on the instance: every line asks for this rate to state its
        # cost in the order's currency, so a list of orders would otherwise
        # look the published rate up once per line rather than once per
        # order.
        cached = getattr(self, "_rate_to_base", None)
        if cached is not None:
            return cached
        from django.conf import settings as _s
        base = getattr(_s, "BASE_CURRENCY_CODE", "USD")
        if self.currency_code.upper() == base.upper():
            rate = Decimal("1")
        else:
            from accounting.services import get_exchange_rate
            # Today's while the order is open; for one already completed
            # that somehow never got a stamp, the closest thing to its day.
            on = self.order_date if self.billed_quantities_frozen_at else None
            published = get_exchange_rate(self.currency_code, base, on_date=on)
            rate = Decimal(str(published)) if published else Decimal("1")
        self._rate_to_base = rate
        return rate

    def to_base(self, amount):
        """`amount`, stated in this order's currency, as the book sees it."""
        from decimal import Decimal, ROUND_HALF_UP

        if amount is None:
            return Decimal("0.00")
        return (Decimal(str(amount)) * self.rate_to_base()).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP)

    def total_value_base(self):
        """What this order adds to the book: its total, in base currency.

        What every roll-up across orders must sum. Adding `total_value()`
        over a mixed-currency set adds euros to dollars and calls the
        result money.
        """
        return self.to_base(self.total_value())

    @property
    def split_siblings(self):
        """The OTHER orders this one was split from, in book order.

        Empty for the ordinary order, so a caller can iterate it
        unconditionally without first asking whether this was a split.
        """
        if not self.split_group:
            return Order.objects.none()
        return (Order.objects
                .filter(split_group=self.split_group)
                .exclude(pk=self.pk)
                .select_related("current_account__book")
                .order_by("current_account__book__name", "pk"))

    def shipment_receipts(self):
        """The carrier's receipts for the shipment this order went out in:
        its own, and for an order split across books every half's — one
        parcel has one receipt, whichever half it was attached on."""
        if not self.split_group:
            return list(self.cargo_receipts.all())
        return list(OrderCargoReceipt.objects
                    .filter(order__split_group=self.split_group)
                    .order_by("created_at", "pk"))

    def lines_total(self):
        """Sum of the line amounts, BEFORE any discount. subtotal() has
        already rounded each line to cents, so this equals what you get
        adding up the amounts printed next to the lines — on the page, in
        the Excel export, and on the invoice."""
        from decimal import Decimal
        return sum((item.subtotal() for item in self.items.all()), Decimal("0.00"))

    def adjustments_total(self):
        """The order's adjustment lines, summed — see OrderAdjustment.
        Positive for what they add (delivery), negative for what they
        take off (a discount), so one sum covers both."""
        from decimal import Decimal
        return sum((a.amount or Decimal("0.00") for a in self.adjustments.all()),
                   Decimal("0.00"))

    @staticmethod
    def _floor_at_zero(total):
        """No order bills a negative amount. A discount bigger than the
        goods would otherwise post a receivable the wrong way round and
        credit the customer for shopping here."""
        from decimal import Decimal
        return total if total > 0 else Decimal("0.00")

    def total_value(self):
        """What the order comes to: its product lines plus its
        adjustments. The one number the order screen, the invoice and the
        customer's account all show — see billable_value()."""
        return self._floor_at_zero(self.lines_total() + self.adjustments_total())

        # Now whenever an OrderItem is added, updated, or deleted, the overall Order.status will update automatically.

    def classify_items_by_tracking(self, items=None, as_of=None):
        """Which order lines have ANY warehouse/roll presence ("tracked" —
        can be barcode-scanned) vs. which are catalog/trade-only
        ("untracked" — physically nothing to scan, e.g. goods bought and
        resold straight from the Products catalog with no warehouse
        entry). Matches at the same level the packing scanner matches
        at: a line naming a specific variant needs THAT variant (or its
        SKU) in a warehouse — a sibling variant of the same parent
        product doesn't count.

        This is the single source of truth for "tracked" — used by
        get_billable_line_quantities() (what bills the current account/invoice) and
        by the packing screen (which lines get a scan/pack UI vs. a
        plain checklist entry).

        as_of pins the answer to a past moment by ignoring warehouse
        entries created after it — used ONLY by the one-off backfill that
        reconstructs what a already-shipped order billed on its ship day.
        Live callers leave it None and get today's picture.

        Returns {order_item_id: bool}.
        """
        from functools import reduce
        import operator as _op
        from django.db.models import Q as _Q

        items = items if items is not None else list(
            self.items.all().select_related("product", "product_variant")
        )
        if not items:
            return {}

        variant_ids = {it.product_variant_id for it in items if it.product_variant_id}
        product_ids = {it.product_id for it in items if it.product_id}
        skus = set()
        for it in items:
            for s in ((getattr(it.product_variant, "variant_sku", None) if it.product_variant_id else None),
                      (getattr(it.product, "sku", None) if it.product_id else None)):
                if s and s.strip():
                    skus.add(s.strip().lower())

        tracked_variants, tracked_products, tracked_skus = set(), set(), set()
        if variant_ids or product_ids or skus:
            wq = _Q(pk__in=[])
            if variant_ids:
                wq |= _Q(catalog_variant_id__in=variant_ids)
            if product_ids:
                wq |= _Q(catalog_variant__product_id__in=product_ids)
            if skus:
                wq |= reduce(_op.or_, (_Q(sku__iexact=s) for s in skus))
            wqs = WarehouseProduct.objects.filter(wq)
            if as_of is not None:
                wqs = wqs.filter(created_at__lte=as_of)
            for cv, cvp, wsku in (wqs.values_list("catalog_variant_id",
                                                  "catalog_variant__product_id", "sku")):
                if cv:
                    tracked_variants.add(cv)
                if cvp:
                    tracked_products.add(cvp)
                if wsku and wsku.strip():
                    tracked_skus.add(wsku.strip().lower())

        result = {}
        for it in items:
            vsku = ((getattr(it.product_variant, "variant_sku", "") or "").strip().lower()
                    if it.product_variant_id else "")
            psku = ((getattr(it.product, "sku", "") or "").strip().lower()
                    if it.product_id else "")
            if it.product_variant_id:
                tracked = (it.product_variant_id in tracked_variants
                           or (vsku and vsku in tracked_skus))
            else:
                tracked = ((it.product_id and it.product_id in tracked_products)
                           or (psku and psku in tracked_skus))
            result[it.pk] = tracked
        return result

    def get_billable_line_quantities(self):
        """What each line bills: its ORDERED quantity, always.

        The customer's account and their invoice must show the order
        total, whether or not the goods were scanned, packed or tracked
        in a warehouse at all. Billing therefore reads the order and
        nothing else — the same number the order screen prints — so the
        three can never disagree.

        This deliberately replaces billing off scanned meters. That rule
        (bill only what was packed) meant an order shipped without
        scanning billed nothing at all: order #145 showed a 116.80 total
        while 75.00 of it would never reach the current account, and the gap was
        invisible on every screen. Under-scanning is a warehouse problem
        to surface — see scan_shortfall() and the warning it drives on
        the order page — not a silent discount.

        compute_billable_line_quantities() still derives the scanned
        picture and freeze_billable_quantities() still records it at
        ship; neither decides money any more.

        Returns {order_item_id: Decimal}.
        """
        from decimal import Decimal
        return {it.pk: (it.quantity or Decimal("0")) for it in self.items.all()}

    def scan_shortfall(self):
        """Ordered minus actually-scanned value, for lines that COULD be
        scanned. Zero when everything is covered (or nothing is
        warehouse-tracked). Drives the order page's warning — billing
        itself ignores it, by design; see
        get_billable_line_quantities().

        Returns (shortfall_amount, [(item, ordered_qty, scanned_qty)]).
        """
        from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

        items = list(self.items.all().select_related("product", "product_variant"))
        if not items:
            return Decimal("0.00"), []
        # A shipped order is judged on what was scanned ON ITS SHIP DAY,
        # not on today's warehouse. Re-deriving live said order #241 was
        # 177.80 short when its real ship-day gap was 2.80 — the rolls it
        # consumed have since moved on.
        scanned_map = None
        if self.billed_line_quantities:
            try:
                scanned_map = {
                    it.pk: Decimal(str(self.billed_line_quantities[str(it.pk)]))
                    for it in items if str(it.pk) in self.billed_line_quantities
                }
            except (InvalidOperation, TypeError, ValueError):
                scanned_map = None
        if scanned_map is None:
            scanned_map = self.compute_billable_line_quantities()
        tracked_map = self.classify_items_by_tracking(items)

        short_total = Decimal("0.00")
        rows = []
        for it in items:
            if not tracked_map.get(it.pk):
                continue
            ordered = it.quantity or Decimal("0")
            got = scanned_map.get(it.pk, Decimal("0"))
            if got >= ordered:
                continue
            gap = (ordered - got) * (it.price or Decimal("0"))
            short_total += gap.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            rows.append((it, ordered, got))
        return short_total, rows

    def freeze_billable_quantities(self, save=True):
        """Capture what every line bills, right now. Called at ship time
        AFTER reservations are consumed, so it records the meters
        physically cut rather than whatever was reserved a moment
        earlier. Idempotent: re-freezing an already-frozen order just
        overwrites with the same figures."""
        from django.utils import timezone
        live = self.compute_billable_line_quantities()
        self.billed_line_quantities = {str(k): str(v) for k, v in live.items()}
        self.billed_quantities_frozen_at = timezone.now()
        # The rate the sale is recorded at, settled in the same breath
        # as the quantities and for the same reason: this is the moment
        # the customer gets a document, and neither what was sold nor
        # what it was worth may drift afterwards. An order already in
        # base needs no rate at all.
        if self.currency_id and not self.currency_rate:
            self.currency_rate = self.rate_to_base()
        if save:
            type(self).objects.filter(pk=self.pk).update(
                billed_line_quantities=self.billed_line_quantities,
                billed_quantities_frozen_at=self.billed_quantities_frozen_at,
                currency_rate=self.currency_rate,
            )
        return self.billed_line_quantities

    def release_billable_freeze(self, save=True):
        """Drop the freeze on un-ship — the order is back on the packing
        floor and its lines are live again."""
        self.billed_line_quantities = None
        self.billed_quantities_frozen_at = None
        # Nothing was delivered after all, so what the order is worth is a
        # live question again — the same reasoning as the quantities.
        self.currency_rate = None
        self._rate_to_base = None
        if save:
            type(self).objects.filter(pk=self.pk).update(
                billed_line_quantities=None,
                billed_quantities_frozen_at=None,
                currency_rate=None,
            )

    def compute_billable_line_quantities(self, as_of=None):
        """Per-order-item quantity that should actually be BILLED (current account +
        invoice) — the meters physically scanned into this order's
        packing (OrderStockReservation, whether still a pending hold or
        already consumed at ship time), NOT the ordered quantity. A line
        with nothing scanned yet contributes 0 here even though it has
        an ordered quantity — the unscanned portion of an order must
        never show up on the customer's account.

        Two things are added on top of the scanned meters:

        * outsourced_quantity — meters deliberately sourced OUTSIDE the
          warehouse. No roll will ever be scanned for them, but they are
          being sold, so they bill. Without this, an outsourced line on a
          product that happens to be stocked was indistinguishable from
          an unpacked one and vanished from the invoice/current account.
        * a product with NO warehouse/roll presence at all (nothing that
          could ever be scanned — e.g. a catalog-only line) falls back to
          its ordered quantity, since no scan data could ever exist for
          it. Its ordered quantity already includes any outsourced part,
          so the two are never summed.

        This reads CURRENT warehouse state, so its answer for a given
        line can change over time. Callers that bill money want
        get_billable_line_quantities() instead, which pins a shipped
        order to what it billed on the day it shipped.

        Returns {order_item_id: Decimal}.
        """
        from decimal import Decimal
        from django.db.models import Sum

        items = list(self.items.all().select_related("product", "product_variant"))
        if not items:
            return {}

        # Every reservation ever made for this line — pending
        # (consumed=False, a soft hold from packing) AND consumed=True
        # (physically cut at ship time) — both represent meters that
        # were actually scanned.
        scanned = {
            r["order_item_id"]: (r["s"] or Decimal("0"))
            for r in (self.stock_reservations
                      .filter(order_item__isnull=False)
                      .values("order_item_id").annotate(s=Sum("quantity")))
        }
        tracked_map = self.classify_items_by_tracking(items, as_of=as_of)

        result = {}
        for it in items:
            tracked = tracked_map.get(it.pk, False)
            if not tracked:
                # Ordered quantity already covers the outsourced part.
                result[it.pk] = it.quantity or Decimal("0")
                continue
            got = scanned.get(it.pk, Decimal("0"))
            ordered = it.quantity or Decimal("0")
            # The outsourced part only fills the gap scanning hasn't
            # covered. If staff end up packing those meters from stock
            # after all, the scan supersedes them instead of billing the
            # customer twice. A genuine scan OVERAGE (got > ordered) still
            # bills in full — that's the documented behaviour.
            outsourced = it.outsourced_quantity or Decimal("0")
            if outsourced > 0:
                outsourced = max(Decimal("0"), min(outsourced, ordered - got))
            result[it.pk] = got + outsourced
        return result

    def unreceived_purchases(self):
        """Purchases bought for this order whose goods have not arrived yet
        — a draft purchase is an order placed with the supplier, nothing
        more. Cancelled ones are not waiting for anything."""
        return self.supplier_purchases.filter(status="ordered")

    @property
    def draft_purchase_numbers(self):
        """The numbers of the purchases still on their way in for this
        order, joined — what the list's delete confirmation names, since
        deleting the order cancels them. Reads the OrderList prefetch
        (`draft_purchases`) when it is there, so a long list stays one
        query."""
        drafts = getattr(self, "draft_purchases", None)
        if drafts is None:
            drafts = self.unreceived_purchases()
        return ", ".join(p.number for p in drafts)

    def billing_waits_for_goods(self):
        """True while the customer must not be charged yet: the order is
        still open and stock is on its way in from a supplier for it. The
        sale is posted when the last such purchase is received. An order
        that has shipped has sold whatever it sold, so it bills regardless
        of what a lingering draft says."""
        from .order_purchases import order_is_open
        return order_is_open(self) and self.unreceived_purchases().exists()

    def billable_value(self):
        """The amount that reflects on the current account/invoice — price × ORDERED
        quantity per line, summed. Equals total_value() by construction:
        the account, the invoice and the order screen all show the one
        number. Kept as its own method because every money caller reads
        it, so the rule has a single documented home. See
        get_billable_line_quantities()."""
        from decimal import Decimal, ROUND_HALF_UP
        qmap = self.get_billable_line_quantities()
        total = Decimal("0.00")
        for it in self.items.all():
            qty = qmap.get(it.pk, it.quantity or Decimal("0"))
            # Round per line, like subtotal(), so a fully-scanned order
            # bills exactly its total_value().
            total += ((it.price or Decimal("0")) * qty).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        # Adjustments are part of the deal, so they reach what the
        # account is owed as well as what the invoice prints — a delivery
        # fee is owed, a discount is not.
        return self._floor_at_zero(total + self.adjustments_total())

    def gross_profit(self):
        """Sum of every item's (price - cost) × quantity, plus the order's
        adjustments. Internal-only metric — NEVER include in customer-facing
        PDFs/invoices. For list views, pre-fetch items with
        select_related('product', 'product_variant') to avoid N+1
        queries."""
        from decimal import Decimal
        earned = sum((it.gross_profit() for it in self.items.all()), Decimal("0.00"))
        # Adjustments are revenue: a discount is revenue given away, a
        # delivery fee is revenue charged. The fee's own cost (the
        # courier) is an expense in the book, not a cost on this order —
        # so a charge reads as profit here until that expense is entered.
        return earned + self.adjustments_total()

    def total_cost(self):
        """Sum of every item's unit_cost × quantity. Counterpart to
        total_value(); revenue − total_cost == gross_profit."""
        from decimal import Decimal
        from marketing.models import attach_live_costs
        items = list(self.items.all())
        # One query for every line's cost, not one per line.
        attach_live_costs(it.product_variant for it in items if it.product_variant_id)
        return sum((it.line_cost() for it in items), Decimal("0.00"))

    def gross_margin_pct(self):
        """Gross profit as a percentage of revenue. Returns None when
        revenue is zero so templates can hide the metric instead of
        showing 'inf'."""
        from decimal import Decimal
        rev = self.total_value() or Decimal("0")
        if rev <= 0:
            return None
        return (self.gross_profit() / Decimal(str(rev)) * Decimal("100")).quantize(Decimal("0.1"))

    # ── Pre-orders ────────────────────────────────────────────────
    # An order whose goods were bought in for it (a purchase with
    # `for_order` set) and whose purchase is still a draft is waiting on
    # stock nobody owns yet — the supplier has not shipped, the rolls do
    # not exist, nothing can be packed. "Pending" reads as if the order
    # were merely unstarted; the shop floor needs to see that this one is
    # sold ahead of the goods. Confirming the purchase (the rolls arrive
    # and get reserved for the order) ends the pre-order by itself.

    @classmethod
    def with_pre_order_flag(cls, qs=None):
        """Annotate `has_draft_purchase` so a list of orders can label its
        pre-orders without a query per row."""
        from django.db.models import Exists, OuterRef
        from accounting.models_accounts import Invoice

        qs = cls.objects.all() if qs is None else qs
        return qs.annotate(has_draft_purchase=Exists(
            Invoice.objects.filter(for_order=OuterRef("pk"),
                                   type="purchase", status="ordered")
        ))

    @property
    def is_pre_order(self):
        """Open, and the purchase it was bought against is still a draft."""
        if (self.status or "pending") != "pending":
            return False
        flag = getattr(self, "has_draft_purchase", None)
        if flag is None:
            flag = self.supplier_purchases.filter(type="purchase",
                                                  status="ordered").exists()
        return bool(flag)

    @property
    def status_label(self):
        """The order's status as every screen names it — the choice label,
        except that a pending order still waiting on its purchase is a
        pre-order."""
        if self.is_pre_order:
            return _("Pre-order")
        return self.get_status_display()

    def get_client(self):
        if self.contact:
            return self.contact
        elif self.company:
            return self.company
        elif self.web_client:
            return self.web_client
        return "Unknown Client"

    def client_name(self):
        """Who the order is for, by name alone: the contact's or the
        company's, a web client's, else the guest it was placed by. ""
        when it names nobody — never get_client's "Unknown Client", and
        not a contact's str(), which adds their company after a bar."""
        if self.contact_id:
            return self.contact.name or ""
        if self.company_id:
            return self.company.name or ""
        if self.web_client_id:
            return self.web_client.name or self.web_client.username or ""
        first = (getattr(self, "guest_first_name", "") or "").strip()
        last = (getattr(self, "guest_last_name", "") or "").strip()
        return f"{first} {last}".strip()

    def save(self, *args, **kwargs):
        is_new = self.pk is None

        # Default the user-facing order date to today when creating a new
        # order. Existing orders keep whatever value is on the row (admins
        # can edit it via the OrderEdit view — see _is_admin gate there).
        if is_new and self.order_date is None:
            from django.utils import timezone
            self.order_date = timezone.localdate()

        # A number for every NEW order, taken before the insert so the row
        # is never briefly numberless and the unique constraint is settled
        # in one statement.
        #
        # Only new ones. The orders that predate this stay null and go on
        # being named by id ("Order #297") wherever they are printed —
        # numbering them now would hand a customer a reference for an order
        # they already hold paperwork for under another name.
        #
        # This used to run for web orders alone, off a MAX+1 read with no
        # lock, in the DK0000001 shape. All three are gone: every order is
        # numbered, the counter is locked, and the shape matches the
        # invoices and account codes it sits beside.
        if is_new and not self.order_number:
            self.order_number = OrderNumberSequence.take()

        super().save(*args, **kwargs)

    def __str__(self):
        # An order is named by its number and its customer, and this is
        # what a roll lookup, a hold or a notification prints for it —
        # sometimes to somebody who may see the roll and not the
        # customer (crm.Directory). They get the number alone.
        from crm.models import record_in_reach
        number = f"Order {self.order_number}" if self.order_number else f"Order #{self.pk}"
        if not record_in_reach(self.contact, self.company):
            return number
        if self.order_number:
            return f"{number} - {self.get_client()}"
        return f"{number} - {self.contact or self.company} "

    # ── Paid at the counter ───────────────────────────────────────
    def counter_takings(self):
        """What has been taken for this order and not given back, in its
        own currency: confirmed collections linked to it (OrderPayment)
        less confirmed refunds."""
        from decimal import Decimal
        net = Decimal("0.00")
        for link in self.payment_links.select_related("payment"):
            pay = link.payment
            if pay.status != "confirmed":
                continue
            if pay.type == "collection":
                net += pay.amount
            elif pay.type == "refund_in":
                net -= pay.amount
        return net

    def counter_gap(self):
        """For a retail order paid at the counter: (taken, owed, gap), where
        gap = owed − taken — more to collect when positive, money to give
        back when negative. None when there is nothing to say: not retail,
        nothing taken for it through the order form (older retail orders
        were never linked, and are left as they are), or the two agree.

        Owed is what the order bills, or nothing once it is cancelled or
        returned. The gap opens when the order is edited after the money
        was taken, or called off; the person at the counter decides what
        to do about it (settle_counter), nothing does it for them.
        """
        from decimal import Decimal
        if not self.is_retail_order or not self.payment_links.exists():
            return None
        taken = self.counter_takings()
        owed = (Decimal("0.00") if self.status in ("cancelled", "returned")
                else Decimal(str(self.billable_value() or 0)))
        gap = owed - taken
        if gap == 0:
            return None
        return taken, owed, gap


class OrderPayment(models.Model):
    """A payment taken for one order — a deposit, or a retail sale paid at
    the counter — tied to it by key.

    The old link was the payment's notes reading "ORD-<pk>". A collection
    entered by hand never carried it, so retail's automatic collection
    could not see it and took order 286's money twice. A key cannot be
    missed or mistyped."""
    order = models.ForeignKey("operating.Order", on_delete=models.CASCADE,
                              related_name="payment_links")
    payment = models.OneToOneField("accounting.Payment", on_delete=models.CASCADE,
                                   related_name="order_link")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.payment_id} for order {self.order_id}"


class OrderItem(models.Model):

    # an item can added to the order later
    created_at = models.DateTimeField(auto_now_add=True)
    # we should check when the status is updated
    updated_at = models.DateTimeField(auto_now=True)

    order = models.ForeignKey(Order, related_name="items", on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    # Every product is sold as one of its variants, so every line names
    # the one to send — the colour to cut, the rolls to match, the price.
    product_variant = models.ForeignKey(ProductVariant, on_delete=models.PROTECT)
    quantity = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    # The slice of `quantity` that is NOT coming out of our warehouse —
    # outsourced, sourced elsewhere, so no roll will ever be scanned for
    # it. Entered on the create/edit order sidebar's OUTSOURCED box.
    #
    # It exists because billing bills SCANNED meters (see
    # get_billable_line_quantities): without an explicit column, an
    # outsourced line on a product that happens to be stocked in a
    # warehouse looked identical to a line nobody had packed yet, and was
    # silently dropped from the invoice and the customer's current account.
    # quantity = scanned meters + outsourced_quantity.
    # NULL means "never recorded" (a line saved before this column
    # existed) as opposed to an explicit 0 = "nothing outsourced". The
    # edit sidebar needs that difference: for a legacy line it falls back
    # to deriving the figure from quantity − reserved rolls, which is
    # what the number meant implicitly before.
    outsourced_quantity = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, default=None,
        help_text="Quantity sourced from outside the warehouse — included in the invoice and the current account.",
    )
    target_quantity_per_pack = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    # Which physical package this line was packed into — ONLY used for
    # warehouse-untracked (catalog-only) lines, which have no roll to
    # scan/reserve so OrderStockReservation.pack doesn't apply to them.
    # Tracked lines are packed via their roll reservations instead; this
    # stays null for them.
    pack = models.ForeignKey(
        "Pack", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="catalog_items",
    )
    price = models.DecimalField(max_digits=10, decimal_places=2)
    description = models.TextField(blank=True, null=True)
    
    # Custom Curtain Fields
    is_custom_curtain = models.BooleanField(
        default=False,
        help_text=_("Is this a custom curtain order?")
    )
    custom_mounting_type = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        choices=[
            ('cornice', _("Cornice")),
            ('rustic', _("Rustic")),
        ],
        help_text=_("Mounting type")
    )
    custom_pleat_type = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        choices=[
            ('flat', _("Flat pleat")),
            ('kanun', _("Kanun pleat")),
            ('pipe', _("Pipe pleat")),
            ('water_wave', _("Water wave")),
            ('american', _("American pleat")),
            ('extrafor', _("Extrafor")),
        ],
        help_text=_("Pleat type")
    )
    custom_pleat_density = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        help_text=_("Pleat density (e.g. 1x2, 1x2.5, 1x3)")
    )
    custom_width = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        blank=True,
        null=True,
        help_text=_("Curtain width (cm)")
    )
    custom_height = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        blank=True,
        null=True,
        help_text=_("Curtain height (cm)")
    )
    custom_wing_type = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        choices=[
            ('single', _("Single panel")),
            ('double', _("Double panel")),
        ],
        help_text=_("Panel type")
    )
    custom_fabric_used_meters = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        blank=True,
        null=True,
        help_text=_("Fabric used (meters)")
    )
    
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default="pending")

    def display_status(self):
        return self.status

    def update_status_from_units(self):
        print("this has been called")
        unit_statuses = list(self.units.values_list("status", flat=True))

        if all(s == "completed" for s in unit_statuses):
            self.status = "completed"
        elif all(s == "ready" for s in unit_statuses):
            self.status = "ready"
        elif "in_production" in unit_statuses:
            self.status = "in_production"
        elif "pending" in unit_statuses:
            self.status = "pending"
        elif any(s == "ready" for s in unit_statuses):
            self.status = "partially_ready"
        else:
            self.status = "pending"

        self.save()

    def subtotal(self):
        """Line amount, rounded to cents here rather than by whoever
        displays it. A line IS money, so it can't carry sub-cent tails
        into a total — see Order.total_value()."""
        from decimal import Decimal, ROUND_HALF_UP
        return (self.price * self.quantity).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    def unit_cost_base(self):
        """Cost per unit as the catalog keeps it: base currency.

        The variant's own cost — what its stock on hand cost on average, or
        its stored cost when none is held (see ProductVariant.live_cost). A
        product has no cost of its own. Returns 0 if nothing is set so
        callers don't crash on None * Decimal.

        Where more is known, that comes first (order_purchases.
        known_line_costs_for): the rolls held for the line at their own cost,
        then what a purchase still on its way in brings for it at that
        purchase's price — the variant's cost only for whatever is left.
        The result is the average weighted by quantity. Read once per order
        and kept on it, so a page of lines asks once.
        """
        from decimal import Decimal
        catalog = Decimal("0")
        if self.product_variant and self.product_variant.live_cost is not None:
            catalog = Decimal(str(self.product_variant.live_cost))
        if not self.order_id:
            return catalog
        order = self.order
        from .order_purchases import known_line_costs, line_unit_cost
        known = getattr(order, "_known_line_costs", None)
        if known is None:
            known = order._known_line_costs = known_line_costs(order)
        return line_unit_cost(known.get(self.pk), self.quantity, catalog)

    def unit_cost(self):
        """Cost per unit IN THE ORDER'S CURRENCY, so it can be set against
        a price in that currency.

        Catalog costs are kept in base (see unit_cost_base); a euro order's
        price is in euros. Subtracting one from the other without this
        crossing is how a euro order's margin came out as though euros and
        dollars were the same money.
        """
        from decimal import Decimal

        cost = self.unit_cost_base()
        if not cost or not self.order_id:
            return cost
        rate = self.order.rate_to_base()
        if not rate or rate == Decimal("1"):
            return cost
        return (Decimal(str(cost)) / rate).quantize(Decimal("0.0001"))

    def line_cost(self):
        """Cost of this whole line, in the order's currency, rounded to
        cents like subtotal()."""
        from decimal import Decimal, ROUND_HALF_UP
        qty = self.quantity or Decimal("0")
        return (self.unit_cost() * qty).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    def gross_profit(self):
        """Revenue minus cost for this single line. Built from the two
        already-rounded halves rather than rounding (price - cost) * qty
        on its own, so subtotal() - line_cost() == gross_profit() holds
        exactly and the three never disagree by a cent."""
        from decimal import Decimal
        if self.price is None or self.quantity is None:
            return Decimal("0.00")
        return self.subtotal() - self.line_cost()

    def display_name(self):
        if self.product_variant:
            return f"{self.product_variant.product.title} [{self.product_variant.variant_sku}]"
        elif self.product:
            return self.product.title
        return "Unknown item"

    def display_sku(self):
        if self.product_variant:
            return self.product_variant.variant_sku
        elif self.product:
            return self.product.sku
        return "Unknown item SKU"

    # def __str__(self):
    #     if self.contact:
    #         return f"Order #{self.pk} - {self.contact.full_name}"
    #     elif self.company:
    #         return f"Order #{self.pk} - {self.company.name}"
    #     return f"Order #{self.pk}"
    def __str__(self):
        if self.product_variant:
            return f"{self.product.title} [{self.product_variant.variant_sku}] - {self.quantity} pcs"
        return f"{self.product.title} - {self.quantity} pcs"


class OrderAdjustment(models.Model):
    """A line on the order that isn't a product: a label and an amount.

    Delivery, packing, a partnership discount — everything the deal adds
    to or takes off the goods. Positive adds, negative takes off, so one
    kind of row covers both and the invoice can print them in the order
    they were agreed.

    Not an OrderItem with no product: an item is something picked,
    scanned, shipped and costed, and every one of those paths would have
    had to learn to skip a line that is only money. Not a field on the
    order either — there is usually more than one (freight AND packing),
    and a single box would force them into one label.

    The amount is in the ORDER's currency, like its line prices, and it
    reaches everything that reads the order's money: the order page, the
    invoice and its Excel, and what the customer's account says they owe
    (Order.billable_value → post_order_movement).
    """

    class Meta:
        ordering = ["position", "pk"]

    order = models.ForeignKey(Order, related_name="adjustments",
                              on_delete=models.CASCADE)
    label = models.CharField(
        max_length=120,
        help_text="What it is called on the invoice, e.g. “Delivery” or "
                  "“Partnership discount”.")
    amount = models.DecimalField(
        max_digits=12, decimal_places=2,
        help_text="In the order's currency. Positive adds to the total, "
                  "negative takes off.")
    # Where it sits among the others — the order they were agreed in is
    # the order they print in, and pk alone would reshuffle a row that
    # was deleted and re-added.
    position = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.label}: {self.amount}"


class OrderCargoReceipt(models.Model):
    """A photo or PDF of the carrier's receipt, attached when the order
    is handed to cargo — the proof it left, beside the carrier and
    tracking number the order already keeps.

    More than one per order: a shipment split across parcels comes with
    a receipt each, and a phone photo and the carrier's emailed PDF of
    the same slip are both worth keeping. The file lives on the CDN;
    this row is where it went and who put it there.
    """

    ALLOWED_TYPES = {
        "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
        "image/heic": "heic", "image/heif": "heif", "application/pdf": "pdf",
    }
    MAX_BYTES = 15 * 1024 * 1024

    class Meta:
        ordering = ["created_at", "pk"]

    order = models.ForeignKey(Order, related_name="cargo_receipts",
                              on_delete=models.CASCADE)
    file_url = models.URLField(max_length=500)
    # What it was called on the device it came from, so the list reads
    # "kargo-fisi.pdf" rather than a CDN hash.
    file_name = models.CharField(max_length=255, blank=True)
    content_type = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="cargo_receipts",
    )

    @property
    def is_pdf(self):
        return self.content_type == "application/pdf"

    def __str__(self):
        return f"{self.file_name or self.file_url} · order #{self.order_id}"


# This will be created when the machining starts
class OrderItemUnit(models.Model):
    # an item can added to the order later
    created_at = models.DateTimeField(auto_now_add=True)
    # we should check when the status is updated
    updated_at = models.DateTimeField(auto_now=True)
    order_item = models.ForeignKey(
        OrderItem, related_name="units", on_delete=models.CASCADE
    )
    # this is the actual quantity
    quantity = models.DecimalField(max_digits=10, decimal_places=2)
    qr_code_url = models.URLField(blank=True, null=True)
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default="pending")

    # print save errors
    def save(self, *args, **kwargs):
        try:
            self.full_clean()  # validate fields before saving
        except ValidationError as e:
            print("💥 Validation error on OrderItemUnit:")
            print(e.message_dict)  # print field-specific errors
            traceback.print_exc()
            raise  # re-raise the error so it doesn’t fail silently

        super().save(*args, **kwargs)


# not used yet
class Production(models.Model):
    order = models.ForeignKey(
        Order, related_name="production", on_delete=models.CASCADE
    )


# GEMBA
class WorkStation(models.Model):
    name = models.CharField(max_length=150, unique=True)


class Warehouse(models.Model):
    KIND_CHOICES = [
        ("normal", "Normal"),
        ("combined", pgettext_lazy("warehouse kind", "Combined")),
    ]

    name = models.CharField(max_length=150, unique=True)
    location = models.CharField(max_length=255, blank=True, null=True)
    # Where the storefront says this stock stands: a city, and a country
    # as its ISO code ("TR"), the way the storefront stores countries, so
    # the site names it in the buyer's language (operating/countries.py).
    # Not `location`: that holds a street address, which is the staff's to
    # know. Both blank falls back to the warehouse name (see shown_as).
    city = models.CharField(max_length=100, blank=True, default="")
    country = models.CharField(max_length=2, blank=True, default="")
    # The rest of its postal address, as a CRM record's, with the city
    # and country above: where goods bought for it are delivered (the
    # purchase order prints it). Staff's only; the storefront is told the
    # city and country alone. Replaces `location`, kept until its text has
    # been moved into these.
    address = models.CharField(max_length=255, blank=True, default="")
    address_line2 = models.CharField(max_length=255, blank=True, default="")
    state = models.CharField(max_length=10, blank=True, default="")
    postal_code = models.CharField(max_length=20, blank=True, default="")
    # Whether the storefront offers this warehouse's stock — in the roll
    # picker and in the stock figures it shows. A shop abroad whose goods
    # can't be shipped to the site's buyers is switched off. Off for a new
    # warehouse, so publishing stock is somebody's decision. Staff sell
    # from every warehouse either way.
    on_storefront = models.BooleanField(default=False)
    # Shipping reach: which countries this warehouse's goods may be sent
    # to (operating.shipping). Always its own country; to others, every
    # one, only those listed, or every one but those listed — Almaty's
    # textiles can't go into Türkiye.
    SHIPS_TO_CHOICES = [
        ("everywhere", _("Every country")),
        ("only", _("Only these countries")),
        ("except", _("Every country except these")),
    ]
    ships_to = models.CharField(max_length=10, choices=SHIPS_TO_CHOICES, default="everywhere")
    ships_to_countries = ArrayField(models.CharField(max_length=2), default=list, blank=True)
    # Countries it is offered first for, before nearer warehouses — a
    # customs union, a cheap route (Almaty for Russia).
    ships_best_to = ArrayField(models.CharField(max_length=2), default=list, blank=True)
    description = models.TextField(blank=True, null=True)
    # "combined" = a VIRTUAL warehouse that merges other warehouses into
    # one browsing/search view (e.g. Laleli Store + Factory Solids). It
    # holds no products of its own — its detail page reads the members'
    # stock — and intake/mutation flows are blocked on it.
    kind = models.CharField(max_length=12, choices=KIND_CHOICES,
                            default="normal", db_index=True)
    combined_sources = models.ManyToManyField(
        "self", symmetrical=False, blank=True, related_name="combined_views",
        help_text="Member warehouses this combined warehouse merges",
    )
    # Which book owns this warehouse's stock. Required: the shelves are
    # a business's asset, and who may read them, which orders may draw
    # on them and whose net worth they count toward all follow from it.
    # It was optional, and a warehouse that answered "no book" was shown
    # to everyone and searchable from every order.
    #
    # PROTECT rather than SET_NULL: a book holding stock cannot be
    # deleted out from under it.
    #
    # Only a NORMAL warehouse has one. A combined warehouse owns no stock,
    # so there is nothing for a book to own; its members each carry their
    # own, and `owning_book` reads it off them. The constraint in Meta
    # holds both halves.
    accounting_book = models.ForeignKey(
        'accounting.Book',
        on_delete=models.PROTECT,
        related_name='warehouses',
        null=True, blank=True,
        help_text="Accounting book this warehouse's stock belongs to "
                  "(normal warehouses only)"
    )
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                check=(models.Q(kind="normal", accounting_book__isnull=False)
                       | models.Q(kind="combined", accounting_book__isnull=True)),
                name="warehouse_book_only_on_normal",
            ),
        ]

    def __str__(self):
        return self.name

    def postal_lines(self):
        """Its postal address, line by line, as documents print it. One
        whose address has not been moved out of `location` yet prints
        that."""
        from .cities import address_lines
        if not self.address and (self.location or "").strip():
            return [self.location.strip()]
        return address_lines(self)

    @property
    def shown_as(self):
        """Where this warehouse's stock stands, as customers are told:
        "Istanbul, TR", or its name when neither is filled in."""
        return ", ".join(part for part in (self.city.strip(), self.country.strip()) if part) or self.name

    @property
    def is_combined(self):
        return self.kind == "combined"

    def source_book_ids(self):
        """Ids of the books whose stock this warehouse shows: its own for a
        normal warehouse, every member's for a combined one."""
        if not self.is_combined:
            return {self.accounting_book_id} if self.accounting_book_id else set()
        return set(self.combined_sources.values_list("accounting_book_id", flat=True))

    @property
    def owning_book(self):
        """The one book this warehouse's stock belongs to, or None.

        A combined warehouse whose members all sit in the same book belongs
        to that book. One that mixes books belongs to none of them — naming
        either would be wrong about the other's shelves."""
        if not self.is_combined:
            return self.accounting_book
        if not hasattr(self, "_owning_book"):
            ids = self.source_book_ids()
            self._owning_book = None
            if len(ids) == 1:
                from accounting.models import Book
                self._owning_book = Book.objects.filter(pk=ids.pop()).first()
        return self._owning_book

    def in_reach_of(self, member):
        """Whether this member may work with the warehouse's stock at all:
        it is one they may read, or a member of a combined warehouse they
        may read — whose page links straight into each member's rolls.

        Wider than visible_to on purpose. That one decides whose shelves
        are LISTED; this one decides which warehouse ids a member may
        hand to a stock page."""
        if self.visible_to(member):
            return True
        return any(c.visible_to(member) for c in self.combined_views.all())

    @classmethod
    def ids_in_reach_of(cls, member):
        """Ids of every warehouse in_reach_of(member)."""
        from accounting.services_accounts import member_books
        books = member_books(member)
        own = set(cls.objects.filter(accounting_book__in=books)
                  .values_list("pk", flat=True))
        combined = set(cls.objects.filter(combined_sources__in=own)
                       .values_list("pk", flat=True))
        through = set(cls.objects.filter(combined_views__in=combined)
                      .values_list("pk", flat=True))
        return own | combined | through

    def visible_to(self, member):
        """Whether this member may read the warehouse's shelves: they must
        work in at least one of the books whose stock it shows.

        For a normal warehouse that is its own book, so the rule is the
        plain one — Ergene's shelves are for Ergene's people. A combined
        warehouse is the deliberate exception: merging Laleli's depots
        with Ergene's is a decision that the two are browsed together, so
        whoever works in either book sees the whole of it. Only someone
        with a book in common with a member sees it at all, and a
        warehouse showing no book's stock is shown to nobody."""
        from accounting.services_accounts import member_books
        ids = self.source_book_ids()
        if not ids:
            return False
        allowed = set(member_books(member).values_list("pk", flat=True))
        return bool(ids & allowed)

    def scope_ids(self):
        """Warehouse ids whose stock this warehouse SHOWS: its members for
        a combined (ortak) warehouse, else just itself. Every read path on
        the detail page filters on this instead of warehouse=self."""
        if self.is_combined:
            ids = list(self.combined_sources.values_list("id", flat=True))
            return ids or [self.pk]
        return [self.pk]

    def _total_value_annotations(self):
        """SQL expressions mirroring WarehouseProduct.unit_cost_usd/try's
        purchase_price fallback (see those methods for the rules), so the
        warehouse rollups run as ONE aggregate query instead of pulling
        every product row into Python — with thousands of products over a
        remote DB the loop version took seconds per call."""
        from decimal import Decimal
        from django.db.models import Case, When, Q, F, Value, DecimalField
        from django.db.models.functions import Coalesce
        rate = WarehouseProduct._usd_try_rate()  # fetched ONCE, inlined
        _dec = DecimalField(max_digits=20, decimal_places=4)

        usd_cases = [When(Q(purchase_currency__isnull=True) | Q(purchase_currency=""),
                          then=F("purchase_price"))]
        try_cases = []
        # Upper() comparisons mirror the .upper() in the Python methods.
        usd_cases.append(When(Q(purchase_currency__iexact="USD") | Q(purchase_currency__iexact="EUR"),
                              then=F("purchase_price")))
        try_cases.append(When(purchase_currency__iexact="TRY", then=F("purchase_price")))
        if rate and rate > 0:
            usd_cases.append(When(purchase_currency__iexact="TRY",
                                  then=F("purchase_price") / Value(rate, output_field=_dec)))
            try_cases.append(When(Q(purchase_currency__isnull=True) | Q(purchase_currency="")
                                  | Q(purchase_currency__iexact="USD"),
                                  then=F("purchase_price") * Value(rate, output_field=_dec)))
        unit_usd = Coalesce(F("cost_usd"), Case(*usd_cases, default=None, output_field=_dec),
                            output_field=_dec)
        unit_try = Coalesce(F("cost_try"), Case(*try_cases, default=None, output_field=_dec),
                            output_field=_dec)
        return unit_usd, unit_try

    def total_value_usd(self):
        """Net worth in the base currency, as ONE aggregate query. A
        combined (ortak) warehouse rolls up its MEMBERS' stock — it owns
        none.

        Summed over the stock itself, at what each item cost. It used to
        be quantity x the SKU's cost_usd, which is a last-purchase price:
        a dearer delivery silently revalued everything already on the
        shelf, and the headline moved without a meter going anywhere. This
        is the same expression accounting.services_ledger._inventory_value
        counts, so the warehouse page and the balance sheet cannot drift.
        """
        from decimal import Decimal
        from django.db.models import Sum, F, DecimalField
        from django.db.models.functions import Coalesce
        _dec = DecimalField(max_digits=20, decimal_places=4)
        return WarehouseProductItem.objects.filter(
            product__warehouse_id__in=self.scope_ids(),
            status__in=("in_stock", "partial"),
            quantity_remaining__isnull=False,
        ).aggregate(
            usd=Coalesce(
                Sum(F("quantity_remaining") * F("unit_cost_base"), output_field=_dec),
                Decimal("0"), output_field=_dec),
        )["usd"]

    def product_count(self):
        return self.products.count()


class WarehouseProduct(models.Model):
    """A product instance held inside a warehouse. Mirrors marketing.Product
    but lives under a warehouse so the same SKU can have different stock per
    warehouse without coupling to the marketing catalog.
    """

    CURRENCY_CHOICES = [
        ('USD', 'USD'),
        ('TRY', 'TRY'),
        ('EUR', 'EUR'),
    ]

    warehouse = models.ForeignKey(
        Warehouse,
        related_name="products",
        on_delete=models.CASCADE,
    )
    name = models.CharField(max_length=255)
    sku = models.CharField(max_length=64, blank=True, null=True, db_index=True)
    barcode = models.CharField(max_length=64, blank=True, null=True)
    model = models.CharField(max_length=128, blank=True, null=True)
    quantity = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    # What this product is counted in and how it is packed are facts about
    # the MAIN product, so they are read from it (see the `unit` and
    # `pack_type` properties) rather than stored here, where one product's
    # rows could disagree. The constants stay reachable from this class for
    # the code that already names them.
    UNIT_CHOICES = units.UNIT_CHOICES
    UNIT_SHORT = units.UNIT_SHORT
    PACK_CHOICES = units.PACK_CHOICES
    PACK_NOUN = units.PACK_NOUN
    PACK_ICON = units.PACK_ICON
    PACK_FOR_UNIT = units.PACK_FOR_UNIT
    QUANTITY_LABEL = units.QUANTITY_LABEL

    # Original purchase price as imported from Excel. No cost is below
    # zero (see the CheckConstraints in Meta, which hold for the bulk
    # import and intake paths that never call full_clean()).
    purchase_price = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0"))],
    )
    purchase_currency = models.CharField(
        max_length=4, choices=CURRENCY_CHOICES, default='USD'
    )

    # Cost computed in USD and TRY (line totals = qty * unit cost).
    # 4 decimals ON PURPOSE: these are DERIVED through an FX division, so
    # unlike purchase_price they carry genuine sub-cent value — ₺100.00 /
    # 42.4318 is $2.3567, and cost_try (price × rate) is fractional on
    # every USD purchase. Rounding at rest costs real money once meters
    # are multiplied back in. Screens render these with floatformat:2, so
    # they still read as plain cents next to purchase_price.
    cost_usd = models.DecimalField(
        max_digits=14, decimal_places=4, null=True, blank=True,
        help_text="Unit cost in USD",
        validators=[MinValueValidator(Decimal("0"))],
    )
    cost_try = models.DecimalField(
        max_digits=14, decimal_places=4, null=True, blank=True,
        help_text="Unit cost in TRY",
        validators=[MinValueValidator(Decimal("0"))],
    )

    # The hidden marketing ProductVariant this warehouse item maps to.
    # A scanned roll is really a *variant* (MRK-coded, with stock); its
    # parent marketing.Product groups all variants of the same base name.
    # Lets the warehouse list group by main product and keeps re-scans
    # de-duplicated. SET_NULL so deleting a catalog variant never wipes stock.
    # What this row IS: one variant, on one warehouse's shelves. PROTECT,
    # because a variant deleted from under its stock left the stock with
    # no catalog entry at all.
    catalog_variant = models.ForeignKey(
        "marketing.ProductVariant",
        on_delete=models.PROTECT,
        null=True, blank=True,
        related_name="warehouse_products",
        help_text="The catalog variant this stock is.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['warehouse', 'sku']),
        ]
        constraints = [
            models.CheckConstraint(
                check=models.Q(**{f"{field}__gte": 0}) | models.Q(**{f"{field}__isnull": True}),
                name=f"operating_warehouseproduct_{field}_not_negative",
            )
            for field in ("purchase_price", "cost_usd", "cost_try")
        ] + [
            # A variant stands in a warehouse once. A second row for it was
            # the same goods under two SKUs.
            models.UniqueConstraint(
                fields=["warehouse", "catalog_variant"],
                name="operating_warehouseproduct_one_row_per_variant",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.sku or '-'}) @ {self.warehouse.name}"

    @classmethod
    def in_warehouse(cls, warehouse, other):
        """The row holding `other`'s variant in `warehouse`, or None. The
        variant is asked first: a row whose SKU was spelled another way is
        still that variant's row. The SKU only speaks for a row with no
        variant yet."""
        rows = cls.objects.filter(warehouse=warehouse)
        if other.catalog_variant_id:
            row = rows.filter(catalog_variant_id=other.catalog_variant_id).first()
            if row is not None:
                return row
        if other.sku:
            return rows.filter(sku__iexact=other.sku).first()
        return None

    def save(self, *args, **kwargs):
        # The row's barcode is the variant's, carried for goods sold by
        # count. A product tracked item by item has a barcode on each item
        # and none here — not a scanned roll's label copied up, nor one
        # typed on the edit form or read from a sheet.
        if self.barcode and self.catalog_variant_id and not self.sold_by_count:
            self.barcode = None
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {*kwargs["update_fields"], "barcode"}
        super().save(*args, **kwargs)

    @property
    def catalog_product(self):
        """The main product this row is stock of, or None while unlinked.
        List views select_related("catalog_variant__product") so reading
        it costs no query per row."""
        variant = self.catalog_variant if self.catalog_variant_id else None
        return variant.product if variant is not None else None

    @property
    def unit(self):
        """What this row is counted in — its main product's unit. A row not
        yet linked to one is meters, what every unlinked import is."""
        product = self.catalog_product
        return product.unit if product is not None else units.DEFAULT_UNIT

    @property
    def pack_type(self):
        product = self.catalog_product
        return product.pack_type if product is not None else units.DEFAULT_PACK

    @property
    def tracking(self):
        product = self.catalog_product
        return product.tracking if product is not None else units.DEFAULT_TRACKING

    @property
    def unit_short(self):
        """The unit as it is printed next to a number — "m", "pcs".

        Templates render `{{ p.quantity }} {{ p.unit_short }}` instead of a
        hardcoded "m"."""
        return units.unit_short(self.unit)

    @property
    def item_noun(self):
        """"roll" / "box" — one stock item of this product, singular."""
        return units.pack_nouns(self.pack_type)[0]

    @property
    def item_noun_plural(self):
        return units.pack_nouns(self.pack_type)[1]

    @property
    def item_icon(self):
        return units.PACK_ICON.get(self.pack_type, "fa-layer-group")

    @property
    def counts_packs(self):
        """False for loose stock: its rows show a quantity and no count of
        containers (units.counts_packs)."""
        return units.counts_packs(self.pack_type)

    @property
    def sold_by_count(self):
        """True where the barcode names the variant, not one item of it
        (units.by_variant): an order takes a quantity of this product
        and the stock entries it comes off are chosen for it."""
        return units.by_variant(self.tracking)

    @property
    def printed_barcode(self):
        """The barcode printed on every piece of this product: the row's
        own, else its catalogue variant's."""
        own = (self.barcode or "").strip()
        if own:
            return own
        variant = self.catalog_variant if self.catalog_variant_id else None
        return ((variant.variant_barcode or "").strip() if variant else "")

    @property
    def quantity_label(self):
        """Column heading for this product's quantity — "Length" for cloth,
        "Weight" for anything sold by the kilo, "Quantity" for things that
        are counted."""
        return units.quantity_label(self.unit)

    # Live USD/TRY rate fetched lazily so the model file doesn't pull
    # in accounting at import time. Cached per call.
    @staticmethod
    def _usd_try_rate():
        try:
            from accounting.services import get_exchange_rate
            from decimal import Decimal as _D
            r = get_exchange_rate("USD", "TRY")
            if r:
                return _D(str(r))
        except Exception:
            pass
        return None

    @staticmethod
    def _stock_cost_exprs():
        """(value, quantity) over the stock standing on this product's floor.

        Correlated subqueries rather than a stored column. The weighted
        average has to follow every meter that arrives, ships, is cut or
        is deleted, and more than ten code paths move those meters —
        several of them by an incremental delta rather than a recompute.
        A stored average would fall out of step with the shelf at the
        first one anybody forgot, which is the failure this whole
        exercise exists to end. Derived, it cannot.
        """
        from django.db.models import DecimalField, F, OuterRef, Subquery, Sum
        _dec = DecimalField(max_digits=20, decimal_places=4)
        on_floor = (WarehouseProductItem.objects
                    .filter(product=OuterRef("pk"),
                            status__in=("in_stock", "partial"),
                            quantity_remaining__isnull=False)
                    .values("product"))
        value = Subquery(
            on_floor.annotate(v=Sum(F("quantity_remaining") * F("unit_cost_base"),
                                  output_field=_dec)).values("v")[:1],
            output_field=_dec)
        meters = Subquery(
            on_floor.annotate(m=Sum("quantity_remaining", output_field=_dec))
                  .values("m")[:1],
            output_field=_dec)
        return value, meters

    @staticmethod
    def _last_cost_expr():
        """What the most recently received item cost, whatever its
        status — sold and consumed items keep their unit_cost_base.

        Shown in place of the average once nothing is left on the floor,
        so a sold-out SKU still says what it cost. Never part of a value:
        stock that is gone is worth nothing on the balance sheet.
        """
        from django.db.models import DecimalField, OuterRef, Subquery
        return Subquery(
            WarehouseProductItem.objects
            .filter(product=OuterRef("pk"))
            .order_by("-scanned_at", "-id")
            .values("unit_cost_base")[:1],
            output_field=DecimalField(max_digits=20, decimal_places=4))

    @classmethod
    def with_stock_costs(cls, qs=None):
        """Annotate `stock_value`, `stock_quantity`, `avg_cost` and
        `last_cost`.

        `avg_cost` is what one unit of this SKU actually cost, weighted
        by quantity — NOT the plain mean of the items, which would let a
        5 m remnant count for as much as a 400 m bolt. `stock_value` is the
        exact figure the balance sheet counts, so a list total and the
        books agree by construction rather than by coincidence.
        `last_cost` is the fallback for a SKU with nothing on the floor
        (see _last_cost_expr).
        """
        from django.db.models import Case, DecimalField, F, When
        _dec = DecimalField(max_digits=20, decimal_places=4)
        value, meters = cls._stock_cost_exprs()
        return (
            (cls.objects.all() if qs is None else qs)
            .annotate(stock_value=value, stock_quantity=meters,
                      last_cost=cls._last_cost_expr())
            .annotate(avg_cost=Case(
                When(stock_quantity__gt=0,
                     then=F("stock_value") / F("stock_quantity")),
                default=None, output_field=_dec))
        )

    def unit_cost_usd(self):
        """Best-effort unit cost in USD. Prefers the stored cost_usd
        field; falls back to purchase_price converted from the
        purchase_currency. Returns Decimal or None."""
        from decimal import Decimal as _D
        if self.cost_usd is not None:
            return self.cost_usd
        if self.purchase_price is None:
            return None
        cur = (self.purchase_currency or "USD").upper()
        if cur == "USD" or cur == "EUR":
            # EUR ≈ USD as a coarse fallback (better than $0).
            return self.purchase_price
        if cur == "TRY":
            rate = self._usd_try_rate()
            if rate and rate > 0:
                return (self.purchase_price / rate).quantize(_D("0.0001"))
        return None

    def unit_cost_try(self):
        from decimal import Decimal as _D
        if self.cost_try is not None:
            return self.cost_try
        if self.purchase_price is None:
            return None
        cur = (self.purchase_currency or "USD").upper()
        if cur == "TRY":
            return self.purchase_price
        if cur == "USD":
            rate = self._usd_try_rate()
            if rate:
                # 4dp to match unit_cost_usd() and the cost_try column —
                # rounding to kuruş here made the fallback disagree with
                # the stored value for the same product.
                return (self.purchase_price * rate).quantize(_D("0.0001"))
        return None

    def total_cost_usd(self):
        unit = self.unit_cost_usd()
        if unit is None:
            return None
        return (self.quantity or 0) * unit

    def total_cost_try(self):
        unit = self.unit_cost_try()
        if unit is None:
            return None
        return (self.quantity or 0) * unit


class WarehouseProductItem(models.Model):
    """A single physical roll/bale of a WarehouseProduct. Each scan
    via the warehouse camera adds one of these. The parent
    WarehouseProduct.quantity is the rolled-up sum of all roll
    meters — kept consistent in the scan view."""

    STATUS_CHOICES = [
        ("in_stock", "In stock"),
        ("partial", "Partially used"),
        ("consumed", "Fully consumed"),
    ]

    product = models.ForeignKey(
        WarehouseProduct,
        related_name="stock_items",
        on_delete=models.CASCADE,
    )
    # How much of the product this stock item is, in the parent's `unit`.
    # Meters for a roll of fabric, sets for a box of ready-made curtains,
    # kilos for a bale. These were named `meters`/`quantity_remaining` back
    # when the warehouse held nothing but fabric; the arithmetic never
    # cared, but every screen said "m" and there was no way to hold
    # anything counted differently. Read `product.unit` for what they mean.
    quantity = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="How much arrived, in the product's unit of measure",
    )
    quantity_remaining = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="How much is left (drops as stock-outs happen)",
    )
    # The barcode printed on the label — each roll has a UNIQUE barcode
    # so we can scan it later for stock-out / order picking. Unique across
    # every warehouse, not just within one: a scanner reads the label with
    # no idea where it is standing, so the same code in two locations means
    # the same physical roll counted twice. NULL is still allowed (Postgres
    # lets NULLs repeat) for a roll whose label was never captured.
    barcode = models.CharField(max_length=64, blank=True, null=True, unique=True)
    lot_number = models.CharField(max_length=64, blank=True, null=True)
    # The code the MANUFACTURER printed on this roll, kept exactly as it
    # was scanned. Most of our mills barcode at roll level, so this is a
    # serial: it names this physical roll and says nothing about which
    # product it is (that is SupplierItem, keyed on their article number).
    #
    # Worth storing even though we mint our own `barcode` above, because
    # it is the only language we share with the supplier about one roll.
    # When they write "lot 4471, roll 8691234000123 was off-shade", this
    # column is what turns that sentence into a row.
    #
    # NOT unique: two suppliers can print the same digits, and a mill
    # restarting its counter each year will reissue its own. Indexed so a
    # scan can find it; ambiguity is resolved by the purchase behind the
    # roll, which names the supplier.
    supplier_barcode = models.CharField(
        max_length=64, blank=True, null=True, db_index=True,
        help_text="The supplier's own code for this roll, as printed",
    )
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default="in_stock", db_index=True,
    )
    # Factory-second flag — imperfect roll, sold as-is at a different
    # price / not counted with first-quality stock for order fulfilment
    # decisions. Staff tag it manually via the roll-edit modal.
    is_second = models.BooleanField(default=False, db_index=True)
    # What the whole stock item weighed when it arrived, as its label says.
    # Most labels don't, so most stay blank and their weight is worked
    # out from the product's GSM instead (see operating.weights).
    weight_kg = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Weight on arrival in kg, when the label states it",
    )
    notes = models.TextField(blank=True, null=True)
    # Camera-scan provenance
    scanned_at = models.DateTimeField(auto_now_add=True)
    scanned_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scanned_stock_items",
    )
    # The captured label photo, on the CDN. Bunny rather than the local disk
    # because the app runs on a container with no mounted volume: every
    # deploy wiped MEDIA_ROOT, and 3,611 rolls were left pointing at photos
    # that no longer existed. Nothing noticed, because nothing ever
    # displayed them.
    image_url = models.URLField(
        max_length=500, blank=True, null=True,
        help_text="CDN URL of the captured label image (kept for audit)",
    )
    # The same photo on local disk — how it was stored before the CDN. Kept
    # for the rolls scanned that way, and still written as a fallback when
    # Bunny is switched off or an upload fails, so a scan never loses its
    # photo just because the CDN is unreachable. Read `label_image_url()`
    # rather than either field.
    source_image = models.ImageField(
        upload_to="roll_scans/%Y/%m/", blank=True, null=True,
        help_text="The captured label image, stored locally (legacy)",
    )
    ocr_raw = models.TextField(
        blank=True, null=True,
        help_text="Raw OCR text — useful for debugging misreads",
    )
    # The purchase-invoice LINE this physical stock item was received against —
    # lets the purchase-order detail page drill all the way down from
    # "we bought 115m of seta grey from deneme" to the exact stock items that
    # arrived. Set at intake time (WarehouseManualAdd); SET_NULL so
    # deleting/cancelling an invoice never deletes real warehouse stock.
    purchase_invoice_item = models.ForeignKey(
        "accounting.InvoiceItem",
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name="warehouse_stock_items",
    )
    # What THIS item cost, stamped once when it was received and never
    # rewritten. WarehouseProduct.cost_usd is a last-purchase price: the
    # intake path overwrites it every time a batch arrives at a new price,
    # which retroactively revalues fabric bought months ago. That is fine
    # for "what would this cost to replace" and wrong for the ledger,
    # where account 1300 is built from what was actually paid. Crediting
    # stock out at a price nobody paid makes 1300 drift from the shelf
    # with no entry that could ever explain the difference.
    #
    # Base currency, meaning the base currency of the book that owns this
    # item's warehouse (product.warehouse.accounting_book). Every book is
    # USD today, so intake stamps this straight from cost_usd; a book
    # based on anything else has to convert at intake, which is the one
    # place that knows the rate on the day the goods arrived.
    # Required (operating 0124): every stock item carries what it cost.
    unit_cost_base = models.DecimalField(
        max_digits=14, decimal_places=4,
        help_text="Unit cost when received, in the owning book's base currency",
        validators=[MinValueValidator(Decimal("0"))],
    )
    # Of unit_cost_base, what its purchase's charges add per unit — the
    # delivery owed to a carrier, spread over the goods it brought
    # (accounting.purchase_charges). Kept apart so a charge changed later
    # replaces its share instead of piling onto it.
    charges_per_unit = models.DecimalField(
        max_digits=14, decimal_places=4, default=Decimal("0"),
        help_text="Part of unit_cost_base that is the purchase's charges",
    )
    # Set while the roll is away at a supplier being worked on (crystals,
    # embroidery, …): the open processing line of the purchase that sent
    # it. Still ours and still valued, but no order can pick it and the
    # storefront doesn't offer it. Cleared when it comes back or the
    # purchase is cancelled. See accounting.processing.
    processing_line = models.ForeignKey(
        "accounting.ProcessingLine", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )

    def save(self, *args, **kwargs):
        """A stock item is born knowing what it cost: every item carries a
        unit_cost_base, so the ledger can value it, an order can cost it and
        nothing falls back to a guess later. The entry points ask for the
        price first (receipt, label scan); this is what stops a path that
        forgets. An item given no cost of its own is stamped with what its
        stock row costs now, as the receipt and the scan do; with neither it
        is refused. bulk_create skips save(), so the import commands check
        it themselves."""
        if self._state.adding and self.unit_cost_base is None:
            self.unit_cost_base = self.product.cost_usd if self.product_id else None
            if self.unit_cost_base is None:
                raise ValidationError(_("A stock item needs its cost: %(item)s has none.")
                                      % {"item": self.barcode or self.product_id})
        super().save(*args, **kwargs)

    @property
    def is_away(self):
        return self.processing_line_id is not None

    class Meta:
        ordering = ["-scanned_at"]
        indexes = [
            models.Index(fields=["product", "-scanned_at"]),
        ]
        constraints = [
            models.CheckConstraint(
                check=models.Q(unit_cost_base__gte=0) | models.Q(unit_cost_base__isnull=True),
                name="operating_warehouseproductitem_unit_cost_base_not_negative",
            ),
        ]

    # How an order form names this stock item to the server and back.
    #
    # A roll of cloth has a barcode of its own and that is its name. A
    # batch of alike pieces has none — the printed barcode is its
    # product's (WarehouseProduct.printed_barcode) — so it goes by its id,
    # marked with a "#" no real barcode starts with. The form treats the
    # key as an opaque string, which is what lets one picker, one save
    # path and one reconcile serve both kinds of stock.
    PICK_KEY_PREFIX = "#"

    @property
    def pick_key(self):
        return (self.barcode or "").strip() or f"{self.PICK_KEY_PREFIX}{self.pk}"

    @classmethod
    def matching_pick_key(cls, queryset, key):
        """`queryset` narrowed to the stock item(s) `key` names: one by id
        for a "#123" key, else every item carrying that barcode."""
        key = (key or "").strip()
        if key.startswith(cls.PICK_KEY_PREFIX) and key[1:].isdigit():
            return queryset.filter(pk=int(key[1:]))
        return queryset.filter(barcode__iexact=key)

    def __str__(self):
        return (f"Stock item #{self.pk} · {self.quantity} {self.product.unit_short}"
                f" · {self.product.sku or self.product.name}")

    def label_image_url(self):
        """Where this roll's label photo can actually be fetched, or None.

        The CDN copy wins; a locally-stored one answers for rolls scanned
        before the move to Bunny. Templates ask `has_label_image` and link
        to the `warehouse_roll_photo` view rather than reading either field,
        so a photo that moves storage doesn't move in the markup too.

        A local path is NOT proof the file is there — the disk it was
        written to is wiped on every deploy. The view handles the miss.
        """
        if self.image_url:
            return self.image_url
        if self.source_image:
            try:
                return self.source_image.url
            except ValueError:
                return None
        return None

    @property
    def has_label_image(self):
        return bool(self.image_url or self.source_image)


class StockMovement(models.Model):
    """A row in the stock-movement ledger for a WarehouseProduct.
    Every change in inventory — scanned-in roll, sold/consumed meters,
    manual adjustment — emits one of these so the product detail page
    can show a date-by-date timeline."""

    TYPE_CHOICES = [
        ("in", "Stock in"),
        ("out", "Stock out"),
        ("adjustment", "Adjustment"),
    ]

    product = models.ForeignKey(
        WarehouseProduct,
        related_name="movements",
        on_delete=models.CASCADE,
    )
    stock_item = models.ForeignKey(
        WarehouseProductItem,
        related_name="movements",
        on_delete=models.SET_NULL,
        null=True, blank=True,
        help_text="The specific stock item affected, when applicable",
    )
    movement_type = models.CharField(
        max_length=16, choices=TYPE_CHOICES, db_index=True,
    )
    # Always positive — sign comes from movement_type. Stored in meters.
    quantity = models.DecimalField(max_digits=10, decimal_places=2)
    reason = models.CharField(max_length=255, blank=True, null=True)
    # Why stock left, when that decides where its cost goes in the ledger.
    # Blank is the old meaning — a sale or an unspecified stock-out, posted
    # as cost of goods sold. A sample given to a client is marketing, not
    # the cost of anything sold (services_posting.lines_for_stock_movement).
    # So is a piece cut for the showroom or a trade show, which goes to
    # nobody in particular.
    #
    # Stock that was there and is not there to sell any more — lost, damaged,
    # defective — is a "loss": it left the item like any other stock-out, and
    # its cost is inventory shrinkage rather than the cost of a sale.
    #
    # "correction" is the one purpose an ADJUSTMENT carries: the item was
    # re-measured and the quantity it was RECEIVED at is corrected, so
    # nothing left it at all. The difference is inventory shrinkage too, and
    # its quantity is signed — negative is shorter, positive is longer.
    #
    # Two purposes belong to stock coming IN with no purchase behind it, and
    # say where its value comes from. "opening" is a warehouse's stock being
    # recorded for the first time: it came in with the business, so it is
    # opening balance equity. "found" is an item that turned up after that
    # was done: the count was short by it, so it comes back off inventory
    # shrinkage, the way a re-measure that finds more does.
    PURPOSE_CHOICES = [
        ("", "—"),
        ("sample", "Sample for a client"),
        ("display", "Display — showroom or trade show"),
        ("loss", "Lost, damaged or defective"),
        ("correction", "Re-measured"),
        ("opening", "Opening stock"),
        ("found", "Found after the stock was recorded"),
    ]
    # The purposes stock can ARRIVE with when no purchase brought it.
    UNPURCHASED_PURPOSES = ("opening", "found")
    purpose = models.CharField(max_length=16, choices=PURPOSE_CHOICES,
                               blank=True, default="")
    reference = models.CharField(
        max_length=128, blank=True, null=True,
        help_text="Free-form reference, e.g. order number, document id",
    )
    # What caused this movement, recorded rather than described.
    #
    # `reason`/`reference` are free text ("Order ship Order #241"), which
    # is fine to read and useless to join on. Shipping writes BOTH a
    # consumed OrderStockReservation and this ledger row for the same
    # meters, and with nothing linking them, code reporting where a roll
    # went had to guess which pairs were the same event — by amount, since
    # timestamps can straddle midnight. These two FKs make the pairing a
    # fact: `reservation` is set when a packing-scan hold becomes a real
    # cut, and `order` on any cut made for an order, including the
    # fallback path that consumes stock without a per-roll scan.
    #
    # SET_NULL on both: deleting an order or releasing a hold must never
    # delete the record that meters physically left the warehouse.
    order = models.ForeignKey(
        "Order",
        on_delete=models.SET_NULL,
        null=True, blank=True, db_index=True,
        related_name="stock_movements",
        help_text="The order this movement was made for, when applicable.",
    )
    reservation = models.ForeignKey(
        "OrderStockReservation",
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="stock_movements",
        help_text="The reservation this deduction realised, when applicable.",
    )
    # Who a sample went to, as a record rather than a name. `reference`
    # still carries the name as it was typed that day, but a name cannot be
    # joined on: these two are what let a client's page list every sample
    # they have been given (operating.samples.samples_sent). One of the two,
    # never both — the picker offers contacts and companies in one list.
    #
    # SET_NULL, like the order: deleting a CRM record must not delete the
    # record that the stock left.
    contact = models.ForeignKey(
        Contact,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="stock_movements",
        help_text="The contact a sample went to, when it went to a person.",
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="stock_movements",
        help_text="The company a sample went to, when it went to a company.",
    )
    # The package a sample went out in, when several were put together and
    # sent as one. A single cut made from the item's own edit box has none.
    sample_package = models.ForeignKey(
        "SamplePackage",
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="movements",
        help_text="The sample package this cut went out in, when it went in one.",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    created_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="stock_movements",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["product", "-created_at"]),
        ]

    def __str__(self):
        sign = "+" if self.movement_type == "in" else ("-" if self.movement_type == "out" else "±")
        return (f"{sign}{self.quantity} {self.product.unit_short}"
                f" · {self.product.sku or self.product.name}"
                f" · {self.created_at:%Y-%m-%d}")


class SamplePackage(models.Model):
    """Several samples put together and sent to one client in one go.

    Not an order: nothing is billed and nothing is reserved. The package is
    only what the pieces have in common — who they went to, when, and how
    they travelled. Each piece is its own stock-out off its own item
    (StockMovement.sample_package), which is where its quantity, its cost
    and its ledger entry live, so a package adds nothing to the books that
    its pieces had not already put there.

    The stock leaves when the package is made, not when it is sent: the
    cuts are taken off the rolls to put it together, and `status` only
    follows the parcel afterwards.
    """

    STATUS_CHOICES = [
        ("prepared", _("Prepared")),
        ("sent", _("Sent")),
        ("delivered", _("Delivered")),
    ]

    # One of the two, as on the pieces themselves.
    contact = models.ForeignKey(
        Contact, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="sample_packages",
    )
    company = models.ForeignKey(
        Company, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="sample_packages",
    )
    date = models.DateField(default=timezone.localdate, db_index=True)
    note = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="prepared")
    # A Carrier.code, as an order stores it.
    carrier = models.CharField(max_length=50, blank=True, default="")
    tracking_number = models.CharField(max_length=100, blank=True, default="")
    shipped_at = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="sample_packages",
    )

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        return self.number

    @property
    def number(self):
        return f"SP-{self.pk:04d}" if self.pk else "SP"

    @property
    def carrier_name(self):
        return Carrier.label_for(self.carrier)


class OrderStockReservation(models.Model):
    """A soft hold on a specific physical roll for an order, created the
    moment that roll is picked for it — by scanning a barcode into a line
    on the order create/edit form, by the packing scan, or by the retail
    flow. Packing is one entry point among three, not where holds begin:
    an order can be fully reserved and never see a packing list.

    It does NOT touch physical stock: the roll's quantity_remaining and
    the WarehouseProduct.quantity stay exactly as they are. The scanned
    meters are only *reserved* (shown as "Rezerv" on the warehouse
    pages). Physical deduction happens ONLY when the order is shipped
    (cargo info entered + "Complete order" pressed): each active
    reservation is then converted into a real StockMovement(out) that
    finally cuts the roll. Removing a reservation before shipping just
    releases the hold — nothing else to undo.

    Applies to BOTH manual and retail (Perakende) orders."""

    order = models.ForeignKey(
        Order, related_name="stock_reservations", on_delete=models.CASCADE,
    )
    order_item = models.ForeignKey(
        OrderItem, related_name="stock_reservations",
        on_delete=models.SET_NULL, null=True, blank=True,
        help_text="The order line this roll helps fulfil (best-effort).",
    )
    stock_item = models.ForeignKey(
        WarehouseProductItem, related_name="reservations",
        on_delete=models.CASCADE,
    )
    # Denormalised so the warehouse list + detail pages can roll up
    # reserved meters per product/warehouse without walking rolls.
    warehouse_product = models.ForeignKey(
        WarehouseProduct, related_name="reservations",
        on_delete=models.CASCADE,
    )
    quantity = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="How much is held for the order, in the product's unit.",
    )
    # True once the reservation has become a real stock-out at ship
    # time. Guards against double-deduction (idempotent shipping).
    consumed = models.BooleanField(default=False, db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="stock_reservations",
    )
    # Which physical package (Pack) this scanned stock item was dragged into on
    # the packing screen — non-retail orders only (retail keeps the flat
    # list). Null = not yet assigned to a package. SET_NULL on pack
    # delete so its stock items fall back to "unassigned" instead of vanishing.
    pack = models.ForeignKey(
        "Pack", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="stock_reservations",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["order", "consumed"]),
            models.Index(fields=["warehouse_product", "consumed"]),
            models.Index(fields=["stock_item", "consumed"]),
        ]

    def __str__(self):
        return (f"Reserve {self.quantity} {self.warehouse_product.unit_short}"
                f" · item #{self.stock_item_id} · order #{self.order_id}")

    @property
    def roll_meters(self):
        """What the roll held when this was taken from it: what is on it
        now, plus this take once it has been deducted. The picking list
        reads a roll the same way (picking_list.build_picking_groups)."""
        from decimal import Decimal
        roll = self.stock_item
        left = roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity
        return (left or Decimal("0")) + ((self.quantity or Decimal("0")) if self.consumed else 0)

    @property
    def was_cut(self):
        """Deducted, and less than the roll held: the roll was really cut.
        A whole roll that shipped was not."""
        return self.consumed and (self.quantity or 0) < self.roll_meters


class OrderChange(models.Model):
    """Audit row for an order — one entry per meaningful change so the
    order's original state and every later edit stay visible.

    Written automatically by signal receivers in operating/audit.py on
    every write path (create, edit screen, inline detail edits, status
    transitions, packing, API) — views don't log by hand. The acting
    user comes from a request-scoped thread-local set by
    operating.audit.CurrentUserMiddleware."""

    ACTION_CHOICES = [
        ("created", "Order created"),
        ("status", "Status changed"),
        ("item_added", "Item added"),
        ("item_removed", "Item removed"),
        ("item_updated", "Item updated"),
        ("field", "Field updated"),
    ]

    order = models.ForeignKey(
        Order, related_name="change_logs", on_delete=models.CASCADE,
    )
    action = models.CharField(max_length=16, choices=ACTION_CHOICES, db_index=True)
    # Which field changed (for action='field'/'item_updated'), e.g.
    # 'carrier', 'quantity'. NULL for created/item_added/item_removed.
    field = models.CharField(max_length=64, blank=True, null=True)
    # Human label of the order item involved (product title + SKU).
    item_label = models.CharField(max_length=255, blank=True, null=True)
    old_value = models.TextField(blank=True, null=True)
    new_value = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    created_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="order_changes",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["order", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.action} · order #{self.order_id} · {self.created_at:%Y-%m-%d %H:%M}"


class OrderCancelRequest(models.Model):
    """A cancel that waits for a book admin.

    Cancelling or deleting an order — or removing the lines that leave a
    purchase with nothing to buy — cancels the supplier purchases still on
    their way in for it. Someone who is not an admin of the order's book
    asks instead, and the order stands frozen until an admin approves (the
    change is then made, in the admin's name) or rejects it
    (operating.cancel_approval)."""

    ACTION_CHOICES = [
        ("cancel", _("Cancel the order")),
        ("delete", _("Delete the order")),
        ("remove_lines", _("Remove lines")),
    ]
    STATUS_CHOICES = [
        ("pending", _("Waiting for approval")),
        ("approved", _("Approved")),
        ("rejected", _("Rejected")),
    ]

    order = models.ForeignKey(Order, related_name="cancel_requests", on_delete=models.CASCADE)
    action = models.CharField(max_length=16, choices=ACTION_CHOICES)
    reason = models.TextField(blank=True, default="")
    # remove_lines: the OrderItem ids to remove once approved.
    item_ids = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending",
                              db_index=True)
    requested_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="order_cancel_requests",
    )
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="order_cancel_decisions",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-requested_at"]
        constraints = [
            # One open question per order at a time.
            models.UniqueConstraint(fields=["order"], condition=models.Q(status="pending"),
                                    name="one_pending_cancel_request_per_order"),
        ]

    def __str__(self):
        return f"{self.action} · order #{self.order_id} · {self.status}"


class OrderCompletionProposal(models.Model):
    """A completion that waits for a book admin.

    Completing an order cuts its stock, posts its sale and tells the
    customer, which a sales rep may not do. She proposes it instead —
    the whole order, or part of it with the rest carried to a follow-up
    order — with the cargo info and receipts it goes out with. The order
    stands frozen until an admin approves (the completion, and the split,
    are then made in the admin's name) or rejects it
    (operating.completion_proposal)."""

    KIND_CHOICES = [
        ("complete", _("Complete the order")),
        ("ship_part", _("Ship part of the order")),
    ]
    STATUS_CHOICES = [
        ("pending", _("Waiting for approval")),
        ("approved", _("Approved")),
        ("rejected", _("Rejected")),
        # Taken back by whoever sent it, to correct the order.
        ("withdrawn", _("Withdrawn")),
    ]

    order = models.ForeignKey(Order, related_name="completion_proposals", on_delete=models.CASCADE)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default="complete")
    # As typed: a carrier's code or a new name, resolved when approved.
    carrier = models.CharField(max_length=100, blank=True, default="")
    tracking_number = models.CharField(max_length=100, blank=True, default="")
    # A retail order going out without a carrier.
    without_cargo = models.BooleanField(default=False)
    # ship_part: what operating.partial_shipment.split_off is given once
    # approved — the packages going now, {line pk: quantity}, and the
    # extra lines carried to the follow-up.
    packs = models.JSONField(default=list, blank=True)
    quantities = models.JSONField(default=dict, blank=True)
    move_adjustments = models.JSONField(default=list, blank=True)
    # The receipts sent with it, stored on the order when proposed.
    receipt_ids = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending",
                              db_index=True)
    proposed_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="order_completion_proposals",
    )
    proposed_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="order_completion_decisions",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-proposed_at"]
        constraints = [
            models.UniqueConstraint(fields=["order"], condition=models.Q(status="pending"),
                                    name="one_pending_completion_proposal_per_order"),
        ]

    def __str__(self):
        return f"{self.kind} · order #{self.order_id} · {self.status}"


# A machine is a physical or virtual device that performs tasks in a workstation.
# not used yet
class Machine(models.Model):
    name = models.CharField(max_length=150, unique=True)
    # maximum revolutions per minute
    max_rpm = models.PositiveIntegerField()
    # domain is the maximum number of items that can be processed in a single run
    domain = models.DecimalField(max_digits=5, decimal_places=2)
    # A machine belongs to a workstation and can have multiple machines in a workstation.
    workstation = models.ForeignKey(
        WorkStation, on_delete=models.CASCADE, related_name="machines"
    )


# not used yet
class MachineCredential(models.Model):
    name = models.CharField(max_length=150, unique=True)
    api_key = models.CharField(max_length=64, unique=True, editable=False)
    is_active = models.BooleanField(default=True)

    def save(self, *args, **kwargs):
        if not self.api_key:
            self.api_key = secrets.token_hex(32)  # Generates a 64-character hex key
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


# Below is for packing


class Pack(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="packs")
    pack_number = models.PositiveIntegerField()
    code = models.CharField(max_length=100, blank=True, null=True)
    qr_code_url = models.URLField(max_length=500, blank=True, null=True)
    # The packed sack on the scale, packaging included — weighed when the
    # shipment needs export papers.
    gross_kg = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="The package's weight on the scale, packaging included",
    )

    class Meta:
        unique_together = ("order", "pack_number")  # prevent duplicates

    @staticmethod
    def code_for(order, pack_number):
        """PK-2026-000347-3: the order's number without its "ORD-", since
        "PK" already says what the code is, then the package's own. An
        order not yet numbered goes by its id, PK-347-3."""
        order_num = (order.order_number or str(order.pk)).removeprefix("ORD-")
        return f"PK-{order_num}-{pack_number}"

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        if not self.code:
            self.code = Pack.code_for(self.order, self.pack_number)
        super().save(*args, **kwargs)
        if is_new and not self.qr_code_url:
            try:
                import json
                import tempfile
                import segno
                from marketing.utils.bunny_storage import upload_to_bunny
                
                payload = {
                    "pack_id": self.pk,
                    "code": self.code,
                    "order_id": self.order.pk,
                    "pack_number": self.pack_number
                }
                qr = segno.make(json.dumps(payload))
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as temp_file:
                    qr.save(temp_file.name, scale=5)
                    path = f"media/orders/{self.order.pk}/packs/{self.pk}/qr_{self.pk}.png"
                    with open(temp_file.name, 'rb') as f:
                        url = upload_to_bunny(f, path)
                self.qr_code_url = url
                Pack.objects.filter(pk=self.pk).update(qr_code_url=url)
            except Exception as e:
                print(f"Error generating pack QR code: {e}")


class PackedItem(models.Model):
    pack = models.ForeignKey(Pack, on_delete=models.CASCADE, related_name="items")

    # One-to-One between PackItem and OrderItemUnit ensures that a unit can only be in one pack.
    order_item_unit = models.OneToOneField(OrderItemUnit, on_delete=models.CASCADE)

    # when we save the pack item, we need to update the status of the order item unit to be ready for shipping
    def save(self, *args, **kwargs):
        self.order_item_unit.status = STATUS_CHOICES[5][0]  # ready
        self.order_item_unit.save(update_fields=["status"])
        super().save(*args, **kwargs)


class PackedOrderItem(models.Model):
    """Modern packing model — packs at the OrderItem level rather than
    per-unit. Used by the simplified `order_packing_list` UI: every
    OrderItem can be in at most ONE Pack; assigning to a new Pack
    moves it, never duplicates."""
    pack = models.ForeignKey(Pack, on_delete=models.CASCADE, related_name="packed_order_items")
    order_item = models.OneToOneField(
        "OrderItem", on_delete=models.CASCADE, related_name="packed_assignment",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pack__pack_number", "id"]


# class RawMaterialUnit(models.Model):
#     raw_material = models.ForeignKey(
#         AssetInventoryRawMaterial, on_delete=models.RESTRICT, related_name="units")


class SellDownGoal(models.Model):
    """A decision to sell stock down: which products, how far, by when.

    The products are described, not listed — a product group, a product
    tag, or both — so the goal follows the shelves: a design that arrives
    later is in it, one that sells out drops off. Which of them to push is
    worked out on every read (operating.sell_down): the fewest designs that
    hold `focus_percent` of what is left.

    A goal belongs to books (SellDownGoalBook), each remembering what its
    stock was worth the day it joined. Readers see the books they work in
    added together, so someone in two of the goal's books sees both and a
    book outside the goal never sees it at all.
    """

    title = models.CharField(max_length=120)
    category = models.ForeignKey(
        "marketing.ProductCategory", on_delete=models.PROTECT,
        null=True, blank=True, related_name="+",
        help_text="Only products in this group (blank: every group)",
    )
    tag = models.CharField(
        max_length=100, blank=True, default="",
        help_text="Only products carrying this tag (blank: any tag)",
    )
    # How much of the starting value may still be on the shelves at the
    # deadline: 20 means "sell 80% of it".
    target_left_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("20"),
        validators=[MinValueValidator(Decimal("0"))],
    )
    # The designs to push are the fewest that hold this share of what is
    # left — the Pareto cut.
    focus_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("80"),
        validators=[MinValueValidator(Decimal("1"))],
    )
    start_date = models.DateField(default=timezone.localdate)
    deadline = models.DateField()
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )

    class Meta:
        ordering = ["deadline", "id"]

    def __str__(self):
        return self.title


class SellDownGoalBook(models.Model):
    """One book's part in a goal, and what its stock was worth then —
    in the book's base currency, as the balance sheet counts it."""

    goal = models.ForeignKey(SellDownGoal, on_delete=models.CASCADE, related_name="book_parts")
    book = models.ForeignKey("accounting.Book", on_delete=models.CASCADE, related_name="+")
    start_value = models.DecimalField(max_digits=16, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["goal", "book"], name="sell_down_goal_book_once"),
        ]

