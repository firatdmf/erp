"""The invoice as a printout, and nothing else.

An invoice here is a mirror: a sales order or a purchase, laid out as an
invoice for printing and for Excel. It is built on the fly from the
record it mirrors every time it is asked for, so it can never disagree
with that record — there is no invoice row to issue, sync or cancel.

The money never lives here. A sale's receivable is the order's own
current-account movement; a purchase's debt is posted by the purchase.

build_order_doc(order)       → the sales invoice of an order
build_purchase_doc(purchase) → the purchase invoice of a PO / receipt
build_credit_note_doc(mv)    → the credit note of a credit on an account
All three return an InvoiceDoc, which invoice_document.html and
invoice_excel.build_invoice_workbook render.
"""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from erp.branding import brand


@dataclass
class Party:
    name: str = ""
    address: str = ""
    city: str = ""
    country: str = ""
    phone: str = ""
    fax: str = ""
    email: str = ""
    tax_office: str = ""
    tax_number: str = ""
    account_id: int | None = None


@dataclass
class Line:
    sku: str
    group: str
    description: str
    quantity: Decimal
    unit: str
    unit_price: Decimal
    total: Decimal
    rolls: list = field(default_factory=list)   # [{"barcode", "quantity"}]


@dataclass
class Adjustment:
    """A non-product line: delivery, packing, a discount. Positive adds
    to the total, negative takes off — see operating.OrderAdjustment."""
    label: str
    amount: Decimal

    @property
    def is_credit(self):
        return self.amount < 0

    @property
    def magnitude(self):
        """The amount without its sign, so a printout can render a
        discount as “−€240.00” rather than “€-240.00”."""
        return abs(self.amount)


@dataclass
class InvoiceDoc:
    kind: str                  # "sales" | "purchase" | "credit"
    number: str                # the order / PO number — invoices have none of their own
                               # (a credit note: see credit_note_number)
    date: date | None
    currency_code: str
    currency_symbol: str
    issuer: Party
    party: Party               # the customer (sales) or the supplier (purchase)
    lines: list
    notes: str = ""
    book: object = None
    adjustments: list = field(default_factory=list)
    against: str = ""          # a credit note: the invoice it is against (its reference)
    against_order: str = ""    # a credit note: the order it is against

    @property
    def subtotal(self):
        """The goods alone, before delivery or any discount."""
        return sum((l.total for l in self.lines), Decimal("0.00"))

    @property
    def adjustments_total(self):
        return sum((a.amount for a in self.adjustments), Decimal("0.00"))

    @property
    def total(self):
        """What is to be paid: the goods, plus whatever the deal added or
        took off. Never negative — see Order._floor_at_zero."""
        total = self.subtotal + self.adjustments_total
        return total if total > 0 else Decimal("0.00")

    @property
    def filename(self):
        """Without an extension — the PDF and the .xlsx add their own.
        The customer's name (a purchase's: the supplier's) in front."""
        from erp.download_names import client_filename
        stem = "credit-note" if self.kind == "credit" else "invoice"
        return client_filename(self.party.name,
                               f"{stem}-{self.number}".replace("/", "-"))


def _s(name):
    return brand(name)


def _issuer(book):
    """Who the document is from: the name the book signs with — the same
    precedence Invoice.issuer_display_name uses — and the book's address
    (the brand profile's when the book has none), a line each."""
    from accounting.services_accounts import brand_name_for, house_address_lines
    name = brand_name_for(book)
    return Party(
        name=name,
        address="\n".join(house_address_lines(book)), phone=_s("BRAND_PHONE"), fax=_s("BRAND_FAX"),
        email=_s("BRAND_EMAIL"), tax_office=_s("BRAND_TAX_OFFICE"),
        tax_number=_s("BRAND_TAX_NUMBER"),
    )


def _account_party(acc):
    """The account's party, its address and how to reach it read from the
    CRM record it stands for: that is where they are kept up to date. An
    account with no record prints its name and tax details only."""
    from operating.cities import address_lines
    record = acc.crm_link
    first = lambda values: (values or [""])[0]
    return Party(
        name=acc.name or "",
        # Street lines and the town line; the country prints on its own.
        address="\n".join(address_lines(record, with_country=False)) if record else "",
        country=(record.country or "") if record else "",
        phone=first(record.phone) if record else "",
        email=first(record.email) if record else "",
        tax_office=acc.tax_office or "",
        tax_number=acc.tax_number or "",
        account_id=acc.pk,
    )


def _order_party(order):
    """An order without an account (a guest or web sale) still names its
    buyer: the delivery details it was placed with."""
    first = (getattr(order, "guest_first_name", "") or "").strip()
    last = (getattr(order, "guest_last_name", "") or "").strip()
    name = f"{first} {last}".strip() or str(order.get_client())
    return Party(
        name=name,
        address=order.billing_address or order.delivery_address or "",
        city=order.delivery_city or "",
        country=order.delivery_country or "",
        phone=order.delivery_phone or getattr(order, "guest_phone", "") or "",
        email=getattr(order, "guest_email", "") or "",
    )


def _money(v):
    return (v or Decimal("0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def build_order_doc(order):
    from .services_accounts import _invoice_line_desc, _resolve_currency

    acc = order.current_account
    book = acc.book if acc else None
    # The order's own currency, which IS what its prices are in. Reading
    # the account's default instead was right only by luck: an order is
    # priced once, and an account whose currency changed afterwards would
    # have restated every invoice ever raised against it.
    currency = _resolve_currency(order) or (acc.default_currency if acc else None)

    # Billed quantities, not raw ones — the same numbers the account and
    # the order screen state (Order.get_billable_line_quantities).
    qty_map = order.get_billable_line_quantities()
    items = (order.items
             .select_related("product", "product__category", "product_variant")
             .prefetch_related("stock_reservations__stock_item")
             .order_by("pk"))
    lines = []
    for it in items:
        qty = qty_map.get(it.pk, it.quantity or Decimal("0"))
        if not qty or qty <= 0:
            continue
        price = it.price or Decimal("0")
        variant = it.product_variant
        product = it.product
        lines.append(Line(
            sku=(variant.variant_sku if variant else "") or (product.sku if product else "") or "",
            group=(product.category.label if product and product.category_id else ""),
            description=_invoice_line_desc(it),
            quantity=qty,
            unit="m",
            unit_price=price,
            total=_money(price * qty),
            rolls=[{"barcode": r.stock_item.barcode, "quantity": r.quantity}
                   for r in it.stock_reservations.all() if r.consumed and r.stock_item_id],
        ))

    return InvoiceDoc(
        kind="sales",
        number=order.order_number or str(order.pk),
        date=order.order_date or (order.created_at.date() if order.created_at else None),
        currency_code=getattr(currency, "code", "") or "",
        currency_symbol=getattr(currency, "symbol", "") or "",
        issuer=_issuer(book),
        party=_account_party(acc) if acc else _order_party(order),
        lines=lines,
        notes=order.notes or "",
        book=book,
        adjustments=[Adjustment(label=a.label, amount=_money(a.amount))
                     for a in order.adjustments.all()],
    )


def build_purchase_doc(purchase):
    """`purchase` is the purchase record (stored as Invoice type=purchase)."""
    items = (purchase.items
             .select_related("product", "product__category", "variant")
             .prefetch_related("warehouse_stock_items")
             .order_by("line_no"))
    lines = [
        Line(
            sku=(it.variant.variant_sku if it.variant_id else "")
                or (it.product.sku if it.product_id else "") or "",
            group=(it.product.category.label
                   if it.product_id and it.product.category_id else ""),
            description=it.description or "",
            quantity=it.quantity or Decimal("0"),
            unit=it.unit or "",
            unit_price=it.unit_price or Decimal("0"),
            total=_money(it.total),
            rolls=[{"barcode": r.barcode, "quantity": r.quantity}
                   for r in it.warehouse_stock_items.all()],
        )
        for it in items
    ]
    return InvoiceDoc(
        kind="purchase",
        number=purchase.display_number,
        date=purchase.date,
        currency_code=purchase.currency.code if purchase.currency_id else "",
        currency_symbol=purchase.currency.symbol if purchase.currency_id else "",
        issuer=_issuer(purchase.book),
        party=_account_party(purchase.current_account),
        lines=lines,
        notes=purchase.notes or "",
        book=purchase.book,
    )


def credit_note_number(mv):
    """CRN and the order's number, as a package's code is built from it
    (operating.Pack.code_for): CRN-2026-000005 for the first credit on
    ORD-2026-000005, CRN-2026-000005-2 for the next. A credit against no
    order goes by the movement's id, CRN-2393. No series of its own to
    keep unbroken, as an invoice borrows its order's number."""
    order = mv.credit_order
    if order is None:
        return f"CRN-{mv.pk}"
    base = "CRN-" + (order.order_number or str(order.pk)).removeprefix("ORD-")
    position = sum(1 for other in _credits_against(order) if other.pk <= mv.pk)
    return base if position <= 1 else f"{base}-{position}"


def _credits_against(order):
    """Every credit-note row on this order, oldest first — named on the row
    or posted by the order. Void ones count too, so a cancelled credit does
    not hand its number to the next."""
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Q
    from .models_accounts import CurrentAccountMovement
    from .services_posting import CONTRA_BY_TYPE

    sale_types = [t for t, code in CONTRA_BY_TYPE.items() if code == "4000"]
    ct = ContentType.objects.get_for_model(order.__class__)
    return (CurrentAccountMovement.objects
            .filter(Q(order=order) | Q(source_type=ct, source_id=order.pk),
                    movement_type__in=sale_types, amount__lt=0)
            .order_by("pk"))


def build_credit_note_doc(mv):
    """`mv` is a credit on a current account that takes back a sale — see
    CurrentAccountMovement.is_credit_note. The movement carries everything:
    the amount and currency credited, the reason (its description), the
    order it is against and the invoice (its reference) — both stated when
    both are there."""
    acc = mv.current_account
    amount = _money(abs(mv.amount))
    reason = (mv.description or "").strip() or mv.type_label
    return InvoiceDoc(
        kind="credit",
        number=credit_note_number(mv),
        date=mv.date,
        currency_code=mv.currency.code if mv.currency_id else "",
        currency_symbol=mv.currency.symbol if mv.currency_id else "",
        issuer=_issuer(mv.book),
        party=_account_party(acc),
        lines=[Line(sku="", group="", description=reason, quantity=Decimal("1"),
                    unit="", unit_price=amount, total=amount)],
        book=mv.book,
        against=(mv.reference or "").strip(),
        against_order=getattr(mv.credit_order, "order_number", "") or "",
    )
