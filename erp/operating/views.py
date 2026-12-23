import traceback
from uuid import uuid4
from django.shortcuts import get_object_or_404, render, redirect
from django.http import JsonResponse
from django.views import View
from django.contrib import messages
from .models import (
    Order,
    OrderItemUnit,
    Pack,
    PackedItem,
    RawMaterialGood,
    RawMaterialGoodReceipt,
    RawMaterialGoodItem,
)
from .forms import (
    OrderForm,
    OrderItemUnitForm,
    RawMaterialGoodReceiptForm,
    RawMaterialGoodItemForm,
)
from django.views.generic.edit import CreateView, UpdateView
from django.views.generic.detail import DetailView
from django.views.generic import ListView, RedirectView
from django.db import transaction
from django.forms import ValidationError, formset_factory
from django.views.decorators.http import require_POST

# from accounting.models import Book, CurrencyCategory, AssetAccountsReceivable, Invoice


# segno is for making qr codes, and it is cleaner and more efficient than qrcode.
import segno

import tempfile

# make the qr codes jso


from django.contrib.auth.mixins import LoginRequiredMixin
from django.utils.html import escape
from .models import (
    OrderAdjustment,
    OrderItem,
    OrderStockReservation,
)  # if it's not already in __init__.py
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.contrib import messages
from django.urls import reverse, reverse_lazy
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse
import json
import re
from .utils import get_machine_from_api_key
from .weights import net_kg
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt

# to filter products by multiple fields
from django.db.models import Q
from django.db import models


from marketing.models import Product, ProductVariant
from marketing import units
from django.utils.translation import gettext as _gettext, ngettext, pgettext
from erp.storefront import answers_in_storefront_language


from crm.models import Contact, Company


# functions are here:
def generate_machine_qr_for_order(order):
    # Imported here, not at module scope: a name bound at import time is
    # the one thing mock.patch on the source module cannot replace, and
    # every test that thought it had stubbed this upload was quietly
    # posting QR codes to the live CDN instead.
    from marketing.utils.bunny_storage import upload_to_bunny

    payload = {"order_id": order.pk, "action": "update_status"}

    qr = segno.make(json.dumps(payload))  # Convert dict to JSON string

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as temp_file:
        qr.save(temp_file.name, scale=5)
        path = f"media/orders/{order.pk}/qr_order_{order.pk}.png"
        with open(temp_file.name, 'rb') as f:
            url = upload_to_bunny(f, path)

    order.qr_code_url = url
    order.save(update_fields=["qr_code_url"])


def carrier_choices_for(order):
    """The carriers to offer on an order's page: every active one, plus
    the one the order already has if that has since been switched off —
    a <select> drops a value it has no option for, and the next save
    would quietly clear it."""
    from .models import Carrier

    choices = Carrier.choices()
    if order.carrier and order.carrier not in {code for code, _ in choices}:
        choices.append((order.carrier, order.get_carrier_display()))
    return choices


def save_cargo_receipts(order, files, user=None):
    """Upload the cargo receipt photos / PDFs picked on the order page.

    Returns (saved, rejected): the receipts stored, and the names of the
    files that were not — the wrong kind of file, too big, or refused by
    the CDN. One bad file never costs the others, and never the status
    change they rode in with: the order has shipped either way.
    """
    import os
    import uuid
    from marketing.utils.bunny_storage import upload_to_bunny
    from .models import OrderCargoReceipt

    by_ext = {ext: ct for ct, ext in OrderCargoReceipt.ALLOWED_TYPES.items()}
    by_ext["jpeg"] = "image/jpeg"
    saved, rejected = [], []
    for f in files:
        name = os.path.basename(f.name or "")
        ext = os.path.splitext(name)[1].lstrip(".").lower()
        # The browser's type first; a phone that sends octet-stream still
        # says what it is in the extension.
        ctype = (f.content_type or "").lower()
        if ctype not in OrderCargoReceipt.ALLOWED_TYPES:
            ctype = by_ext.get(ext, "")
        if not ctype or f.size > OrderCargoReceipt.MAX_BYTES:
            rejected.append(name)
            continue
        # A photo is stored as a DOCUMENT JPEG (erp.image_optimizer): small
        # enough to mail, and HEIC turned into something every browser and
        # mail client opens. A heavy PDF has the photos inside it treated
        # the same way (erp.pdf_optimizer). Anything neither can read goes
        # up as it came.
        if ctype.startswith("image/") or ctype == "application/pdf":
            from erp.image_optimizer import DOCUMENT, OptimizedImage, optimize_image
            from erp.pdf_optimizer import OptimizedPdf, optimize_pdf
            optimize = optimize_pdf if ctype == "application/pdf" else optimize_image
            smaller = optimize(f, DOCUMENT)
            if isinstance(smaller, (OptimizedImage, OptimizedPdf)):
                f, ctype, name = smaller, smaller.content_type, smaller.name
        path = (f"Operating/orders/{order.pk}/cargo/"
                f"{uuid.uuid4().hex}.{OrderCargoReceipt.ALLOWED_TYPES[ctype]}")
        try:
            # The name is a fresh uuid: nothing cached under it to purge.
            url = upload_to_bunny(f, path, content_type=ctype, purge=False)
        except Exception:
            rejected.append(name)
            continue
        saved.append(OrderCargoReceipt.objects.create(
            order=order, file_url=url, file_name=name[:255], content_type=ctype,
            created_by=user if user and user.is_authenticated else None,
        ))
    return saved, rejected


def discard_cargo_receipts(receipts):
    """Take back receipts stored for a status change that was then
    refused — the row and, as far as the CDN allows, the file."""
    from marketing.utils.bunny_storage import delete_from_bunny

    for r in receipts:
        try:
            delete_from_bunny(r.file_url)
        except Exception:
            pass  # an orphaned CDN file is harmless; the row is what the page shows
        r.delete()


def generate_qr_for_order_item_unit(order_item_unit, status="scheduled"):
    # Local import for the same reason as generate_machine_qr_for_order.
    from marketing.utils.bunny_storage import upload_to_bunny

    order_id = order_item_unit.order_item.order.pk
    order_item_id = order_item_unit.order_item.pk
    order_item_unit_id = order_item_unit.pk
    payload = {
        "order_id": order_id,
        "order_item_id": order_item_id,
        "order_item_unit_id": order_item_unit_id,
        "status": status,
    }

    # this is how you make the qr with json data
    qr = segno.make(json.dumps(payload))

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as temp_file:
        qr.save(temp_file.name, scale=5)
        path = f"media/orders/{order_id}/items/{order_item_id}/units/{order_item_unit_id}/qr_{order_item_unit.pk}_{status}.png"
        with open(temp_file.name, 'rb') as f:
            url = upload_to_bunny(f, path)

    return url


# Create your views here.


class index(View):
    def get(self, request):
        context = {"message": "Hello from Operating index!"}
        # response = HttpResponse()
        # response.write("<h1>Hello</h1>")
        # return response
        return render(request, "operating/index.html", context)


def _variant_attribute_values(variant):
    """A variant's attribute value rows, always in the same order.

    The values are a plain many-to-many with no ordering of its own, so
    the database was free to hand them back in whatever order it liked —
    one line read "cactus_green / 160 x 200 cm" and the next
    "100 x 200 cm / cappuccino", for the same two attributes. Sorting by
    the ATTRIBUTE's name (`color` before `size`) fixes the column in
    place, so a reader scanning down a table compares like with like.

    The rows come back rather than the bare strings: what a value reads
    like depends on which attribute it belongs to (see
    attributes.display_value), and only the row still knows that.
    """
    if variant is None:
        return []
    values = [av for av in variant.product_variant_attribute_values.all()
              if (av.product_variant_attribute_value or "").strip()]
    values.sort(key=lambda av: ((av.product_variant_attribute.name or "").lower(),
                                av.product_variant_attribute_value))
    return values


def _stock_taken_label(reservations):
    """What was taken off the shelf for an order, in each product's own
    terms: "3 rolls · 40 m" for cloth, "2 pcs" for goods sold by count —
    whose stock entries are batches of alike pieces, not worth counting —
    and both, joined, where an order holds both kinds."""
    from decimal import Decimal
    from django.template.defaultfilters import floatformat
    groups = {}
    for r in reservations:
        wp = r.warehouse_product
        unit = wp.unit if wp is not None else units.DEFAULT_UNIT
        pack = wp.pack_type if wp is not None else units.DEFAULT_PACK
        tracking = wp.tracking if wp is not None else units.DEFAULT_TRACKING
        groups.setdefault((unit, pack, tracking), []).append(r)
    parts = []
    for (unit, pack, tracking), rs in groups.items():
        amount = sum((r.quantity or Decimal("0") for r in rs), Decimal("0"))
        said = f"{floatformat(amount, '-2g')} {units.unit_short(unit)}"
        if units.by_variant(tracking) or not units.counts_packs(pack):
            parts.append(said)
        else:
            parts.append(f"{len(rs)} {units.pack_noun(pack, len(rs))} · {said}")
    return " · ".join(parts)


def _order_item_variant_lines(it, language=None):
    """The variant of an order line, as the pieces it is made of — one
    warehouse product name, or one entry per attribute value. The order
    page prints each on its own line, which is the only way a value that
    is itself a phrase ("160 x 200 cm") stays readable in a narrow
    column; callers wanting a single string join them.

    Attribute values are spelled for a reader ("Cactus green", "250 cm"),
    in `language` (the reader's when not given), rather than as stored.
    A warehouse product's name is NOT: it is a name someone typed
    ("2086 GÜMÜŞ ABEYA"), not a slug to tidy up, nor one to translate.
    """
    from marketing.attributes import display_value
    v = it.product_variant
    if v is None:
        return []
    wps = list(v.warehouse_products.all())
    if wps and (wps[0].name or "").strip():
        label = wps[0].name.strip()
        title = (getattr(it.product, "title", "") or "").strip()
        if title and label.lower().startswith(title.lower()):
            label = label[len(title):].strip(" -·/") or label
        return [label]
    return [display_value(av.product_variant_attribute.name,
                          av.product_variant_attribute_value, language)
            for av in _variant_attribute_values(v)]


def _order_item_description(it):
    """An order line's Description, as the warehouse list shows a row:
    the name typed on its warehouse row — or, with none, the variant's
    values as the catalog holds them, in English — and under it the
    values in the reader's language, when they read differently."""
    from marketing.attributes import display_value
    v = it.product_variant
    if v is None:
        return [], []
    worded = [display_value(av.product_variant_attribute.name,
                            av.product_variant_attribute_value)
              for av in _variant_attribute_values(v)]
    described = _order_item_variant_lines(it, language="en")
    return described, ([] if worded == described else worded)


def _order_item_variant_label(it):
    """Human-readable label for an order line's variant. Auto-minted
    variant SKUs (KZL000344, MRK0011, …) mean nothing to staff — the
    warehouse product's own name ("2086 GÜMÜŞ ABEYA") is what they
    recognize, so prefer it (minus the redundant base title), then the
    variant's attribute values, then None (caller falls back to SKU)."""
    lines = _order_item_variant_lines(it)
    return " / ".join(lines) if lines else None


def _order_profit_snapshot(order, user):
    """Order-level cost + profit numbers for the totals widget. Shared by
    OrderDetail.post and the pack-reserve endpoints so any change that
    shifts billed value can refresh the UI without a reload.

    None for anyone without the view_profit grant, whose page draws no
    cost or profit to refresh: what the order cost us is the margin.
    Taking the user here, rather than at each call site, is what keeps a
    new endpoint from forgetting."""
    from erp.roles import may_see_profit
    if not may_see_profit(user):
        return None
    try:
        # A split order's page shows every half's cost and profit together.
        from .split_orders import profit_figures
        f = profit_figures(order, getattr(user, "member", None),
                           admin=getattr(user, "is_superuser", False))
        return {"total_cost": float(f["cost"]), "gross_profit": float(f["profit"]),
                "margin": float(f["margin"]) if f["margin"] is not None else None}
    except Exception:
        return None


def _order_current_account_snapshot(order):
    """Small JSON-able dict with the current current account balance so the client can
    refresh the sidebar without a page reload.

    Deliberately fetches a fresh CurrentAccount + CurrentAccountMovement from the DB —
    the signal handler updates movement.amount and re-aggregates
    cached_balance via .update(), which does NOT touch any in-memory
    instance; a direct read is the only way to see the new value."""
    if not order.current_account_id:
        return None
    try:
        from accounting.models import CurrentAccount, CurrentAccountMovement
        from django.contrib.contenttypes.models import ContentType
        current_account = CurrentAccount.objects.get(pk=order.current_account_id)
        ct = ContentType.objects.get_for_model(order.__class__)
        # The latest sale — an order shipped twice has two.
        mv = CurrentAccountMovement.objects.filter(
            source_type=ct, source_id=order.pk, movement_type="order_sale",
        ).order_by("-pk").first()
        mv_amount = float(mv.amount) if mv else None
        mv_symbol = (mv.currency.symbol if (mv and mv.currency_id) else "") or ""
        bal = float(current_account.cached_balance or 0)
        if bal > 0: color = "#B45309"
        elif bal < 0: color = "#147F74"
        else: color = "#374151"
        return {
            "balance": bal,
            "absolute_balance": abs(bal),
            "balance_label": current_account.balance_label,
            "currency_symbol": current_account.display_currency_symbol or "",
            "color": color,
            "mv_amount": mv_amount,
            "mv_symbol": mv_symbol,
        }
    except Exception:
        return None


def attach_line_purchases(items, purchases):
    """Give each line the supplier purchases that bring it in — the ones
    whose plans list its SKU — and, until their goods arrive, the rolls
    they say are coming: it.purchases, it.expected_rolls (barcode if the
    roll has one yet, quantity, the depot it comes into, the purchase
    bringing it), it.expected_label ("3 rolls · 150 m") and
    it.line_purchases, the purchases not already named on a coming roll."""
    from django.template.defaultfilters import floatformat
    from .order_purchases import plan_expected_rolls, plan_variant_skus

    purchase_skus = [(p, plan_variant_skus(p.intake_plan)) for p in purchases]
    for it in items:
        sku = (getattr(it.product_variant, "variant_sku", "") or "").lower()
        it.purchases = [p for p, skus in purchase_skus if sku and sku in skus]
        unit = units.unit_short(getattr(it.product, "unit", None) or units.DEFAULT_UNIT)
        it.expected_rolls = [{"barcode": code, "qty": q, "unit": unit,
                              "warehouse": p.intake_warehouse, "purchase": p}
                             for p in it.purchases if p.status == "ordered"
                             for code, q in plan_expected_rolls(p.intake_plan, sku)]
        it.expected_label = ""
        if it.expected_rolls:
            pack = getattr(it.product, "pack_type", None) or units.DEFAULT_PACK
            n = len(it.expected_rolls)
            it.expected_label = (
                f"{n} {units.pack_noun(pack, n)} · "
                f"{floatformat(sum(e['qty'] for e in it.expected_rolls), '-2g')} "
                f"{it.expected_rolls[0]['unit']}")
        # A purchase still on its way is named on each roll it brings;
        # the line names the rest — those whose goods are in.
        named = {e["purchase"].pk for e in it.expected_rolls}
        it.line_purchases = [p for p in it.purchases if p.pk not in named]


class OrderDetail(DetailView):
    model = Order
    template_name = "operating/order_detail.html"
    context_object_name = "order"

    def _supplier_purchases(self):
        """Purchases bought for this order, each with how much of what it
        brought in this order still holds (order_purchases.rolls_brought_in:
        our own items back from work done on it count too)."""
        from decimal import Decimal
        from django.db.models import Sum
        from .models import OrderStockReservation
        from .order_purchases import rolls_brought_in
        purchases = list(
            self.object.supplier_purchases
            .exclude(status="cancelled")
            .select_related("current_account", "intake_warehouse")
            .order_by("-date", "-pk")
        )
        brought = rolls_brought_in(p.pk for p in purchases)
        held = dict(OrderStockReservation.objects
                    .filter(order=self.object,
                            stock_item_id__in=set().union(*brought.values()))
                    .values("stock_item_id")
                    .annotate(q=Sum("quantity"))
                    .values_list("stock_item_id", "q"))
        for p in purchases:
            p.held_quantity = sum((held.get(i, Decimal(0)) for i in brought.get(p.pk, ())),
                                  Decimal(0))
        return purchases

    def get_queryset(self):
        # Prefetch items + their product/variant so gross_profit() can
        # read costs without extra queries (the template also iterates
        # items for the line breakdown). The variant's warehouse products
        # + attribute values feed the human-readable variant label.
        from .split_orders import page_line_prefetches
        return Order.objects.select_related(
            "contact", "company", "web_client", "current_account",
        ).prefetch_related(
            *page_line_prefetches(),
            # Delivery, discounts: read by the totals block and by every
            # money method on the page.
            "adjustments",
        )

    def get_context_data(self, **kwargs):
        from accounting.services_accounts import brand_name_for
        from .split_orders import page_halves, lend_cargo_info
        # A split order has one status section: cargo info saved before
        # its halves moved together may sit on one half only.
        halves = page_halves(self.object)
        lend_cargo_info(self.object, halves)
        ctx = super().get_context_data(**kwargs)
        ctx["cargo_receipts"] = self.object.shipment_receipts()
        # What the print-header box hints at when it is left blank — the
        # book's brand name, i.e. what the documents will actually say.
        ctx["brand_line"] = brand_name_for()
        # Billing follows the ORDERED quantity, so a line nobody scanned
        # still charges in full — correct, but worth saying out loud.
        # Surfaces as a warning on the totals block; it changes no money.
        short_amount, short_rows = self.object.scan_shortfall()
        ctx["scan_shortfall"] = short_amount
        ctx["scan_shortfall_rows"] = short_rows
        ctx["supplier_purchases"] = self._supplier_purchases()
        # Goods bought for the order and not received yet hold completion
        # back — the Complete button says so and names the purchases.
        ctx["billing_waits_for"] = (
            [p for p in ctx["supplier_purchases"] if p.status == "ordered"]
            if self.object.billing_waits_for_goods() else [])
        # An open order is not a sale yet: its account is charged when it
        # completes (post_order_movement). Said on the account card, or the
        # balance beside it looks like it forgot the order.
        from .order_purchases import order_is_open, packing_state
        ctx["billed_on_completion"] = (bool(self.object.current_account_id)
                                       and order_is_open(self.object))
        # Cancelling an order that has purchases behind it reaches past the
        # order — the cancel dialog says how far packing has got first.
        ctx["packing"] = packing_state(self.object) if ctx["supplier_purchases"] else None
        # Cancelling it would cancel purchases still on their way in: a
        # book admin decides, and an open request freezes the order.
        from . import cancel_approval
        ctx["cancel_request"] = cancel_approval.pending_request(self.object)
        ctx["can_decide_cancel"] = cancel_approval.is_book_admin(self.request.user, self.object)
        # The day it was completed is a book admin's to correct.
        from .completion_date import can_change
        ctx["can_change_completed_date"] = can_change(self.request.user, self.object)
        ctx["cancel_needs_approval"] = (
            ctx["cancel_request"] is None
            and cancel_approval.needs_approval(self.request.user, self.object))
        # Money taken at the counter for this retail order goes back when
        # it is cancelled (operating.counter); the dialog says how much
        # and from where.
        ctx["cancel_give_back"] = None
        if self.object.is_retail_order and self.object.payment_links.exists():
            from .counter import counter_cash_account
            taken = self.object.counter_takings()
            source = counter_cash_account(self.object) if taken > 0 else None
            if source is not None:
                ctx["cancel_give_back"] = {"amount": taken, "box": source.cash_account.label}
        # A sales rep's Complete order is a proposal a book admin decides
        # (operating.completion_proposal); one waiting freezes the order too.
        from . import completion_proposal
        ctx.update(completion_proposal.page_context(
            self.object, self.request.user, ctx["cancel_request"]))
        # "Attach a purchase" opens a new purchase draft bought for this
        # order — while it is open, has an account (whose book the purchase
        # lands in), and isn't frozen by a cancel request or a proposal.
        ctx["can_link_purchase"] = (ctx["billed_on_completion"]
                                    and not ctx["frozen"])
        # Each purchase row's Detach takes it off this order — the purchase
        # itself stays. Only while the order is open and not frozen by a
        # cancel request or a proposal, with what it does to the order said first.
        from .order_purchases import order_is_open, purchase_cancel_warning
        ctx["can_detach_purchases"] = (order_is_open(self.object)
                                       and not ctx["frozen"])
        if ctx["can_detach_purchases"]:
            for p in ctx["supplier_purchases"]:
                p.detach_warning = purchase_cancel_warning(p, detaching=True)
        # Each line names the supplier purchases that bring it in — the
        # ones whose plans list its SKU — so which lines are bought for
        # the order, and from where, reads off the line itself. Until its
        # goods arrive, a purchase's plan also says what rolls are coming:
        # "3 rolls · 150 m expected" rather than a bare "no rolls".
        attach_line_purchases(self.object.items.all(), ctx["supplier_purchases"])
        # Attach available-stock metadata to each item so the template
        # can show "Stok: N" next to the qty input and compute the max
        # the user can bump it to (current qty + remaining stock).
        for it in self.object.items.all():
            if it.product_variant_id and it.product_variant:
                stock = it.product_variant.live_quantity
            elif it.product_id and it.product:
                stock = it.product.live_quantity
            else:
                stock = None
            it.available_stock = stock
            it.allow_oversell = bool(getattr(it.product, "selling_while_out_of_stock", False))
            try:
                cur = float(it.quantity or 0)
                avail = float(stock) if stock is not None else None
                it.max_qty = (cur + avail) if avail is not None else None
            except (TypeError, ValueError):
                it.max_qty = None
        # Alphabetical sort by product title (case-insensitive), with a
        # stable fallback to variant SKU then primary key so identical
        # titles keep a deterministic order.
        ctx["order_items_sorted"] = sorted(
            list(self.object.items.all()),
            key=lambda i: (
                (getattr(i.product, "title", "") or "").casefold(),
                (getattr(i.product_variant, "variant_sku", "") or ""),
                i.pk,
            ),
        )
        current_account = self.object.current_account
        if current_account:
            # Last 5 ledger movements for the sidebar widget — cheap
            # query thanks to the (current account, -date) composite index.
            ctx["current_account_recent_movements"] = list(
                current_account.movements.select_related("currency").order_by("-date", "-id")[:5]
            )


        # Status flow widget on the detail page — 3 ordered primary
        # stages (Açık → Paketleniyor → Gönderildi) with an "active up
        # to" highlight. We compare against ORDER_PRIMARY_STAGES so the
        # bar still reads correctly even if the status is a legacy
        # value (e.g. "delivered" — that comes after "shipped", so all
        # stages are highlighted).
        from .models import ORDER_PRIMARY_STAGES, ORDER_STATUS_CHOICES, CARRIER_CHOICES
        primary = list(ORDER_PRIMARY_STAGES)
        current = self.object.status or "pending"
        # Position the bar fills up to. Statuses past "shipped"
        # (in_transit / delivered / …) all count as 'shipped reached'.
        if current in primary:
            active_idx = primary.index(current)
        elif current in {"in_transit", "out_for_delivery", "delivered"}:
            active_idx = len(primary) - 1   # shipped + later → fill all
        elif current in {"cancelled", "returned"}:
            active_idx = -1                  # nothing filled
        else:
            active_idx = 0                   # legacy pre-ship (confirmed/preparing) → Açık

        ctx["status_stages"] = [
            {"key": k, "label": dict(ORDER_STATUS_CHOICES).get(k, k), "filled": i <= active_idx}
            for i, k in enumerate(primary)
        ]
        ctx["status_choices"]  = ORDER_STATUS_CHOICES
        ctx["carrier_choices"] = carrier_choices_for(self.object)
        ctx["carrier_label"] = dict(ctx["carrier_choices"]).get(self.object.carrier, "")
        ctx["is_terminal"] = current in {"cancelled", "returned"}
        ctx["shipped"] = current in _SHIPPED_CLASS
        # Cargo info reads as sent once the order is done; the page unlocks it on request.
        ctx["cargo_locked"] = ctx["shipped"] or ctx["is_terminal"]

        # ── Packing data (the pack screen folded into this page) ──
        # ONE reservations query; everything else is grouped in Python.
        # Consumed reservations stay visible (read-only history on a
        # shipped order), matching the old pack screen.
        reservations = list(
            self.object.stock_reservations
            .select_related("stock_item", "warehouse_product",
                            "warehouse_product__warehouse", "pack",
                            "warehouse_product__catalog_variant__product")
            .order_by("-created_at")
        )
        by_item = {}
        for r in reservations:
            if r.order_item_id:
                by_item.setdefault(r.order_item_id, []).append(r)
        items_sorted = ctx["order_items_sorted"]
        tracked_map = self.object.classify_items_by_tracking(items_sorted)
        from decimal import Decimal as _D
        for it in items_sorted:
            it.is_tracked = bool(tracked_map.get(it.pk, False))
            it.item_reservations = by_item.get(it.pk, [])
            it.scanned_meters = sum((r.quantity or _D("0") for r in it.item_reservations), _D("0"))
            it.scanned_count = len(it.item_reservations)
            it.scanned_label = _stock_taken_label(it.item_reservations)
            it.sold_by_count = units.by_variant(getattr(it.product, "tracking", None))
            it.variant_lines = _order_item_variant_lines(it)
            it.description_lines, it.description_worded = _order_item_description(it)
        # Every item-less reservation, pack or no pack — in this layout
        # nothing else renders them, so filtering pack'd ones out (as the
        # pack screen does) would make them invisible here.
        ctx["unassigned_reservations"] = [r for r in reservations if not r.order_item_id]
        ctx["total_scanned_meters"] = sum((r.quantity or _D("0") for r in reservations), _D("0"))
        ctx["total_scanned_count"] = len(reservations)
        all_taken = list(reservations)
        ctx["reservation_count"] = sum(1 for r in reservations if not r.consumed)
        ctx["has_cargo_info"] = bool((self.object.carrier or "").strip() and (self.object.tracking_number or "").strip())
        # Change history preview (full page at order_changes).
        # The order's purchases' history reads alongside its own.
        purchase_changes = _purchase_changes_for_order(self.object, self.request.user)
        ctx["order_changes_preview"] = _newest_first(_decorate_order_changes(list(
            self.object.change_logs.select_related("created_by")[:8]
        ), self.object), purchase_changes)[:8]
        ctx["order_changes_count"] = self.object.change_logs.count() + len(purchase_changes)

        # An order split across books is one order on this page: its name
        # lists every half, and the other halves' lines and totals show
        # under this one's — to anyone who may open this half, whatever
        # book the others are in. Their accounts stay behind their books.
        from .split_orders import (
            combined_number, other_halves_for_page, combined_totals,
        )
        from erp.roles import may_see_profit
        if may_see_profit(self.request.user):
            from .split_orders import profit_figures
            ctx["profit"] = profit_figures(
                self.object, getattr(self.request.user, "member", None),
                admin=self.request.user.is_superuser, halves=halves)
        # The packing list is the whole order's, so it shows on every half
        # once any half has a package.
        from .split_orders import order_packs
        ctx["has_packs"] = order_packs(self.object).exists()
        if len(halves) > 1:
            ctx["combined_number"] = combined_number(halves)
            ctx["this_book_name"] = getattr(
                getattr(self.object.current_account, "book", None), "name", "")
            ctx["other_halves"] = other_halves_for_page(
                self.object, getattr(self.request.user, "member", None),
                admin=self.request.user.is_superuser, halves=halves)
            ctx["combined_totals"] = combined_totals(halves)
            # The halves complete together, so goods still on their way in
            # for any of them hold the whole order back.
            for half in ctx["other_halves"]:
                if half.billing_waits_for_goods():
                    ctx["billing_waits_for"] = (list(ctx["billing_waits_for"])
                                                + list(half.unreceived_purchases()))
            # ...and it takes someone who holds every half's book.
            # The message itself, for the page to show before anyone tries.
            if not all(h.may_open for h in ctx["other_halves"]):
                from .views_warehouse import SPLIT_NEEDS_ALL_BOOKS_MSG
                ctx["needs_all_books"] = SPLIT_NEEDS_ALL_BOOKS_MSG
            # One shipment: the rolls scanned for every half count together.
            ctx["total_scanned_count"] += sum(h.scanned_count for h in ctx["other_halves"])
            ctx["total_scanned_meters"] += sum(h.scanned_meters for h in ctx["other_halves"])
            for h in ctx["other_halves"]:
                all_taken += h.taken_reservations
            # What the other halves add to the one total at the foot, for
            # the scripts that rewrite it as this half's lines are edited.
            # Not for an older split in two currencies: that has no one sum.
            if len(ctx["combined_totals"]) == 1:
                ctx["other_halves_total"] = sum(
                    (h.total_value() or 0) for h in ctx["other_halves"])
            # Print prints the whole order, each half under its book — for
            # a viewer who may open every half, which the combined sheet
            # asks. Anyone else prints the half they are on.
            if all(h.may_open for h in ctx["other_halves"]):
                ctx["print_ids"] = ",".join(str(h.pk) for h in halves)
        ctx["total_scanned_label"] = _stock_taken_label(all_taken)
        # A retail order edited or called off after it was paid for: what
        # the counter took no longer matches the bill (Order.counter_gap).
        ctx["counter_gap"] = self.object.counter_gap()
        if ctx["counter_gap"]:
            ctx["counter_gap_abs"] = abs(ctx["counter_gap"][2])
        # Cost and profit are said in base, the order's currency after
        # them in brackets (operating_tags.cost_in_base); the scripts that
        # rewrite them need the same two facts.
        from .models import _dollar_labels
        base_code, ctx["base_currency_symbol"] = _dollar_labels()
        rate = (self.object.rate_to_base()
                if self.object.currency_code != base_code else None)
        # 1 for a foreign order means no rate was found: say nothing in base.
        ctx["order_rate_to_base"] = rate if rate and rate != 1 else None
        # Nothing on the order is cloth: no meters to speak of anywhere.
        ctx["only_counted"] = bool(items_sorted) and all(
            it.sold_by_count for it in items_sorted)
        # A short line's "2 / 3 m" in the line's own unit.
        ctx["scan_shortfall_rows"] = [
            (it, ordered, got, units.unit_short(getattr(it.product, "unit", None)
                                                or units.DEFAULT_UNIT))
            for it, ordered, got in ctx["scan_shortfall_rows"]]
        # Whoever packs and ships without Prices and customers gets the
        # goods and where they go, and none of the sale's figures — not
        # even where the template would not print them.
        from erp.roles import sees_order_money
        if not sees_order_money(self.request.user):
            for key in ("current_account_recent_movements", "combined_totals",
                        "other_halves_total", "counter_gap", "counter_gap_abs",
                        "cancel_give_back", "order_changes_preview"):
                ctx.pop(key, None)
        return ctx

    def post(self, request, *args, **kwargs):
        """Inline edit endpoints. Handles three actions:
          - update_status: status / carrier / tracking_number bundle
          - update_item:   single OrderItem field (quantity or price)
          - update_notes:  order.notes
        """
        # NB: use a plain queryset here — get_queryset() prefetches items,
        # which means order.items.all() would return STALE cached rows even
        # after we save a new price/qty in this same request. That made the
        # movement / order_total snapshot wrong by one revision. Fresh fetch
        # forces every order.items.all() call to hit the DB.
        order = get_object_or_404(Order, pk=self.kwargs["pk"])
        from django.utils import timezone
        from decimal import Decimal, InvalidOperation
        from .models import ORDER_STATUS_CHOICES, CARRIER_CHOICES, OrderItem
        from accounting.services_accounts import (
            get_or_create_current_account_for_order, post_order_movement, reverse_order_movement,
        )

        action = (request.POST.get("action") or "").strip()
        member = getattr(request.user, "member", None)

        # Once an order has shipped its rolls are already cut and the
        # current account/invoice already reflect what was actually packed — editing
        # items past that point would desync catalog/warehouse stock from
        # a sale that's already booked. Blocked here server-side (not just
        # by hiding the button) since these are separate POST endpoints
        # reachable directly. "Geri Aç & Düzelt" (update_status back to an
        # earlier stage) takes the order out of _SHIPPED_CLASS, which
        # re-opens editing automatically — no separate unlock needed.
        if action in {"update_item", "add_item", "remove_item"} and order.status in _SHIPPED_CLASS:
            return JsonResponse({"ok": False, "error": _gettext("Items on a shipped order can't be edited.")}, status=400)
        # Terminal orders: item/customer mutations are dead too — same
        # direct-POST reasoning as above. update_status stays allowed (the
        # funnel itself refuses leaving 'cancelled'; 'returned' may be
        # deliberately re-opened via the status panel).
        if (action in {"update_item", "add_item", "remove_item",
                       "update_customer", "update_guest"}
                and order.status in {"cancelled", "returned"}):
            return JsonResponse({"ok": False, "error": _gettext("A cancelled order can't be edited.")}, status=400)
        from .cancel_approval import frozen_error
        if action in {"update_item", "add_item", "remove_item", "update_customer", "update_guest"}:
            frozen = frozen_error(order)
            if frozen:
                return JsonResponse({"ok": False, "error": frozen}, status=400)
        # Lines are priced and the customer is the sale's: whoever packs and
        # ships without Prices and customers changes neither, nor whether
        # the customer is written to (erp.roles.sees_order_money).
        from erp.roles import sees_order_money
        if (action in {"update_item", "add_item", "remove_item", "preview_add_item",
                       "update_customer", "update_guest", "update_notify"}
                and not sees_order_money(request.user)):
            return JsonResponse({"ok": False, "error": _gettext(
                "Changing an order's lines or customer needs the Prices and customers permission.")},
                status=403)

        def _sync_current_account_total():
            """Re-post the current account movement for this order after its total
            changed (qty/price/add/remove). Idempotent — updates in place
            when the movement already exists."""
            try:
                if order.current_account_id:
                    post_order_movement(order, member=member)
            except Exception:
                pass

        from erp.roles import is_sales_rep
        hide_cost = is_sales_rep(request.user)

        def _profit_snapshot():
            return _order_profit_snapshot(order, request.user)

        def _current_account_snapshot():
            return _order_current_account_snapshot(order)

        # ── Inline item edit (qty / price) ──────────────────────
        if action == "update_item":
            try:
                item_id = int(request.POST.get("item_id") or 0)
            except (TypeError, ValueError):
                return JsonResponse({"ok": False, "error": "Bad item_id"}, status=400)
            field = (request.POST.get("field") or "").strip()
            value = (request.POST.get("value") or "").strip().replace(",", ".")

            if field not in {"quantity", "price"}:
                return JsonResponse({"ok": False, "error": "Field not editable"}, status=400)
            try:
                dec = Decimal(value)
            except (InvalidOperation, ValueError):
                return JsonResponse({"ok": False, "error": "Invalid number"}, status=400)
            if dec < 0:
                return JsonResponse({"ok": False, "error": "Must be ≥ 0"}, status=400)

            item = get_object_or_404(OrderItem, pk=item_id, order=order)
            if field == "quantity" and _as_line_decimal(dec) != _as_line_decimal(item.quantity):
                from .order_purchases import locked_line_error, purchase_locked_lines
                owners = purchase_locked_lines(order).get(item.pk)
                if owners:
                    return JsonResponse({"ok": False, "error": locked_line_error(item, owners)},
                                        status=400)

            # Stock cap intentionally not enforced here — qty changes
            # while the order is in a pre-fulfilment state don't touch
            # the catalog (see operating.signals). If the order is
            # already shipped, the signal will apply the delta and may
            # go negative if the user really wants that; their call.

            setattr(item, field, dec)
            item.save(update_fields=[field, "updated_at"])
            _sync_current_account_total()

            # No refresh needed: live_quantity reads the warehouse at access
            # time, so it is already the post-deduction figure.
            if item.product_variant_id:
                new_stock = item.product_variant.live_quantity
            elif item.product_id:
                new_stock = item.product.live_quantity
            else:
                new_stock = None
            allow_oversell = bool(getattr(item.product, "selling_while_out_of_stock", False))
            max_qty = None
            if new_stock is not None and not allow_oversell:
                max_qty = float(item.quantity or 0) + float(new_stock)

            return JsonResponse({
                "ok": True,
                "item_id": item.pk,
                "subtotal": float(item.subtotal()),
                "order_total": float(order.total_value()),
                "current_account": _current_account_snapshot(),
                "profit": _profit_snapshot(),
                "stock": float(new_stock) if new_stock is not None else None,
                "max_qty": max_qty,
                "allow_oversell": allow_oversell,
            })

        # ── Inline notes edit ───────────────────────────────────
        if action == "update_notes":
            notes = request.POST.get("notes") or ""
            order.notes = notes
            order.save(update_fields=["notes", "updated_at"])
            return JsonResponse({"ok": True})

        if action == "update_internal_notes":
            order.internal_notes = request.POST.get("internal_notes") or ""
            order.save(update_fields=["internal_notes", "updated_at"])
            return JsonResponse({"ok": True})

        # ── Toggle customer-notification opt-in ─────────────────
        if action == "update_notify":
            raw = (request.POST.get("notify_customer") or "").strip().lower()
            order.notify_customer = raw in ("1", "true", "on", "yes")
            order.save(update_fields=["notify_customer", "updated_at"])
            return JsonResponse({"ok": True, "notify_customer": order.notify_customer})

        # ── Preview add item (no database save) ──────────────────
        if action == "preview_add_item":
            sku = (request.POST.get("sku") or "").strip()
            is_variant = (request.POST.get("is_variant") or "").lower() == "true"
            qty_raw = (request.POST.get("quantity") or "1").replace(",", ".")
            price_raw = (request.POST.get("price") or "0").replace(",", ".")
            if not sku:
                return JsonResponse({"ok": False, "error": "Missing SKU"}, status=400)
            try:
                qty = Decimal(qty_raw)
                price = Decimal(price_raw)
            except (InvalidOperation, ValueError):
                return JsonResponse({"ok": False, "error": "Invalid number"}, status=400)
            if qty <= 0 or price < 0:
                return JsonResponse({"ok": False, "error": "Bad qty/price"}, status=400)

            # A line names a variant (_line_variant_or_404); a bare
            # product SKU finds none.
            variant = (ProductVariant.objects.filter(variant_sku=sku).select_related("product").first()
                       if is_variant else None)
            if not variant:
                return JsonResponse({"ok": False, "error": "Variant not found"}, status=404)
            product = variant.product

            allow_oversell = bool(getattr(product, "selling_while_out_of_stock", False))
            stock = variant.live_quantity
            max_qty = None
            if stock is not None and not allow_oversell:
                max_qty = float(qty) + float(stock)
                
            # Cost lives on the variant; a product has none of its own.
            unit_cost = variant.live_cost

            from django.template.loader import render_to_string
            return JsonResponse({
                "ok": True,
                "item": {
                    "product_title": product.title or "",
                    "product_url": reverse("marketing:product_detail", args=[product.pk]),
                    "product_sku": product.sku or "",
                    "variant_sku": variant.variant_sku if variant else "",
                    # The photo as a saved line shows it, viewer and all.
                    "photo_html": render_to_string(
                        "operating/partials/od_line_photo.html",
                        {"item": OrderItem(product=product, product_variant=variant)}),
                    "quantity": float(qty),
                    "price": float(price),
                    "subtotal": float(qty * price),
                    "unit_cost": None if hide_cost else float(unit_cost or 0),
                    "stock": float(stock) if stock is not None else None,
                    "max_qty": max_qty,
                    "allow_oversell": allow_oversell,
                }
            })

        # ── Add item ────────────────────────────────────────────
        if action == "add_item":
            sku = (request.POST.get("sku") or "").strip()
            is_variant = (request.POST.get("is_variant") or "").lower() == "true"
            qty_raw = (request.POST.get("quantity") or "1").replace(",", ".")
            price_raw = (request.POST.get("price") or "0").replace(",", ".")
            if not sku:
                return JsonResponse({"ok": False, "error": "Missing SKU"}, status=400)
            try:
                qty = Decimal(qty_raw)
                price = Decimal(price_raw)
            except (InvalidOperation, ValueError):
                return JsonResponse({"ok": False, "error": "Invalid number"}, status=400)
            if qty <= 0 or price < 0:
                return JsonResponse({"ok": False, "error": "Bad qty/price"}, status=400)

            # A line names a variant (_line_variant_or_404); a bare
            # product SKU finds none.
            variant = (ProductVariant.objects.filter(variant_sku=sku).select_related("product").first()
                       if is_variant else None)
            if not variant:
                return JsonResponse({"ok": False, "error": "Variant not found"}, status=404)
            product = variant.product

            # Back-order is allowed — adding a product whose stock is
            # below the requested qty is fine. Stock isn't touched until
            # the order ships (see operating.signals).
            allow_oversell = bool(getattr(product, "selling_while_out_of_stock", False))

            item = OrderItem.objects.create(
                order=order, product=product, product_variant=variant,
                quantity=qty, price=price,
            )
            _sync_current_account_total()

            # live_quantity is read from the warehouse on access, so the new
            # row already shows the post-deduction figure.
            new_stock = variant.live_quantity
            max_qty = None
            if new_stock is not None and not allow_oversell:
                max_qty = float(qty) + float(new_stock)

            return JsonResponse({
                "ok": True,
                "item": {
                    "id": item.pk,
                    "product_title": product.title or "",
                    "product_url": reverse("marketing:product_detail", args=[product.pk]),
                    "product_sku": product.sku or "",
                    "variant_sku": variant.variant_sku if variant else "",
                    "image_url": (product.files.first().file_url
                                  if product.files.exists() and product.files.first().file_url else ""),
                    "quantity": float(qty),
                    "price": float(price),
                    "subtotal": float(item.subtotal()),
                    "unit_cost": None if hide_cost else float(item.unit_cost() or 0),
                    "stock": float(new_stock) if new_stock is not None else None,
                    "max_qty": max_qty,
                    "allow_oversell": allow_oversell,
                },
                "order_total": float(order.total_value()),
                "current_account": _current_account_snapshot(),
                "profit": _profit_snapshot(),
            })

        # ── Remove item ─────────────────────────────────────────
        if action == "remove_item":
            try:
                item_id = int(request.POST.get("item_id") or 0)
            except (TypeError, ValueError):
                return JsonResponse({"ok": False, "error": "Bad item_id"}, status=400)
            item = get_object_or_404(OrderItem, pk=item_id, order=order)
            from .order_purchases import locked_line_error, purchase_locked_lines
            owners = purchase_locked_lines(order).get(item.pk)
            if owners:
                return JsonResponse(
                    {"ok": False, "error": locked_line_error(item, owners, removing=True)},
                    status=400)
            # The last line of a purchase still on its way in: removing it
            # cancels that purchase, which a book admin decides.
            from .cancel_approval import (ApprovalError, is_book_admin,
                                          purchases_emptied_by, request_approval)
            emptied = purchases_emptied_by(order, [item])
            if emptied and not is_book_admin(request.user, order):
                try:
                    request_approval(order, request.user, "remove_lines", item_ids=[item.pk])
                except ApprovalError as exc:
                    return JsonResponse({"ok": False, "error": str(exc)}, status=400)
                return JsonResponse({"ok": False, "approval_requested": True, "error": _gettext(
                    "Removing this line cancels purchase %(numbers)s, so it was sent to a book "
                    "admin for approval. The order can't be changed until it is decided.")
                    % {"numbers": ", ".join(p.number for p in emptied)}}, status=202)
            item.delete()
            _sync_current_account_total()
            return JsonResponse({
                "ok": True,
                "order_total": float(order.total_value()),
                "current_account": _current_account_snapshot(),
                "profit": _profit_snapshot(),
            })

        # ── Update customer ─────────────────────────────────────
        if action == "update_customer":
            ctype = (request.POST.get("customer_type") or "").strip()
            try:
                cpk = int(request.POST.get("customer_pk") or 0)
            except (TypeError, ValueError):
                cpk = 0

            if ctype == "contact" and cpk:
                c = get_object_or_404(Contact, pk=cpk)
                order.contact = c
                order.company = None
            elif ctype == "company" and cpk:
                co = get_object_or_404(Company, pk=cpk)
                order.company = co
                order.contact = None
            elif ctype == "none":
                order.contact = None
                order.company = None
            else:
                return JsonResponse({"ok": False, "error": "Bad customer"}, status=400)
            order.charge_contact_personally = _charge_contact_personally(
                request, order.contact)
            # A split order's other halves take the new customer too, each
            # on that customer's account in its own book — refused, with
            # nothing changed, when one of those cannot be in the order's
            # currency.
            from accounting.services_accounts import SplitCurrencyClash
            try:
                with transaction.atomic():
                    order.save(update_fields=["contact", "company",
                                              "charge_contact_personally", "updated_at"])
            except SplitCurrencyClash as exc:
                return JsonResponse({"ok": False, "error": str(exc)}, status=400)

            # Customer changed → re-resolve the current account; posting
            # moves the order's rows onto it with their dates kept
            # (post_order_movement), so no month gains or loses the sale.
            # In the order's own book: left to the member's default book, a
            # split order's half moved onto an account in the wrong one.
            try:
                from .split_orders import order_book
                new_current_account = get_or_create_current_account_for_order(
                    order, member=member, book=order_book(order))
                if new_current_account and order.current_account_id != new_current_account.pk:
                    order.current_account = new_current_account
                    order.save(update_fields=["current_account", "updated_at"])
                if new_current_account:
                    post_order_movement(order, member=member)
                elif order.current_account_id:
                    # Customer cleared → drop the current account link entirely.
                    reverse_order_movement(order)
                    order.current_account = None
                    order.save(update_fields=["current_account", "updated_at"])
            except Exception:
                pass
            return JsonResponse({"ok": True})

        # ── Update guest info ───────────────────────────────────
        if action == "update_guest":
            order.guest_first_name = (request.POST.get("guest_first_name") or "").strip() or None
            order.guest_last_name = (request.POST.get("guest_last_name") or "").strip() or None
            order.guest_email = (request.POST.get("guest_email") or "").strip() or None
            order.guest_phone = (request.POST.get("guest_phone") or "").strip() or None
            order.save(update_fields=["guest_first_name", "guest_last_name",
                                       "guest_email", "guest_phone", "updated_at"])
            return JsonResponse({"ok": True})

        # The cargo card saves and removes receipts in the background and
        # asks for JSON: the redrawn cargo parts instead of a redirect.
        wants_json = request.headers.get("Accept") == "application/json"

        # ── Remove a cargo receipt ──────────────────────────────
        if action == "delete_cargo_receipt":
            from .models import OrderCargoReceipt
            from django.utils.translation import gettext as _g
            if hide_cost:
                if wants_json:
                    return JsonResponse({"ok": False, "error": _g("You can't change this order's cargo receipts.")}, status=403)
                messages.error(request, _g("You can't change this order's cargo receipts."))
                return redirect("operating:order_detail", pk=order.pk)
            # One receipt for the shipment: on a split order it may hang
            # on the other half, and comes off from either page.
            receipt = next((r for r in order.shipment_receipts()
                            if str(r.pk) == str(request.POST.get("receipt_id") or 0)), None)
            if receipt:
                try:
                    from marketing.utils.bunny_storage import delete_from_bunny
                    delete_from_bunny(receipt.file_url)
                except Exception:
                    pass  # an orphaned CDN file is harmless; the row is what the page shows
                receipt.delete()
                if not wants_json:
                    messages.success(request, _g("Cargo receipt removed."))
            if wants_json:
                return _cargo_json(request, order, message=_g("Cargo receipt removed."))
            return redirect("operating:order_detail", pk=order.pk)

        if action != "update_status":
            return self.get(request, *args, **kwargs)

        new_status = (request.POST.get("status") or "").strip()
        carrier = request.POST.get("carrier")
        tracking = request.POST.get("tracking_number")
        # Retail (Perakende) orders can complete without cargo info — a
        # walk-in/in-person sale — via the "This order has cargo"
        # checkbox on the detail page. Gated on is_retail_order so this
        # flag can never bypass the cargo gate for a normal order.
        skip_cargo = order.is_retail_order and request.POST.get("skip_cargo") == "1"
        was_shipped = order.status in _SHIPPED_CLASS

        # Cancelling is irreversible, so the page asks why and the reason
        # is required — it lands in the change history below.
        from django.utils.translation import gettext as _g
        # A background save is the cargo card's Save: cargo only, never a
        # status change — those reload the page, which they redraw.
        if wants_json and new_status != order.status:
            return JsonResponse({"ok": False, "error": _g("The order's status changed. Reload the page.")}, status=409)
        cancel_reason = (request.POST.get("cancel_reason") or "").strip()
        cancelling = new_status == "cancelled" and order.status != "cancelled"
        if cancelling and not cancel_reason:
            messages.error(request, _g("Enter a reason to cancel the order."))
            return redirect("operating:order_detail", pk=order.pk)
        # It would cancel supplier purchases: a book admin decides.
        from .cancel_approval import ApprovalError, needs_approval, request_approval
        if cancelling and needs_approval(request.user, order):
            try:
                request_approval(order, request.user, "cancel", reason=cancel_reason)
            except ApprovalError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, _g(
                    "The cancellation was sent to a book admin for approval — it cancels "
                    "supplier purchases still on their way in."))
            return redirect("operating:order_detail", pk=order.pk)

        # A completed order's Save may carry a corrected completed date.
        # Checked before anything is stored, so a refusal leaves nothing.
        from . import completion_date
        completed_day = None
        if "completed_date" in request.POST and new_status == order.status:
            try:
                completed_day = completion_date.new_day(
                    order, request.POST["completed_date"], request.user)
            except completion_date.CompletedDateError as exc:
                if wants_json:
                    return JsonResponse({"ok": False, "error": str(exc)}, status=400)
                messages.error(request, str(exc))
                return redirect("operating:order_detail", pk=order.pk)

        # Cargo receipts ride in with Complete order or Save, and are stored
        # BEFORE the status change: completing the order emails the customer
        # from inside it (signals.email_customer_on_status_change), and the
        # receipt goes out with that email. A refused change takes them back
        # out below, so it still leaves nothing behind. A sales rep's change
        # is refused outright, so theirs never reach the CDN at all.
        receipt_files = request.FILES.getlist("cargo_receipts")
        new_receipts, rejected = [], []
        if receipt_files and not cancelling and not is_sales_rep(request.user):
            new_receipts, rejected = save_cargo_receipts(order, receipt_files, request.user)

        # All status changes funnel through the single atomic helper so
        # the ship gate (cargo required) + the reservation → stock-out
        # conversion can never be bypassed or partially applied.
        from .views_warehouse import apply_order_status_change, cancel_order
        if cancelling:
            # A completed order is re-opened and cancelled in one step.
            ok, code = cancel_order(order, request.user)
        else:
            ok, code = apply_order_status_change(
                order, new_status, carrier=carrier, tracking=tracking, user=request.user,
                require_cargo_for_ship=not skip_cargo,
            )
        if not ok:
            discard_cargo_receipts(new_receipts)
            if code == "cargo_required":
                error = _gettext("Enter carrier and tracking or receipt number to complete the order.")
            elif code == "insufficient_reservation":
                from .views_warehouse import reservation_shortfall_message
                error = reservation_shortfall_message(order)
            elif code == "order_cancelled_terminal":
                error = _gettext("A cancelled order can't be re-opened. Create a new order if needed.")
            elif code == "cancel_requires_reopen":
                from .views_warehouse import CANCEL_REQUIRES_REOPEN_MSG
                error = CANCEL_REQUIRES_REOPEN_MSG
            elif code == "goods_not_received":
                from .views_warehouse import GOODS_NOT_RECEIVED_MSG
                error = GOODS_NOT_RECEIVED_MSG
            elif code == "needs_all_books":
                from .views_warehouse import SPLIT_NEEDS_ALL_BOOKS_MSG
                error = SPLIT_NEEDS_ALL_BOOKS_MSG
            elif code == "cancel_pending":
                from .views_warehouse import CANCEL_PENDING_MSG
                error = CANCEL_PENDING_MSG
            else:
                error = _gettext("The order could not be updated: %(error)s") % {"error": (code or '').replace('error:', '')}
            if wants_json:
                return JsonResponse({"ok": False, "error": str(error)}, status=400)
            messages.error(request, error)
            return redirect("operating:order_detail", pk=order.pk)

        if completed_day:
            completion_date.change(order, completed_day)

        if cancelling:
            from .models import OrderChange
            OrderChange.objects.create(
                order=order, action="field", field="cancel_reason",
                new_value=cancel_reason,
                created_by=request.user if request.user.is_authenticated else None,
            )
            messages.success(
                request,
                _g("Order cancelled — its goods went back into stock and its sale was "
                   "taken back from the account.") if was_shipped else
                _g("Order cancelled — its reservations were released and its account "
                   "entry was removed."),
            )
            _counter_settled_notice(request, order)
            return redirect("operating:order_detail", pk=order.pk)

        # Marked returned from the status list: say so, not "re-opened".
        if new_status == "returned" and was_shipped:
            messages.success(
                request,
                _g("Order marked returned — its goods went back into stock and its sale "
                   "was taken back from the account."),
            )
            _counter_settled_notice(request, order)
            return redirect("operating:order_detail", pk=order.pk)

        rejected_msg = rejected and (
            _g("These files were not attached — only images or PDFs up to 15 MB: %(names)s")
            % {"names": ", ".join(rejected)})
        if wants_json:
            return _cargo_json(
                request, order, warning=rejected_msg,
                message=_g("Completed date changed.") if completed_day else _g("Cargo info saved."))
        if rejected:
            messages.warning(request, rejected_msg)

        now_shipped = order.status in _SHIPPED_CLASS
        if now_shipped and not was_shipped:
            messages.success(
                request,
                _g("Order completed — stock was deducted and the entries were posted. "
                   "If something is wrong, undo it with 'Re-open & Fix'."),
            )
            _counter_settled_notice(request, order)
        elif was_shipped and not now_shipped:
            # The optional reason from the "Geri Aç & Düzelt" prompt goes
            # straight into the order's change history so the audit trail
            # says WHY, not just that the status moved.
            reason = (request.POST.get("revert_reason") or "").strip()
            if reason:
                from .models import OrderChange
                try:
                    OrderChange.objects.create(
                        order=order, action="field", field="revert_reason",
                        new_value=reason,
                        created_by=request.user if request.user.is_authenticated else None,
                    )
                except Exception:
                    pass
            messages.success(
                request,
                _g("Order re-opened — stock was returned and the financial entries were "
                   "reversed. Once corrected, close it again with 'Complete order'."),
            )
        else:
            messages.success(request, _g("Order updated."))
        return redirect("operating:order_detail", pk=order.pk)


# ---------------------------------------------------------------------------
# Packing-scan flow — reserve warehouse rolls for an order.
#
# The middle stage of the 3-step lifecycle (Açık → Paketleniyor →
# Gönderildi). Staff open the packing page and scan the barcodes of the
# physical rolls (stock_items) being packed. Each scanned roll must belong to
# one of the order's products (else it's rejected) and reserves its
# meters — editable, so a partial cut reserves less and leaves the rest
# on the roll. Reservations are a SOFT hold: NO stock is physically cut
# until the order ships. The page is re-openable — reservations can be
# added, edited or removed any time before shipping.
# ---------------------------------------------------------------------------
from decimal import Decimal as _PDecimal

_SHIPPED_CLASS = {"shipped", "in_transit", "out_for_delivery", "delivered"}


def _cargo_json(request, order, message, warning=None):
    """The order page's cargo card, redrawn after a background save or a
    receipt's removal: the saved carrier, tracking number and completed
    date, and the parts of the card that show them and the receipts."""
    from django.template.loader import render_to_string
    from django.utils import timezone
    from erp.roles import is_sales_rep

    # Both parts list the receipts and the summary names the carrier:
    # each is read once here, not once per part.
    carrier_label = order.get_carrier_display() if order.carrier else ""
    ctx = {"order": order, "is_sales_rep": is_sales_rep(request.user),
           "carrier_label": carrier_label,
           "cargo_receipts": order.shipment_receipts()}
    return JsonResponse({
        "ok": True,
        "message": message,
        "warning": warning or "",
        "carrier": order.carrier or "",
        "carrier_label": carrier_label,
        "tracking_number": order.tracking_number or "",
        "completed_date": timezone.localdate(order.shipped_at).isoformat() if order.shipped_at else "",
        "completed_html": render_to_string("operating/partials/_completed_meta.html", ctx, request=request),
        "summary_html": render_to_string("operating/partials/_cargo_summary.html", ctx, request=request),
        "receipts_html": render_to_string("operating/partials/_cargo_receipts.html", ctx, request=request),
    })


def _order_item_match_maps(order):
    """Lookup sets from an order's items so we can decide whether a
    scanned roll belongs to this order."""
    variant_ids, product_ids, skus = set(), set(), set()
    items = list(order.items.all().select_related("product", "product_variant"))
    for it in items:
        if it.product_variant_id:
            variant_ids.add(it.product_variant_id)
            vs = getattr(it.product_variant, "variant_sku", None)
            if vs:
                skus.add(vs.strip().lower())
        if it.product_id:
            product_ids.add(it.product_id)
            ps = getattr(it.product, "sku", None)
            if ps:
                skus.add(ps.strip().lower())
    return items, variant_ids, product_ids, skus


def _match_roll_to_order(roll, items, variant_ids, product_ids, skus):
    """Return the best-matching OrderItem for a scanned roll, or None if
    the roll's product is not part of the order. Precedence:
    catalog variant → catalog product → SKU."""
    wp = roll.product
    if wp is None:
        return None
    cv_id = wp.catalog_variant_id
    cv = wp.catalog_variant if cv_id else None
    cv_product_id = cv.product_id if cv else None
    wp_sku = (wp.sku or "").strip().lower()

    def _pick(pred):
        for it in items:
            if pred(it):
                return it
        return None

    if cv_id and cv_id in variant_ids:
        hit = _pick(lambda it: it.product_variant_id == cv_id)
        if hit:
            return hit
    if cv_product_id and cv_product_id in product_ids:
        # Only bind the parent-product to a VARIANT-LESS order line. A
        # line that names a specific variant must match at the variant
        # level (branch above) — otherwise a sibling variant's roll
        # (same base product) would wrongly satisfy it.
        hit = _pick(lambda it: it.product_id == cv_product_id and it.product_variant_id is None)
        if hit:
            return hit
    if wp_sku and wp_sku in skus:
        hit = _pick(lambda it: (
            (it.product_variant and (getattr(it.product_variant, "variant_sku", "") or "").strip().lower() == wp_sku)
            or (it.product and (getattr(it.product, "sku", "") or "").strip().lower() == wp_sku)
        ))
        if hit:
            return hit
        return items[0] if items else None  # sku matched but couldn't bind a specific line
    return None


def _roll_available_meters(roll, exclude_reservation_id=None, exclude_order_id=None):
    """Physical meters on the roll minus what OTHER active reservations
    already hold — the ceiling so a roll can't be over-committed.

    `exclude_order_id` drops one order's own holds from that subtraction.
    The edit form needs it: a stock item this order already reserved is not
    competition for itself, and counting it made an unticked stock item read as
    "reserved by #276" to the very form editing #276 — so it could never
    be re-picked. What the order finally holds is decided by the save's
    reconcile, not by these read-only availability lookups.
    """
    from .models import OrderStockReservation
    from django.db.models import Sum
    # Away at a supplier being worked on (accounting.processing): nothing
    # on it can be promised until it is back.
    if roll.processing_line_id is not None:
        return _PDecimal("0")
    phys = roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity
    phys = phys or _PDecimal("0")
    qs = OrderStockReservation.objects.filter(stock_item=roll, consumed=False)
    if exclude_reservation_id is not None:
        qs = qs.exclude(pk=exclude_reservation_id)
    if exclude_order_id is not None:
        qs = qs.exclude(order_id=exclude_order_id)
    other = qs.aggregate(s=Sum("quantity"))["s"] or _PDecimal("0")
    avail = phys - other
    return avail if avail > 0 else _PDecimal("0")


def _editing_order_id(request):
    """The order an availability lookup is being made ON BEHALF OF, from
    the edit sidebar's `?order=` — its own holds don't block it."""
    raw = (request.GET.get("order") or "").strip()
    return int(raw) if raw.isdigit() else None


def _roll_unavailable_response(roll, exclude_order_id=None):
    """JSON error for a roll with no reservable meters — says WHY: a
    physically-empty roll and a roll fully held by other orders' active
    reservations are different problems for the staff scanning it, so
    the reserved case names the holding order(s)."""
    from .models import OrderStockReservation
    if roll.processing_line_id is not None:
        return JsonResponse({
            "ok": False, "kind": "away",
            "error": _gettext("This stock item is away being worked on (purchase %(number)s) — "
                              "it can be picked once it is back.")
                     % {"number": roll.processing_line.invoice.display_number},
        }, status=409)
    phys = roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity
    phys = phys or _PDecimal("0")
    if phys > 0:
        refs = []
        holds = OrderStockReservation.objects.filter(stock_item=roll, consumed=False)
        if exclude_order_id is not None:
            holds = holds.exclude(order_id=exclude_order_id)
        for h in holds.select_related("order"):
            ref = (getattr(h.order, "order_number", None) or f"#{h.order_id}")
            if ref not in refs:
                refs.append(ref)
        ref_txt = ", ".join(refs[:3]) + ("…" if len(refs) > 3 else "")
        return JsonResponse({
            "ok": False, "kind": "reserved",
            "error": _gettext("This stock item is reserved — %(meters)s m is held for another order (%(ref)s).")
                     % {"meters": f"{float(phys):g}", "ref": ref_txt},
        }, status=409)
    return JsonResponse({"ok": False, "kind": "no_stock",
                         "error": _gettext("No available meters are left on this roll.")}, status=409)


def _outsourced_qty(item_data):
    """The OUTSOURCED ("depo dışı") meters a create/edit order line
    submitted — the part of its quantity that will never have a roll
    scanned against it because it's sourced outside the warehouse.

    Stored explicitly on OrderItem so billing can tell it apart from a
    line nobody has packed yet; see
    Order.get_billable_line_quantities(). Bad/absent input is 0, never a
    crash — a wrong quantity must not lose the whole order save.
    """
    raw = item_data.get("outsourced")
    if raw in (None, ""):
        return _PDecimal("0")
    try:
        val = _PDecimal(str(raw))
    except Exception:
        return _PDecimal("0")
    return val if val > 0 else _PDecimal("0")


def _lookup_roll_by_barcode_for_sku(code, target_sku, books=None, first_book=None):
    """Find a WarehouseProductItem by barcode whose product matches
    target_sku (variant SKU or plain warehouse SKU) directly. Used when
    the caller already knows exactly which product/variant a barcode
    should belong to (e.g. a not-yet-saved order-create line) — unlike
    _match_roll_to_order, which guesses across a whole order's items.
    Returns (roll_or_None, error_code_or_None); error_code is one of
    'not_found' / 'wrong_product' / 'no_target'.

    Pass `books` to restrict the search to the shelves those books own —
    a scan from an order in one book must not reach another book's
    stock. Left None for the internal callers that are already working
    within a known order's own rolls. `first_book` is the book whose
    stock a printed barcode should come off first (see
    _batches_by_printed_barcode)."""
    from .models import WarehouseProductItem
    target = (target_sku or "").strip().lower()
    if not target:
        return None, "no_target"
    qs = WarehouseProductItem.matching_pick_key(
        WarehouseProductItem.objects
        .select_related("product", "product__catalog_variant", "product__warehouse"),
        code)
    if books is not None:
        qs = qs.filter(product__warehouse__accounting_book__in=books)
    rolls = list(qs)
    if not rolls:
        # Not a stock item's own code. For goods sold by count it may be
        # the barcode printed on every piece — which names the product,
        # and the oldest of its stock with anything free is the one.
        batches = list(_batches_by_printed_barcode(code, books, first_book=first_book))
        if not batches:
            return None, "not_found"
        mine = [b for b in batches if target in (
            (getattr(b.product.catalog_variant, "variant_sku", "") or "").strip().lower()
            if b.product.catalog_variant_id else "",
            (b.product.sku or "").strip().lower())]
        if not mine:
            return None, "wrong_product"
        free = next((b for b in mine if _roll_available_meters(b) > 0), None)
        return (free or mine[0]), None
    for roll in rolls:
        wp = roll.product
        if wp is None:
            continue
        cv = wp.catalog_variant
        vsku = (getattr(cv, "variant_sku", "") or "").strip().lower() if cv else ""
        wsku = (wp.sku or "").strip().lower()
        if target in (vsku, wsku):
            return roll, None
    return None, "wrong_product"


def _batches_by_printed_barcode(code, books=None, first_book=None):
    """The live stock of whatever product(s) carry `code` as their
    PRINTED barcode — oldest first, the order it should leave in.

    Only for goods tracked by variant (marketing.units.by_variant). Cloth is
    never found this way: each roll has a barcode of its own, and a code
    that named a whole fabric would not say which roll was meant.

    `books` confines it to those books' shelves, as everywhere else.
    `first_book`'s shelves come before the rest, oldest first within each.
    """
    from django.db.models import Q
    from django.db.models.functions import TruncDate
    from .models import WarehouseProductItem
    code = (code or "").strip()
    if not code:
        return WarehouseProductItem.objects.none()
    qs = (WarehouseProductItem.objects
          .select_related("product", "product__catalog_variant__product",
                          "product__warehouse__accounting_book")
          .filter(status__in=["in_stock", "partial"])
          # Away being worked on (accounting.processing): not on the shelf.
          .filter(processing_line__isnull=True)
          .filter(Q(product__barcode__iexact=code)
                  | Q(product__catalog_variant__variant_barcode__iexact=code))
          .filter(product__catalog_variant__product__tracking="variant"))
    if books is not None:
        qs = qs.filter(product__warehouse__accounting_book__in=books)
    order = [TruncDate("scanned_at"), "pk"]
    if first_book:
        order.insert(0, _book_first(first_book))
    return qs.order_by(*order)


def _create_roll_reservation(order, order_item, roll, req_meters, user):
    """Lock the roll, cap the requested meters to what's actually
    reservable, and create the OrderStockReservation row. Shared by the
    packing-scan endpoint and the retail order-create flow so both
    enforce the exact same no-over-commit rule. Returns
    (reservation_or_None, capped: bool, error_code_or_None) where
    error_code is 'no_stock' on failure."""
    from .models import OrderStockReservation, WarehouseProductItem
    with transaction.atomic():
        locked = WarehouseProductItem.objects.select_for_update().get(pk=roll.pk)
        avail = _roll_available_meters(locked)
        if avail <= 0:
            return None, False, "no_stock"
        capped = False
        if req_meters is not None:
            meters = req_meters
            if meters > avail:
                meters = avail
                capped = True
        else:
            meters = avail
        r = OrderStockReservation.objects.create(
            order=order, order_item=order_item, stock_item=locked,
            warehouse_product=locked.product, quantity=meters,
            created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
        )
    return r, capped, None


def _sync_line_to_reservations(order_item):
    """Pin a line's quantity to the rolls that were ACTUALLY reserved for it.

    The browser computes a line's quantity from the rolls it believes are
    free, and the server then reserves each one against what the database
    really has at that instant. Those two numbers can disagree, and every
    way they disagree is silent:

      * a competing order took meters between the form loading and saving,
        so _create_roll_reservation capped the hold to what was left;
      * the roll was re-measured shorter in the same window;
      * the barcode failed to resolve at all (moved to another book's
        shelf, wrong product) and reserved nothing.

    In each case the line kept the browser's figure and the order billed
    meters no roll was holding. Reading the reservations back closes all
    of them at once, because it stops trusting the submitted arithmetic
    rather than trying to detect each way it can be wrong.

    Only ever called for a line that HAS reservations. A line with none is
    not an under-reserved line — it is an untracked product, a back-order
    or a legacy row whose quantity was typed and means something no roll
    can tell us. Zeroing those would be data loss, so they are left alone
    and the order page's shortfall banner speaks for them instead.

    Returns (was, now) when the figure moved, else None."""
    from django.db.models import Sum
    from .models import OrderStockReservation

    scanned = (OrderStockReservation.objects
               .filter(order_item=order_item)
               .aggregate(s=Sum("quantity"))["s"]) or _PDecimal("0")
    if not scanned:
        return None
    want = _as_line_decimal(scanned + (order_item.outsourced_quantity or _PDecimal("0")))
    # Not just `or 0`: the save paths assign the raw JSON number straight
    # to this Decimal field, so quantity is often still a float here.
    # Decimal('96.20') != 96.2 in Python, which made every ordinary line
    # look like it had moved and reported "96.20 → 96.20" at the user.
    was = _as_line_decimal(order_item.quantity)
    if was == want:
        return None
    order_item.quantity = want
    order_item.save(update_fields=["quantity"])
    return (was, want)


def _as_line_decimal(value):
    """A line figure as the database will hold it: Decimal, two places.

    Used both when reading a quantity back and when writing one in from
    the submitted JSON, because a float assigned to a DecimalField stays
    a float on the instance — and Decimal('66.40') != 66.4 in Python.
    That mismatch is what made the audit log record 223 quantity/price
    "changes" from one number to the same number.

    Never raises: it sits on the order-save path, where a junk figure
    should not be the thing that loses the whole order."""
    if value is None:
        return _PDecimal("0.00")
    try:
        if not isinstance(value, _PDecimal):
            value = _PDecimal(str(value))
        return value.quantize(_PDecimal("0.01"))
    except Exception:
        return _PDecimal("0.00")


def _line_short_label(order_item, was, now):
    """One line of the 'we reserved less than you picked' warning."""
    prod = order_item.product
    name = (getattr(prod, "title", None) or getattr(prod, "sku", None) or
            f"#{order_item.pk}")
    return f"{name}: {was:.2f} → {now:.2f}"


def _order_edit_release_unticked(order, items_payload):
    """Release, across the WHOLE order, every unconsumed hold whose stock item
    was unticked in the submission — before any line reserves anything.

    Order matters. The per-line reconcile below releases at the end, so a
    stock item moved from line A to line B in one save would try to reserve for B
    while A still held it, see nothing available, and drop the pick. Doing
    all the releases first makes the freed meters visible to the adds.

    Only lines actually present in the submission are considered. A hold
    is matched to the form's selection by its stock item's pick key
    (WarehouseProductItem.pick_key) — the barcode where it has one, its id
    where it is a batch of alike pieces with none.
    """
    from .models import OrderStockReservation
    submitted = {}
    for item_data in items_payload:
        raw_id = item_data.get("item_id")
        if not raw_id:
            continue
        keys = set()
        for roll_data in (item_data.get("rolls") or []):
            bc = (roll_data.get("barcode") or "").strip().lower()
            if bc:
                keys.add(bc)
        submitted[int(raw_id)] = keys
    if not submitted:
        return
    for r in (OrderStockReservation.objects
              .filter(order=order, consumed=False, order_item_id__in=submitted)
              .select_related("stock_item")):
        bc = (r.stock_item.pick_key.lower() if r.stock_item else "")
        if bc and bc not in submitted[r.order_item_id]:
            r.delete()


def _order_edit_reserve_rolls(order, order_item, rolls_data, user, failed_barcodes,
                              books=None, short_lines=None):
    """RECONCILE an order line's roll reservations against the edit
    form's submitted selection — `rolls_data` is the line's FINAL desired
    set of stock_items, exactly as ticked in the sidebar (saved rolls hydrate
    into the same list as fresh picks):

      * submitted barcode matching an existing unconsumed reservation →
        kept; its meters updated in place if the user changed them via
        the scissors (capped to what's really available, same rule as
        order_pack_reserve_update);
      * submitted barcode with no reservation yet → reserved (the
        original create-flow behaviour);
      * existing unconsumed reservation whose barcode was UNTICKED
        (absent from the submission) → released.

    Nothing is touched until the user presses save — this runs inside
    OrderEdit.form_valid's transaction. For a freshly-created line there
    are no existing reservations, so this degrades to plain adding.
    Appends any barcode that couldn't be reserved to `failed_barcodes`
    (never raises — a bad/raced barcode shouldn't fail the whole save).

    `books` confines the lookup to those books' shelves, for a caller
    filling an order whose book is already settled — a line routed to its
    own book's order must reserve there and nowhere else.

    `short_lines` collects the lines whose quantity had to come down
    because less was reservable than was picked, so the caller can say so
    — see _sync_line_to_reservations."""
    rolls_data = rolls_data or []
    variant = order_item.product_variant
    product = order_item.product
    target_sku = variant.variant_sku if variant else (product.sku if product else "")

    existing = {}
    for r in order_item.stock_reservations.filter(consumed=False).select_related("stock_item"):
        key = (r.stock_item.pick_key.lower() if r.stock_item else "")
        if key:
            existing[key] = r

    submitted_keys = set()
    for roll_data in rolls_data:
        bc = (roll_data.get("barcode") or "").strip()
        if not bc:
            continue
        key = bc.lower()
        submitted_keys.add(key)
        raw_m = roll_data.get("quantity")
        try:
            req_m = _PDecimal(str(raw_m)) if raw_m else None
        except Exception:
            req_m = None

        held = existing.get(key)
        if held is not None:
            # Kept — apply a meters change (scissors) if any.
            if req_m is not None and req_m > 0 and abs(held.quantity - req_m) > _PDecimal("0.004"):
                avail = _roll_available_meters(held.stock_item, exclude_reservation_id=held.pk)
                new_m = req_m if req_m <= avail else avail
                if new_m > 0:
                    held.quantity = new_m
                    held.save(update_fields=["quantity"])
            continue

        roll, rerr = _lookup_roll_by_barcode_for_sku(bc, target_sku, books=books)
        if rerr:
            failed_barcodes.append(bc)
            continue
        _r, _capped, rerr = _create_roll_reservation(order, order_item, roll, req_m, user)
        if rerr:
            failed_barcodes.append(bc)

    # Unticked → release. Only this line's own unconsumed holds are ever
    # touched, and only because the user explicitly deselected them.
    for key, held in existing.items():
        if key not in submitted_keys:
            held.delete()

    # Last, once this line's holds are final: make the quantity say what
    # they actually add up to.
    moved = _sync_line_to_reservations(order_item)
    if moved and short_lines is not None:
        short_lines.append(_line_short_label(order_item, moved[0], moved[1]))


def _roll_edit_url(wp, stock_item_id):
    """The page where one roll is corrected: its product's page, opened
    straight on that roll's edit box. The packing screen hands it to the
    packer who has just spotted a wrong barcode on a roll in front of
    them, so the fix is one tap away from the sack."""
    if not (wp and wp.warehouse_id and stock_item_id):
        return ""
    return "%s?roll=%s" % (
        reverse("operating:warehouse_product_detail", args=[wp.warehouse_id, wp.pk]),
        stock_item_id,
    )


def _reservation_payload(r):
    wp = r.warehouse_product
    return {
        "id": r.id,
        "stock_item_id": r.stock_item_id,
        "roll_url": _roll_edit_url(wp, r.stock_item_id),
        "barcode": (r.stock_item.barcode if r.stock_item else None),
        "product_id": r.warehouse_product_id,
        "product_name": (wp.name if wp else ""),
        "sku": (wp.sku if wp else ""),
        "warehouse": (wp.warehouse.name if (wp and wp.warehouse_id) else ""),
        "quantity": float(r.quantity or 0),
        "roll_meters": (float(r.stock_item.quantity or 0) if r.stock_item else None),
        "roll_remaining": (float(r.stock_item.quantity_remaining) if (r.stock_item and r.stock_item.quantity_remaining is not None) else None),
        "consumed": r.consumed,
        "order_item_id": r.order_item_id,
        "pack_id": r.pack_id,
    }


def _annotate_pack_contents(packs, reservations, untracked_items):
    """What each package physically holds: stock_items, meters, and extra lines.

    The package header used to say only how many stock items were in it, and only
    after the JS had run. A packer closing a sack wants the meters too —
    that is the quantity on the packing list and on the pack label — so it
    is counted here, server-side, from the rows already loaded for the
    page (no per-pack query), and the JS keeps both figures live as stock items
    are dragged in and out.

    Untracked lines (trade goods with no roll to scan) are counted apart
    rather than folded in: they are physically in the sack, but their
    quantity is pieces, not meters, and adding the two would produce a
    number that means nothing.
    """
    from collections import defaultdict
    from decimal import Decimal

    rolls, meters, extras = defaultdict(int), defaultdict(Decimal), defaultdict(int)
    for r in reservations:
        if r.pack_id:
            rolls[r.pack_id] += 1
            meters[r.pack_id] += r.quantity or Decimal("0")
    for it in untracked_items:
        if it.pack_id:
            extras[it.pack_id] += 1
    for p in packs:
        p.roll_count = rolls[p.pk]
        p.total_meters = meters[p.pk]
        p.item_count = extras[p.pk]


@login_required
def order_pack_scan(request, pk):
    """The packing page for an order — item checklist + roll scanner +
    live list of reserved rolls. Non-retail (B2B) orders additionally
    get the package (Pack) drag-and-drop grouping — scanned stock items sorted
    into named packages so it's visible which sack/box holds what;
    retail orders keep the plain flat list. PACKING ONLY — editing the
    order's lines/prices happens on its own full page (OrderEdit)."""
    order = get_object_or_404(Order, pk=pk)
    # Cancelled/returned is terminal — never render the packing UI (which
    # would also auto-create Pack #1 as a GET side effect) for a dead order.
    if order.status in {"cancelled", "returned"}:
        messages.error(request, _gettext("A cancelled order can't be packed."))
        return redirect("operating:order_detail", pk=order.pk)
    from .cancel_approval import frozen_error
    if frozen := frozen_error(order):
        messages.error(request, frozen)
        return redirect("operating:order_detail", pk=order.pk)
    from .models import OrderStockReservation
    from .split_orders import combined_number, order_packs, pack_holder, split_halves
    # A split order is packed as the one shipment it is: every half's
    # rolls, into the same packages.
    halves = split_halves(order)
    reservations = list(
        OrderStockReservation.objects.filter(order__in=halves)
        .select_related("stock_item", "warehouse_product", "warehouse_product__warehouse", "pack")
        .order_by("-created_at")
    )
    items = list(OrderItem.objects.filter(order__in=halves)
                 .select_related("product", "product_variant", "pack"))

    # Auto-create Pack #1 the first time this order's packing screen is
    # opened — same convention as OrderPackingList. Retail orders pack
    # exactly like every other order.
    if not order_packs(order).exists():
        Pack.objects.create(order=pack_holder(order), pack_number=1)
    packs = list(order_packs(order))

    # Split into lines that have a physical stock item to scan ("tracked" — a
    # warehouse/roll match exists) vs. lines that never can (bought-and-
    # resold trade goods that live only in the Products catalog, no
    # warehouse entry at all). Tracked lines get the scan/pack UI below;
    # untracked ones just need to be visible so staff know to physically
    # pack them too — shown as a plain checklist, not nested under
    # "Okutulan toplar" (there's nothing to scan for them).
    tracked_map = {}
    for half in halves:
        tracked_map.update(half.classify_items_by_tracking(
            [it for it in items if it.order_id == half.pk]))
    tracked_items = [it for it in items if tracked_map.get(it.pk, False)]
    untracked_items = [it for it in items if not tracked_map.get(it.pk, False)]

    # Stock items scanned for a line that was later edited/removed on the order
    # form. Editing an order NEVER touches reservations (stock item scanning is
    # only ever done here, on the packing screen) — so these don't
    # disappear or free up, they just lose their item grouping. Surfaced
    # in their own section so staff can still see/remove/re-pack them
    # instead of them silently sitting invisible.
    unassigned_reservations = [r for r in reservations if not r.order_item_id and not r.pack_id]

    # What is in each sack, ready for the header — after untracked_items,
    # since those are the lines that get dropped into a package alongside
    # the scanned stock items.
    _annotate_pack_contents(packs, reservations, untracked_items)

    return render(request, "operating/order_pack_scan.html", {
        "order": order,
        "number": combined_number(halves),
        "tracked_items": tracked_items,
        "untracked_items": untracked_items,
        "reservations": reservations,
        "unassigned_reservations": unassigned_reservations,
        "reservation_count": sum(1 for r in reservations if not r.consumed),
        "shipped": order.status in _SHIPPED_CLASS,
        "packs": packs,
    })


def _packing_follows_packages(order, user):
    """What is in the packages just changed: an open order is being packed
    while anything sits in one of them, and is open again once nothing
    does. Through the status funnel, which moves a split order's halves
    together and leaves a sales rep's order where it is."""
    from .models import OrderStockReservation
    from .split_orders import order_packs
    from .views_warehouse import apply_order_status_change
    packs = order_packs(order)
    packed = (OrderStockReservation.objects.filter(pack__in=packs, consumed=False).exists()
              or OrderItem.objects.filter(pack__in=packs).exists())
    if packed and order.status in ("pending", "confirmed", "preparing"):
        apply_order_status_change(order, "packaging", user=user)
    elif not packed and order.status == "packaging":
        apply_order_status_change(order, "pending", user=user)


@login_required
@require_POST
def order_pack_reserve_add(request, pk):
    """Scan/enter a roll barcode → reserve it for this order. Rejects
    rolls whose product is not part of the order.

    An optional pack_id puts the roll straight into that package, so a
    packer with a sack open can scan into it instead of scanning first
    and dragging afterwards. Re-scanning a roll that is already reserved
    MOVES it into the named package — the roll is physically in the
    packer's hand going into that sack, so that is the only reading that
    matches what is happening.

    place_only=1 turns the scan into a PLACEMENT rather than an addition:
    the roll must already be reserved for this order, and the scan only
    decides which package it goes in. The packing screen sends it,
    because which rolls an order takes — and therefore what it bills
    (see Order.billable_value) — is settled on the order form. A roll
    the order does not hold is refused there instead of quietly joining
    the order from the packing bench."""
    from .models import WarehouseProductItem, OrderStockReservation
    order = get_object_or_404(Order, pk=pk)
    if order.status in _SHIPPED_CLASS:
        return JsonResponse({"ok": False, "error": _gettext("The order has shipped — packing is locked.")}, status=400)
    if order.status in {"cancelled", "returned"}:
        # Cancelling an order deletes its reservations and is terminal —
        # a stock item scanned onto it afterwards would hold warehouse stock
        # forever with nothing to ever release it.
        return JsonResponse({"ok": False, "error": _gettext("A cancelled order can't be packed.")}, status=400)
    from .cancel_approval import frozen_error
    if frozen := frozen_error(order):
        return JsonResponse({"ok": False, "error": frozen}, status=400)

    code = (request.POST.get("barcode") or "").strip()
    if not code:
        return JsonResponse({"ok": False, "error": _gettext("The barcode is empty.")}, status=400)

    items, variant_ids, product_ids, skus = _order_item_match_maps(order)
    if not items:
        return JsonResponse({"ok": False, "error": _gettext("The order has no items.")}, status=400)

    from .split_orders import order_packs, split_halves
    # A split order's halves share their packages, so a roll either half
    # holds is this order's to place.
    halves = split_halves(order)
    rolls = list(WarehouseProductItem.objects
                 .select_related("product", "product__catalog_variant", "product__warehouse")
                 .filter(barcode__iexact=code))
    if not rolls:
        # Goods sold by count are scanned by the barcode printed on them,
        # which is their product's. It stands for what THIS order holds of
        # that product — still-unpacked holds first, so scanning into a
        # sack places the next one rather than re-placing the last.
        from django.db.models import F, Q
        held = (OrderStockReservation.objects
                .filter(order__in=halves, consumed=False)
                .filter(Q(warehouse_product__barcode__iexact=code)
                        | Q(warehouse_product__catalog_variant__variant_barcode__iexact=code))
                .select_related("stock_item__product__catalog_variant",
                                "stock_item__product__warehouse")
                .order_by(F("pack_id").asc(nulls_first=True), "pk"))
        rolls = [r.stock_item for r in held if r.stock_item_id]
    if not rolls:
        return JsonResponse({"ok": False, "kind": "not_found",
                             "error": _gettext("No stock item (roll) was found with this barcode.")}, status=404)

    # The package this scan puts the roll into.
    target_pack = None
    pack_id = (request.POST.get("pack_id") or "").strip()
    if pack_id:
        target_pack = order_packs(order).filter(pk=pack_id).first()
        if target_pack is None:
            return JsonResponse({"ok": False, "error": _gettext("Package not found.")}, status=404)
    place_only = (request.POST.get("place_only") or "").strip() == "1"

    # Already reserved for this order? Re-scan is a no-op — unless a
    # package is named and the roll is not in it yet, in which case the
    # scan moves it there. was_pack_number is where it sat before, so the
    # screen can say so without asking for a preview first. Asked before
    # the product match: a roll the order holds was matched when it was
    # taken, and one of the other half's matches none of this half's lines.
    for roll in rolls:
        existing = (OrderStockReservation.objects.select_related("pack")
                    .filter(order__in=halves, stock_item=roll, consumed=False).first())
        if existing:
            was_pack_number = existing.pack.pack_number if existing.pack_id else None
            moved = False
            if target_pack is not None and existing.pack_id != target_pack.pk:
                existing.pack = target_pack
                existing.save(update_fields=["pack"])
                moved = True
                _packing_follows_packages(order, request.user)
            return JsonResponse({"ok": True, "duplicate": True, "moved": moved,
                                 "placed": place_only, "was_pack_number": was_pack_number,
                                 "reservation": _reservation_payload(existing)})

    # All rolls sharing this barcode whose product belongs to the order
    # (a barcode is code-unique but not DB-unique, so there can be more
    # than one across warehouses).
    matched = []
    for roll in rolls:
        mi = _match_roll_to_order(roll, items, variant_ids, product_ids, skus)
        if mi is not None:
            matched.append((roll, mi))
    if not matched:
        return JsonResponse({
            "ok": False, "kind": "wrong_product",
            "error": _gettext("This stock item doesn't belong to any product on this order — not added."),
            "product_name": (rolls[0].product.name if rolls[0].product else ""),
        }, status=409)

    # Nothing held for this roll, and the caller may only place what the
    # order already has. The product matching is not enough: the order
    # has to hold THIS roll.
    if place_only:
        return JsonResponse({
            "ok": False, "kind": "not_in_order",
            "error": _gettext("This stock item doesn't belong to this order — it can't be added to the package."),
        }, status=409)

    # Prefer the first matching roll that still has reservable meters.
    pick = next(((roll, mi) for (roll, mi) in matched if _roll_available_meters(roll) > 0), None)
    if pick is None:
        return _roll_unavailable_response(matched[0][0])
    roll_pick, matched_item = pick

    # Parse the requested meters (validation errors before we lock).
    raw = (request.POST.get("quantity") or "").strip()
    req_meters = None
    if raw:
        try:
            req_meters = _PDecimal(raw)
        except Exception:
            return JsonResponse({"ok": False, "error": _gettext("Invalid meters.")}, status=400)
        if req_meters <= 0:
            return JsonResponse({"ok": False, "error": _gettext("Meters must be greater than zero.")}, status=400)

    r, capped, err = _create_roll_reservation(order, matched_item, roll_pick, req_meters, request.user)
    if err == "no_stock":
        # Raced: another request took the last meters between the check
        # above and the lock — report the (possibly reserved) state.
        return _roll_unavailable_response(roll_pick)
    if target_pack is not None:
        r.pack = target_pack
        r.save(update_fields=["pack"])
        _packing_follows_packages(order, request.user)
    # The current account receivable is sourced from scanned meters (see
    # Order.billable_value) — a fresh scan changes it, so re-post now
    # rather than waiting for some unrelated OrderItem save.
    if order.current_account_id:
        from accounting.services_accounts import post_order_movement
        post_order_movement(order)
    return JsonResponse({"ok": True, "capped": capped, "reservation": _reservation_payload(r),
                         "current_account": _order_current_account_snapshot(order), "profit": _order_profit_snapshot(order, request.user)})


@login_required
@require_POST
def order_pack_reserve_update(request, pk):
    """Edit the reserved meters of one reservation (partial cut)."""
    from .models import OrderStockReservation
    order = get_object_or_404(Order, pk=pk)
    if order.status in _SHIPPED_CLASS:
        return JsonResponse({"ok": False, "error": _gettext("The order has shipped — packing is locked.")}, status=400)
    if order.status in {"cancelled", "returned"}:
        return JsonResponse({"ok": False, "error": _gettext("A cancelled order can't be packed.")}, status=400)
    from .cancel_approval import frozen_error
    if frozen := frozen_error(order):
        return JsonResponse({"ok": False, "error": frozen}, status=400)
    rid = (request.POST.get("reservation_id") or "").strip()
    if not rid.isdigit():
        return JsonResponse({"ok": False, "error": _gettext("Invalid reservation.")}, status=400)
    r = OrderStockReservation.objects.filter(pk=rid, order=order, consumed=False).first()
    if r is None:
        return JsonResponse({"ok": False, "error": _gettext("Reservation not found.")}, status=404)
    raw = (request.POST.get("quantity") or "").strip()
    try:
        meters = _PDecimal(raw)
    except Exception:
        return JsonResponse({"ok": False, "error": _gettext("Invalid meters.")}, status=400)
    if meters <= 0:
        return JsonResponse({"ok": False, "error": _gettext("Meters must be greater than zero.")}, status=400)
    avail = _roll_available_meters(r.stock_item, exclude_reservation_id=r.pk)
    capped = meters > avail
    if capped:
        meters = avail
    r.quantity = meters
    r.save(update_fields=["quantity"])
    if order.current_account_id:
        from accounting.services_accounts import post_order_movement
        post_order_movement(order)
    return JsonResponse({"ok": True, "capped": capped, "reservation": _reservation_payload(r),
                         "current_account": _order_current_account_snapshot(order), "profit": _order_profit_snapshot(order, request.user)})


@login_required
@require_POST
def order_pack_reserve_remove(request, pk):
    """Release a reservation (remove a scanned roll) before shipping."""
    from .models import OrderStockReservation
    order = get_object_or_404(Order, pk=pk)
    if order.status in _SHIPPED_CLASS:
        return JsonResponse({"ok": False, "error": _gettext("The order has shipped — packing is locked.")}, status=400)
    if order.status in {"cancelled", "returned"}:
        return JsonResponse({"ok": False, "error": _gettext("A cancelled order can't be packed.")}, status=400)
    from .cancel_approval import frozen_error
    if frozen := frozen_error(order):
        return JsonResponse({"ok": False, "error": frozen}, status=400)
    rid = (request.POST.get("reservation_id") or "").strip()
    if not rid.isdigit():
        return JsonResponse({"ok": False, "error": _gettext("Invalid reservation.")}, status=400)
    r = OrderStockReservation.objects.filter(pk=rid, order=order, consumed=False).first()
    if r is None:
        return JsonResponse({"ok": False, "error": _gettext("Reservation not found.")}, status=404)
    removed = r.id
    was_packed = bool(r.pack_id)
    r.delete()
    if was_packed:
        _packing_follows_packages(order, request.user)
    if order.current_account_id:
        from accounting.services_accounts import post_order_movement
        post_order_movement(order)
    return JsonResponse({"ok": True, "removed": removed,
                         "current_account": _order_current_account_snapshot(order), "profit": _order_profit_snapshot(order, request.user)})


@login_required
@require_POST
def order_pack_reserve_assign_pack(request, pk):
    """Drag-and-drop target for the packing screen — put a scanned stock item
    into a package (or back to unassigned if pack_id is blank). Non-
    retail orders only; retail keeps the flat, packless list."""
    from .models import OrderStockReservation
    order = get_object_or_404(Order, pk=pk)
    if order.status in _SHIPPED_CLASS:
        return JsonResponse({"ok": False, "error": _gettext("The order has shipped — packing is locked.")}, status=400)
    if order.status in {"cancelled", "returned"}:
        return JsonResponse({"ok": False, "error": _gettext("A cancelled order can't be packed.")}, status=400)
    from .cancel_approval import frozen_error
    if frozen := frozen_error(order):
        return JsonResponse({"ok": False, "error": frozen}, status=400)
    rid = (request.POST.get("reservation_id") or "").strip()
    if not rid.isdigit():
        return JsonResponse({"ok": False, "error": _gettext("Invalid reservation.")}, status=400)
    from .split_orders import order_packs, split_halves
    # Either half's roll, into any of the order's packages.
    r = OrderStockReservation.objects.filter(
        pk=rid, order__in=split_halves(order), consumed=False).first()
    if r is None:
        return JsonResponse({"ok": False, "error": _gettext("Reservation not found.")}, status=404)
    pack_id = (request.POST.get("pack_id") or "").strip()
    was_pack_id = r.pack_id
    if pack_id:
        pack = order_packs(order).filter(pk=pack_id).first()
        if pack is None:
            return JsonResponse({"ok": False, "error": _gettext("Package not found.")}, status=404)
        r.pack = pack
    else:
        r.pack = None
    r.save(update_fields=["pack"])
    if r.pack_id != was_pack_id:
        _packing_follows_packages(order, request.user)
    return JsonResponse({"ok": True, "reservation_id": r.pk, "pack_id": r.pack_id})


@login_required
@require_POST
def order_pack_assign_item(request, pk):
    """Drag-and-drop target for warehouse-UNTRACKED order lines (catalog/
    trade goods with no roll to scan) — put the whole line into a
    package (or back to the plain order list if pack_id is blank).
    These lines have nothing to reserve, so this is a direct
    OrderItem.pack assignment instead of the roll-reservation machinery
    tracked lines use (order_pack_reserve_assign_pack)."""
    order = get_object_or_404(Order, pk=pk)
    if order.status in _SHIPPED_CLASS:
        return JsonResponse({"ok": False, "error": _gettext("The order has shipped — packing is locked.")}, status=400)
    if order.status in {"cancelled", "returned"}:
        return JsonResponse({"ok": False, "error": _gettext("A cancelled order can't be packed.")}, status=400)
    from .cancel_approval import frozen_error
    if frozen := frozen_error(order):
        return JsonResponse({"ok": False, "error": frozen}, status=400)
    item_id = (request.POST.get("item_id") or "").strip()
    if not item_id.isdigit():
        return JsonResponse({"ok": False, "error": _gettext("Invalid line.")}, status=400)
    from .split_orders import order_packs, split_halves
    item = OrderItem.objects.filter(pk=item_id, order__in=split_halves(order)).first()
    if item is None:
        return JsonResponse({"ok": False, "error": _gettext("Line not found.")}, status=404)
    pack_id = (request.POST.get("pack_id") or "").strip()
    was_pack_id = item.pack_id
    if pack_id:
        pack = order_packs(order).filter(pk=pack_id).first()
        if pack is None:
            return JsonResponse({"ok": False, "error": _gettext("Package not found.")}, status=404)
        item.pack = pack
    else:
        item.pack = None
    item.save(update_fields=["pack"])
    if item.pack_id != was_pack_id:
        _packing_follows_packages(order, request.user)
    return JsonResponse({"ok": True, "item_id": item.pk, "pack_id": item.pack_id})


@login_required
def order_create_barcode_check(request):
    """Live validation for the retail order-create barcode+meters
    inputs (Step 3 product cards). No Order exists yet at this point,
    so this checks a barcode against a specific product/variant SKU the
    caller already knows (the line's selected product) instead of
    guessing across an order's items. Read-only — reserves nothing."""
    code = (request.GET.get("barcode") or "").strip()
    sku = (request.GET.get("sku") or "").strip()
    if not code or not sku:
        return JsonResponse({"ok": False, "error": _gettext("The barcode or the product is missing.")}, status=400)
    books = _books_in_scope(request)
    roll, err = _lookup_roll_by_barcode_for_sku(
        code, sku, books=books,
        first_book=_picker_working_book_id(request, books))
    if err == "not_found":
        return JsonResponse({"ok": False, "kind": "not_found", "error": _gettext("No stock item was found with this barcode.")}, status=404)
    if err == "wrong_product":
        return JsonResponse({"ok": False, "kind": "wrong_product", "error": _gettext("This stock item doesn't belong to this product.")}, status=409)
    editing = _editing_order_id(request)
    avail = _roll_available_meters(roll, exclude_order_id=editing)
    if avail <= 0:
        return _roll_unavailable_response(roll, exclude_order_id=editing)
    wh = roll.product.warehouse if (roll.product and roll.product.warehouse_id) else None
    return JsonResponse({
        "ok": True,
        "stock_item_id": roll.pk,
        # What the form must call this item from here on. The code that
        # was typed is not always it: a printed barcode names a product,
        # and the answer is one batch of it.
        "key": roll.pick_key,
        "counted": bool(roll.product and roll.product.sold_by_count),
        "available": float(avail),
        # What `available` counts: meters of cloth, packs of curtains.
        "unit": roll.product.unit_short if roll.product else "",
        "warehouse": (wh.name if wh else ""),
        # The shelf's book. A card that has not been tagged yet adopts
        # it; one that has refuses a scan from anywhere else, because a
        # single line cannot be half one book's stock and half another's.
        "book_id": (wh.accounting_book_id if wh else None),
        "book": (wh.accounting_book.name if (wh and wh.accounting_book_id) else ""),
    })


def _link_purchase_url(order, user):
    """Where a new purchase bought for `order` is started, or None when it
    can't be: the order must be open, have an account (whose book the
    purchase lands in) and no cancel waiting, and the viewer not be a
    sales rep — purchases are not shown to them yet."""
    from erp.roles import is_sales_rep
    from .cancel_approval import pending_request
    from .order_purchases import order_is_open

    if (is_sales_rep(user) or not order.current_account_id or not order_is_open(order)
            or pending_request(order) is not None):
        return None
    return (reverse("accounts:goods_receipt",
                    kwargs={"book_id": order.current_account.book_id})
            + f"?order={order.pk}")


def _locked_edit_error(orders, product_json_raw, deleted_raw):
    """Why the edit form's save would change a line a purchase still on
    its way in owns (order_purchases.purchase_locked_lines), or None. Those
    lines are changed on the purchase: the order may resend one as it was
    — its price may change — but not with another quantity, new stock
    picked onto it, or removed. Checked before anything is written; an
    unreadable payload is left for the save itself to refuse."""
    from .order_purchases import locked_line_error, purchase_locked_lines

    locked = {}
    for o in orders:
        locked.update(purchase_locked_lines(o))
    if not locked:
        return None
    items = {it.pk: it for it in OrderItem.objects.filter(pk__in=locked)
             .select_related("product_variant")}
    try:
        deleted = json.loads(deleted_raw) if deleted_raw else []
    except json.JSONDecodeError:
        deleted = []
    for pk in deleted or []:
        try:
            pk = int(pk)
        except (TypeError, ValueError):
            continue
        if pk in items:
            return locked_line_error(items[pk], locked[pk], removing=True)
    try:
        rows = json.loads(product_json_raw) if product_json_raw else []
    except json.JSONDecodeError:
        rows = []
    for row in rows or []:
        try:
            pk = int(row.get("item_id"))
        except (TypeError, ValueError, AttributeError):
            continue
        item = items.get(pk)
        if item is None:
            continue
        if (_as_line_decimal(row.get("quantity", 1)) != _as_line_decimal(item.quantity)
                or row.get("rolls")):
            return locked_line_error(item, locked[pk])
    return None


def _editable_halves(order, user):
    """The other halves of a split `order` that its edit form changes too.

    A split order is one request on screen, so its edit form is the whole
    order's: every half's lines, each saved back onto its own half. A half
    is left out — not shown, not touched — when the editor may not change
    it: neither in one of their books nor an order they raised themselves
    (the sales rep who took the order edits the other book's lines too,
    though never its account), standing somewhere else (cancelled on its
    own), or frozen by a cancel waiting for approval."""
    from accounting.services_accounts import member_can_use_book
    from erp.ownership import can_edit
    from .cancel_approval import frozen_error
    from .split_orders import order_book, split_halves

    if not order.split_group:
        return []
    member = getattr(user, "member", None)
    raised_it = can_edit(user, order)
    return [h for h in split_halves(order)
            if h.pk != order.pk and order_book(h) is not None
            and h.status == order.status
            and (raised_it or member_can_use_book(member, order_book(h)))
            and not frozen_error(h)]


def _route_edit_lines(order, halves, items, member):
    """Sort an edit payload onto the halves of the order it edits.

    An order belongs to ONE book — its account is billed there and its
    holds are on that book's shelves — so a line from elsewhere can never
    join it. That is a fact about the order, not a reason to refuse the
    line: the customer wants it either way. It goes to that book's order
    instead, exactly as it would have at create.

    A saved line goes back to the half it is on (`halves` are the other
    halves the form shows, see _editable_halves); a new or untagged one is
    `order`'s own. Stock picked off another book's shelf is cut off the
    line and goes to that book's order, as at create.

    Returns (own_lines, {half pk: lines}, [(book, lines), ...], moved):
    `order`'s own lines, the other halves' saved lines, the new lines for
    other books in book order, and the saved lines none of whose stock is
    left in their own book — they went whole to another book's order, so
    the line they were is removed.

    Raises ValueError for a book the member is not assigned: the tag
    comes from the browser and can claim anything.
    """
    from accounting.services_accounts import member_books
    from .split_orders import order_book

    own_book = order_book(order)
    if own_book is None:
        # No book at all: nothing to compare against, so nothing is
        # foreign and the order is left exactly as it was.
        return list(items or []), {}, [], []

    homes = {h.pk: h for h in [order, *halves]}
    allowed = {b.pk: b for b in member_books(member)}
    # Each half's own book, so its saved stock is accepted back even from
    # a rep kept out of that book.
    for half in homes.values():
        allowed.setdefault(order_book(half).pk, order_book(half))
    owner_of = dict(OrderItem.objects.filter(order__in=list(homes))
                    .values_list("pk", "order_id"))

    updates = {pk: [] for pk in homes}
    new, moved = {}, []
    for line in items or []:
        raw = line.get("item_id")
        if raw:
            owner = owner_of.get(int(raw))
            if owner is None:
                # Not a line of this order any more (removed elsewhere).
                continue
            home = homes[owner]
        else:
            home = order
        home_book = order_book(home)
        kept = False
        for book, part in _line_parts_by_book(line, allowed, home_book):
            if raw and book.pk == home_book.pk and "item_id" in part:
                updates[home.pk].append(part)
                kept = True
            else:
                part.pop("item_id", None)
                new.setdefault(book.pk, (book, []))[1].append(part)
        if raw and not kept:
            moved.append(int(raw))

    own = updates.pop(order.pk) + new.pop(own_book.pk, (own_book, []))[1]
    foreign = sorted(new.values(), key=lambda pair: (pair[0].name or "", pair[0].pk))
    return own, {pk: lines for pk, lines in updates.items() if lines}, foreign, moved


def _update_half_line(half, item_data, user, failed_barcodes, short_lines=None):
    """Save one of a split order's other half's lines from the edit form,
    as the form saves its own: description, quantity, price, and the
    rolls ticked for it — off that half's book's shelves only."""
    from .split_orders import order_book

    order_item = OrderItem.objects.filter(pk=item_data["item_id"], order=half).first()
    if order_item is None:
        return
    order_item.description = item_data.get("description", "")
    order_item.quantity = _as_line_decimal(item_data.get("quantity", 1))
    order_item.outsourced_quantity = _outsourced_qty(item_data)
    order_item.price = _as_line_decimal(item_data.get("price", 0))
    order_item.save()
    _order_edit_reserve_rolls(
        half, order_item, item_data.get("rolls") or [], user, failed_barcodes,
        books=[order_book(half)], short_lines=short_lines)


def _remove_edit_lines(request, order, item_ids):
    """Remove `order`'s lines the edit form took out. Lines that are the
    last of a purchase still on its way in cancel it when they go: a book
    admin decides, so those are held back and asked about."""
    from .cancel_approval import ApprovalError, held_lines, request_approval

    item_ids = list(order.items.filter(pk__in=item_ids).values_list("pk", flat=True))
    if not item_ids:
        return
    held, emptied = held_lines(order, item_ids, request.user)
    if held:
        item_ids = [pk for pk in item_ids if pk not in held]
        try:
            request_approval(order, request.user, "remove_lines", item_ids=held)
        except ApprovalError as exc:
            messages.error(request, str(exc))
        else:
            messages.warning(request, _gettext(
                "Removing %(count)s line(s) cancels purchase %(numbers)s, so "
                "they were kept and sent to a book admin for approval.")
                % {"count": len(held),
                   "numbers": ", ".join(p.number for p in emptied)})
    # Release any active roll reservations tied to these items before
    # deleting them — otherwise SET_NULL on order_item orphans the
    # reservations and rolls stay "reserved" forever.
    OrderStockReservation.objects.filter(
        order_item__pk__in=item_ids, order=order, consumed=False).delete()
    OrderItem.objects.filter(pk__in=item_ids, order=order).delete()


def _sibling_order_for_book(order, book, member):
    """The order that `order`'s book-`book` lines belong in — the one it
    was already split with, or a new one joined to it.

    Reused rather than re-created, so editing the same order twice adds to
    the sibling instead of leaving a trail of one-line orders behind. The
    customer, the delivery details and the notes come from the order being
    edited, because it is the same request: only the shelf differs.
    """
    from uuid import uuid4

    if order.split_group:
        existing = (Order.objects
                    .filter(split_group=order.split_group,
                            current_account__book=book)
                    .exclude(pk=order.pk)
                    .order_by("pk")
                    .first())
        if existing is not None:
            return existing, False
    else:
        order.split_group = uuid4()
        order.save(update_fields=["split_group"])

    # Everything the halves share (split_orders.SHARED_FIELDS), and where
    # the order stands: a half added on a later day, to an order already
    # being packed, is still that order — not a new one opened today.
    from .split_orders import CUSTOMER_FIELDS, SHARED_FIELDS
    sibling = Order(
        **{name: getattr(order, name) for name in SHARED_FIELDS + CUSTOMER_FIELDS},
        status=order.status,
        split_group=order.split_group,
    )
    # The customer was told where the order stands already; a new half
    # standing there too is no news.
    sibling._one_notice_for_split = True
    sibling.save()
    return sibling, True


def _line_variant_or_404(product_data):
    """The variant an order line is for, from the line's `product` JSON.

    Every product is sold as one of its variants, so a line names one. A
    parent SKU sent on its own (`variant: false`) is refused rather than
    saved as a line that no roll, purchase or colour can be matched to."""
    if not product_data.get("variant"):
        raise Http404("An order line must name a variant.")
    return get_object_or_404(ProductVariant.objects.select_related("product"),
                             variant_sku=product_data["sku"])


def _append_lines_to_order(target, book, lines, user, failed_barcodes,
                           short_lines=None):
    """Add lines to an order that did not have them, reserving only off
    `book`'s shelves.

    These are always NEW lines: a line already saved on some order carries
    that order's book, so it can never arrive here as somebody else's.
    """
    for item_data in lines:
        variant = _line_variant_or_404(item_data["product"])
        product = variant.product

        order_item = OrderItem.objects.create(
            order=target,
            product=product,
            product_variant=variant,
            description=item_data.get("description", ""),
            quantity=_as_line_decimal(item_data.get("quantity", 1)),
            outsourced_quantity=_outsourced_qty(item_data),
            price=_as_line_decimal(item_data.get("price", 0)),
            is_custom_curtain=item_data.get("is_custom_curtain", False),
        )
        _order_edit_reserve_rolls(
            target, order_item, item_data.get("rolls") or [],
            user, failed_barcodes, books=[book], short_lines=short_lines,
        )


def _split_currency_at_edit(order, foreign_groups):
    """The currency an edited order's other-book lines must go in: the
    edited order's own. Raises SplitCurrencyClash, before anything is
    written, when the customer's account in one of those books cannot be
    in it."""
    from accounting.services_accounts import (
        existing_customer_account, check_split_currency, _resolve_currency,
    )
    if not foreign_groups:
        return None
    account = getattr(order, "current_account", None)
    currency = (order.currency if order.currency_id
                else getattr(account, "default_currency", None)) or _resolve_currency()
    for book, _lines in foreign_groups:
        check_split_currency(existing_customer_account(
            book=book, company=order.company, contact=order.contact,
            retail=order.is_retail_order,
            personally=order.charge_contact_personally, currency=currency), currency)
    return currency


def _settle_sibling(request, sibling, book, member, currency=None):
    """Give a spun-off order the account, movement and QR a created order
    gets. Best-effort on the ledger, like every other posting path here: a
    sync hiccup warns rather than losing goods already promised."""
    from accounting.services_accounts import (
        get_or_create_current_account_for_order, post_order_movement,
        get_or_create_retail_current_account, align_split_account_currency,
        stamp_order_currency,
    )
    try:
        if sibling.is_retail_order:
            account = get_or_create_retail_current_account(member=member, book=book)
        else:
            account = get_or_create_current_account_for_order(
                sibling, member=member, book=book)
        if account and sibling.current_account_id != account.pk:
            sibling.current_account = account
            sibling.save(update_fields=["current_account"])
        # The split order's one currency — the edited order's — on the
        # account and then on the half. Without this a spun-off half was
        # left with no currency at all and read as dollars.
        align_split_account_currency(account, currency)
        stamp_order_currency(sibling, account)
        post_order_movement(sibling, member=member)
    except Exception as _e:
        messages.warning(request, f"Order saved, but its current account could not be updated: {_e}")
    try:
        generate_machine_qr_for_order(sibling)
    except Exception:
        pass


def _working_book(request, member, allowed=None):
    """The book the order form was opened in, which is where an untagged
    line belongs — and a split order's lead. Narrowed the same way every
    other book parameter is: the browser may pick among the member's
    books, never past them."""
    from accounting.services_accounts import member_books, get_default_book

    if allowed is None:
        allowed = {b.pk: b for b in member_books(member)}
    asked = (request.POST.get("book") or "").strip()
    working = allowed.get(int(asked)) if asked.isdigit() else None
    return working or get_default_book(member)


def _charge_contact_personally(request, contact):
    """Whether the form's "Charge to" choice says the contact personally.

    Only a contact filed under a company is offered the choice; for anyone
    else it means nothing and is False, so a stale field can't mark them."""
    return bool(contact and contact.company_id
                and (request.POST.get("charge_to") or "").strip() == "contact")


def _split_currency_at_create(request, member, groups, customer_type, customer_pk):
    """The one currency a new split order will be in, after checking every
    book's account can take it. None for an order that is not split, or a
    customer being made with it (no accounts anywhere yet).

    Raises SplitCurrencyClash before anything is written."""
    from accounting.services_accounts import (
        existing_customer_account, split_lead_currency, check_split_currency,
    )
    if len(groups) < 2:
        return None
    company = contact = None
    if customer_type == "company" and customer_pk:
        company = Company.objects.filter(pk=customer_pk).first()
    elif customer_type == "contact" and customer_pk:
        contact = Contact.objects.filter(pk=customer_pk).first()
    retail = customer_type == "retail"
    if not (company or contact or retail):
        return None
    working = _working_book(request, member)
    personally = _charge_contact_personally(request, contact)
    accounts = {book.pk: existing_customer_account(
                    book=book, company=company, contact=contact, retail=retail,
                    personally=personally)
                for book, _lines in groups}
    currency = split_lead_currency(accounts.values(), accounts.get(working.pk))
    for account in accounts.values():
        check_split_currency(account, currency)
    return currency


def _split_items_by_book(items, request, member):
    """Group submitted order lines by the book whose shelf each came from.

    The picker tags a line with its book only once the form has been let
    past its own; an ordinary single-book order sends no tags at all and
    everything falls to the book being worked in. Returns
    [(book, [line, ...]), ...] ordered by book name — always at least one
    pair, because an order with no lines is a real, saveable thing and it
    still belongs somewhere.

    Raises ValueError naming a book the member is not assigned to: the
    tag arrives from the browser, so it can claim anything, and a line
    accepted on that word would reserve stock off a shelf its creator was
    never allowed to see.
    """
    from accounting.services_accounts import member_books, get_default_book

    allowed = {b.pk: b for b in member_books(member)}
    working = _working_book(request, member, allowed)

    grouped = {}
    for line in items:
        for book, part in _line_parts_by_book(line, allowed, working):
            grouped.setdefault(book.pk, (book, []))[1].append(part)

    if not grouped:
        return [(working, [])]
    return sorted(grouped.values(), key=lambda pair: (pair[0].name or "", pair[0].pk))


def _line_parts_by_book(line, allowed, working):
    """One submitted line, cut into the books its stock actually came from.

    A card is one product and may hold stock off several shelves, so the
    book is a fact about each ROLL rather than about the line. A line whose
    rolls stand in two books is two lines: the quantity of each is the
    meters picked off that book's shelves, and each goes to that book's
    order. A line with no rolls at all — outsourced meters, a back-order,
    a custom curtain — has no shelf to read, so it belongs to the book
    being worked in.

    The outsourced meters ride on ONE part, the working book's where it is
    among them, else the first. Splitting them proportionally would invent
    a division nobody entered, and putting them on every part would bill
    them more than once.
    """
    rolls = line.get("rolls") or []
    by_book = {}
    for roll in rolls:
        raw = roll.get("book")
        if raw in (None, "", 0):
            book = working
        else:
            try:
                book = allowed.get(int(raw))
            except (TypeError, ValueError):
                book = None
            if book is None:
                raise ValueError(
                    "That line was picked from a book you are not assigned to."
                )
        by_book.setdefault(book.pk, (book, []))[1].append(roll)

    outsourced = _outsourced_qty(line) or _PDecimal("0")

    if not by_book:
        # Nothing picked: the line is whatever was typed, in this book.
        return [(working, line)]

    ordered = sorted(by_book.values(), key=lambda pair: (pair[0].name or "", pair[0].pk))
    carries_outsourced = next(
        (i for i, (b, _r) in enumerate(ordered) if b.pk == working.pk), 0)

    parts = []
    for i, (book, book_rolls) in enumerate(ordered):
        part = dict(line)
        part["rolls"] = book_rolls
        picked = sum(
            (_safe_line_decimal(r.get("quantity")) for r in book_rolls),
            _PDecimal("0"))
        mine = outsourced if i == carries_outsourced else _PDecimal("0")
        part["quantity"] = float(picked + mine)
        part["outsourced"] = float(mine)
        # Only one part may keep the id of the line it came from, or the
        # same OrderItem would be claimed by two orders.
        if i != carries_outsourced:
            part.pop("item_id", None)
        parts.append((book, part))
    return parts


def _safe_line_decimal(raw):
    try:
        return _PDecimal(str(raw or 0))
    except Exception:
        return _PDecimal("0")


def _spun_off_message(spun_off):
    """Say where the other books' lines went. The save redirects to the
    order that was being edited, so without this the rest are invisible —
    the user would be left believing the lines had simply vanished."""
    parts = ", ".join(
        f"{book.name}: #{order.pk}" + ("" if is_new else " " + _gettext("(existing)"))
        for order, book, is_new in spun_off
    )
    return (
        _gettext("Lines belonging to other books were moved to their own orders (%(orders)s).")
        % {"orders": parts}
    )


def _deposit_amount_for_book(request, book):
    """The deposit collected against ONE book's half of an order.

    A split order shows a deposit box per book, posted as
    `deposit_amount_<book id>`; a single-book order has the one plain
    `deposit_amount` box it always had. Reading the per-book field first
    means the plain one can never double-post onto a split.
    """
    raw = request.POST.get(f"deposit_amount_{book.pk}")
    if raw is None:
        raw = request.POST.get("deposit_amount")
    try:
        return float(raw or 0)
    except (TypeError, ValueError):
        return 0


def _deposit_cash_boxes():
    """{book id: [{id, label}]} — the kasas a deposit can be taken into.

    Every book's, not only the member's: a basket can pick stock off
    another book's shelves, and that book's half of the deposit is paid
    into that book. Keyed by id as a string, because that is what JSON
    makes of it and what the form's book keys are compared against.
    """
    from accounting.models import CashAccount
    boxes = {}
    for box in (CashAccount.objects.select_related("currency")
                .order_by("book_id", "name")):
        boxes.setdefault(str(box.book_id), []).append(
            {"id": box.pk, "label": f"{box.label} ({box.currency.code})",
             "currency": box.currency.code})
    return boxes


def _retail_box_problem(request, groups):
    """Why a retail order cannot be taken as it stands, or None.

    A walk-in customer pays at the counter, so the money goes into a cash
    account the moment the order is made — anyone who leaves owing gets an
    account of their own instead. So every book the basket is sold from
    needs the cash account its takings went into, in the currency its
    counter sells in."""
    from django.utils.translation import gettext as _
    from accounting.models_accounts import CurrentAccount
    from accounting.services_accounts import (
        RETAIL_CURRENT_ACCOUNT_CODE, new_customer_currency)
    for book, _items in groups:
        box = _deposit_cash_box_for_book(request, book)
        if box is None:
            return _("Choose the cash account the money went into.")
        counter = CurrentAccount.objects.filter(
            book=book, code=RETAIL_CURRENT_ACCOUNT_CODE).first()
        selling = counter.default_currency if counter else new_customer_currency(book)
        if selling is not None and box.currency_id != selling.pk:
            return _("%(box)s holds %(have)s, but %(book)s sells over the counter in "
                     "%(want)s — choose a cash account in %(want)s.") % {
                "box": box.label, "have": box.currency.code,
                "book": book.name, "want": selling.code}
    return None


def _deposit_cash_box_for_book(request, book):
    """The kasa the deposit on `book`'s order went into, or None.

    Read the same way as the amount — the per-book field first, then the
    plain one — and only accepted when it belongs to that book, so a box
    picked for one half of a split can never take the other half's money.
    """
    from accounting.models import CashAccount
    raw = (request.POST.get(f"deposit_cash_account_{book.pk}")
           or request.POST.get("deposit_cash_account") or "")
    if not raw.isdigit():
        return None
    return CashAccount.objects.filter(pk=int(raw), book=book).first()


def _split_summary_message(created):
    """Tell the user their one basket became several orders, and which
    book each went to — otherwise the redirect lands on one order and the
    rest are invisible until somebody goes looking for them."""
    from django.utils.translation import gettext as _
    parts = ", ".join(
        f"{book.name}: #{order.pk}" for order, book, _stayed in created
    )
    return _(
        "This request was split across %(count)s books — each book got its "
        "own order and its own current account (%(parts)s)."
    ) % {"count": len(created), "parts": parts}


def _books_in_scope(request):
    """The books whose shelves this request may draw stock from: every
    book the member is assigned.

    Stock belongs to the book that owns its warehouse, and an order line
    off another book's shelf would bill a different business's asset to
    this book's current account. The pickers still offer every assigned
    book, because the SAVE is what keeps them apart: it splits the basket
    into one order per book, each billing its own account. Widening the
    view was never the danger; one order spanning two businesses was.

    The book the form is working in only decides what comes FIRST — see
    _picker_working_book_id.
    """
    from accounting.services_accounts import member_books
    return member_books(getattr(request.user, "member", None))


def _picker_working_book_id(request, books):
    """The id of the book the order form is working in, when it named one
    of `books` — else None. Its shelves are listed first, so the usual
    pick is still the top one and stock taken by count comes off its own
    shelves before another book's."""
    asked = (request.GET.get("book") or "").strip()
    if asked.isdigit() and books.filter(pk=int(asked)).exists():
        return int(asked)
    return None


def _book_first(book_id, path="product__warehouse__accounting_book_id"):
    """An order_by term that puts `book_id`'s shelves before the rest, or
    None when there is no book to favour. Goes ahead of whatever order a
    list already has, which then holds within each book."""
    from django.db.models import Case, IntegerField, Value, When
    if not book_id:
        return None
    return Case(When(**{path: book_id}, then=Value(0)),
                default=Value(1), output_field=IntegerField())


@login_required
def order_create_barcode_resolve(request):
    """Resolve a scanned roll barcode with NO pre-selected product — the
    order-create/edit form's global "barkodla stock item ekle" bar. Finds the
    physical stock item, and returns everything the form needs to mint the order
    line itself: the variant SKU, a variant-labeled title ("2086 — ALTIN
    A.BEYAZ", same rule as the product autocomplete), the sale price (or
    flagged purchase cost), and the roll's availability. Read-only —
    reserves nothing; the form then runs the normal pick flow."""
    code = (request.GET.get("barcode") or "").strip()
    if not code:
        return JsonResponse({"ok": False, "error": _gettext("The barcode is missing.")}, status=400)
    from .models import WarehouseProductItem
    books = _books_in_scope(request)
    first_book = _picker_working_book_id(request, books)
    rolls = (WarehouseProductItem.objects
             .select_related("product__warehouse",
                             "product__catalog_variant__product")
             .filter(barcode__iexact=code, status__in=["in_stock", "partial"])
             .filter(product__warehouse__accounting_book__in=books))
    if first_book:
        rolls = rolls.order_by(_book_first(first_book), "pk")
    roll = rolls.first()
    editing = _editing_order_id(request)
    if roll is None:
        # The barcode printed on goods sold by count names their product;
        # the oldest batch of it with anything free stands for it — the
        # working book's own first.
        batches = list(_batches_by_printed_barcode(code, books, first_book=first_book))
        roll = (next((b for b in batches
                      if _roll_available_meters(b, exclude_order_id=editing) > 0), None)
                or (batches[0] if batches else None))
    if roll is None:
        return JsonResponse({"ok": False, "error": _gettext("No stock item was found with this barcode.")}, status=404)
    avail = _roll_available_meters(roll, exclude_order_id=editing)
    if avail <= 0:
        return _roll_unavailable_response(roll, exclude_order_id=editing)

    wp = roll.product
    cv = wp.catalog_variant if wp.catalog_variant_id else None
    parent = cv.product if cv else None
    sku = ((cv.variant_sku if cv and cv.variant_sku else None) or wp.sku or "").strip()
    if not sku:
        return JsonResponse({"ok": False, "error": _gettext("This roll's product has no SKU — add the product by searching for it.")}, status=409)

    base_title = ((parent.title if parent else "") or "").strip()
    disp = (wp.name or "").strip()
    label = ""
    if disp and base_title and disp.lower() != base_title.lower():
        if disp.lower().startswith(base_title.lower()):
            label = disp[len(base_title):].strip(" -–—·/")
        else:
            label = disp
    if not label and cv:
        label = ", ".join(
            v.product_variant_attribute_value
            for v in cv.product_variant_attribute_values.all()
            if v.product_variant_attribute_value
        )
    title = (f"{base_title} — {label}" if (base_title and label)
             else (disp or base_title or sku))

    # The price is worked out from what the scanned stock's book paid for
    # it, marked up (marketing/pricing.py) — a price, never a cost.
    from marketing.pricing import book_costs, book_price
    book_id = wp.warehouse.accounting_book_id if wp.warehouse_id else None
    price = (book_price(cv, book_id, book_costs([cv.pk])) if cv else None) or 0
    is_cost = False

    return JsonResponse({
        "ok": True,
        "sku": sku,
        "title": title,
        "price": float(price or 0),
        "is_cost": bool(is_cost),
        # Sold by count: the scan named the product, so the form adds one
        # to the line rather than picking out the stock item below.
        "counted": bool(wp.sold_by_count),
        "roll": {
            "id": roll.pk,
            "barcode": roll.pick_key,
            "available": float(avail),
            "unit": wp.unit_short,
            "warehouse": (wp.warehouse.name if wp.warehouse_id else ""),
            # The shelf's book, so a line minted straight from a scan is
            # tagged like one picked out of the browsable list.
            "book_id": (wp.warehouse.accounting_book_id if wp.warehouse_id else None),
            "book": (wp.warehouse.accounting_book.name
                     if (wp.warehouse_id and wp.warehouse.accounting_book_id) else ""),
        },
    })


@login_required
def order_create_roll_list(request):
    """Browsable list of available rolls (stock_items) for a SKU — lets the
    order-create/edit product card offer a click-to-pick list instead
    of requiring every stock item to be typed/scanned by barcode. Same SKU
    match rule as _lookup_roll_by_barcode_for_sku (variant SKU or plain
    warehouse SKU), and the same reservation-aware availability as
    order_create_barcode_check. Read-only — reserves nothing."""
    return free_rolls_response(request, _books_in_scope(request))


def free_rolls_response(request, books):
    """The free stock items of `?sku=` on the shelves `books` own, as the
    JSON the roll pickers read — oldest first, each with its book. The
    order form passes the books the request may draw from; the quote form
    passes every book, because a quote only names rolls and holds none.
    The book the form is working in is listed first: goods sold by count
    are taken off the top of this list."""
    sku = (request.GET.get("sku") or "").strip()
    if not sku:
        return JsonResponse({"ok": False, "error": _gettext("The product is missing.")}, status=400)
    free = free_stock_items(sku, books, exclude_order_id=_editing_order_id(request), limit=60,
                            first_book=_picker_working_book_id(request, books))

    # Each item's cost per unit, beside its quantity — the same basis as
    # the sort in free_stock_items. A sales rep is sent the price derived
    # from it instead (erp.roles.sales_rep_price), never the cost: cost is
    # the margin, and the role does not read it.
    from erp.roles import is_sales_rep, sales_rep_price
    show_cost = not is_sales_rep(request.user)

    out = []
    for roll, avail in free:
        # Which book owns the shelf. The form badges the row with it and
        # sends it back on the line, so the save knows which order this
        # roll belongs to without re-deriving it from the barcode.
        wh = roll.product.warehouse if (roll.product and roll.product.warehouse_id) else None
        out.append({
            "id": roll.pk,
            # The KEY the form sends back for this item, not always a
            # barcode: a batch of alike pieces has none of its own and
            # goes by its id (WarehouseProductItem.pick_key).
            "barcode": roll.pick_key,
            "warehouse": (wh.name if wh else ""),
            "book_id": (wh.accounting_book_id if wh else None),
            "book": (wh.accounting_book.name if (wh and wh.accounting_book_id) else ""),
            "available": float(avail),
            # What a person finds this item by on the shelf when it has no
            # barcode of its own: the number written on the box.
            "lot": roll.lot_number or "",
            # What the quantity and the cost are counted in: meters for
            # cloth, but a box of ready-made curtains is packs.
            "unit": roll.product.unit_short if roll.product else "",
            **({"unit_cost": float(roll.unit_cost)}
               if show_cost else
               {"unit_price": float(sales_rep_price(roll.unit_cost))}),
        })
    from accounting.models_accounts import _base_currency_symbol
    # One card is one SKU, so what is true of its first stock item is
    # true of the card: whether it is sold by count, and the barcode
    # printed on every piece of it (which a scan may hand the card).
    first = free[0][0].product if free else None
    # What the line will cost per unit, in base: the variant's own cost,
    # the same figure the order's cost and gross profit are built from
    # (OrderItem.unit_cost_base). Only for whoever may read the margin.
    from erp.roles import may_see_profit
    line_cost = None
    if may_see_profit(request.user):
        from marketing.models import ProductVariant
        variant = ProductVariant.objects.filter(variant_sku__iexact=sku).first()
        if variant is not None and variant.live_cost is not None:
            line_cost = float(variant.live_cost)
    return JsonResponse({
        "ok": True, "rolls": out, "cost_symbol": _base_currency_symbol(),
        "counted": bool(first and first.sold_by_count),
        "printed_barcode": (first.printed_barcode if first else ""),
        # What one stock item of it is called ("box", "roll"), to name the
        # items in the form's list.
        "item_noun": (first.item_noun if first else ""),
        "item_noun_plural": (first.item_noun_plural if first else ""),
        "item_icon": (first.item_icon if first else ""),
        "line_cost_base": line_cost,
    })


def free_stock_items(sku, books, exclude_order_id=None, limit=None, on_storefront=False,
                     first_book=None):
    """[(stock item, free quantity)] of `sku` on the shelves `books` own —
    oldest first, only items with something left once other orders' holds
    are taken off. The order form's roll picker and the storefront's read
    the same list, so a customer is never offered a roll staff can't sell.
    `exclude_order_id` drops one order's own holds (an edit form re-picking
    what it already holds); `limit` caps how many items are looked at;
    `on_storefront` keeps to the warehouses the storefront offers, and
    leaves second-quality items out;
    `first_book`'s shelves come before the rest, oldest first within
    each, so the cap never hides that book's stock behind another's."""
    from django.db.models import F, Q
    from django.db.models.functions import TruncDate
    from .models import WarehouseProductItem
    # OLDEST first — FIFO. Fabric that has sat longest goes out first
    # instead of ageing on the shelf behind items scanned last week.
    #
    # By the DAY an item was entered, then by barcode. scanned_at is when
    # the record was made, not when the fabric arrived: a stock count
    # enters a whole shelf in one afternoon, in whatever order the rolls
    # were picked up, so the minute says nothing about age (LZK00003's
    # twelve rolls all went in on 17 June, 3495 first and 3070 fifth). The
    # barcode is the maker's sequence, so within one day's intake it is
    # the better age — and the list reads in the order the labels do.
    # The day still keeps next month's delivery behind this one.
    #
    # This orders by age rather than by price on purpose. Draining the
    # cheap stock first reads like thrift, but items of one SKU are
    # interchangeable, so whichever one is picked decides what the sale
    # cost — and picking the cheapest every time books the widest margin
    # now and leaves the dear stock to be sold at a loss later. The
    # margin would then describe the picking order rather than the
    # trade. IAS 2 says the same thing: interchangeable goods take FIFO
    # or weighted average, and specific identification is for items that
    # genuinely are not interchangeable.
    #
    # Cost breaks what is left — two items entered the same day with no
    # barcode on either — and the basis is the item's own unit_cost_base,
    # what the balance sheet values it at (accounting.services_ledger
    # ._inventory_value), so the list and the books never disagree about
    # what an item costs.
    rolls = (
        WarehouseProductItem.objects
        .select_related("product", "product__warehouse",
                        "product__warehouse__accounting_book",
                        "product__catalog_variant__product")
        .filter(status__in=["in_stock", "partial"])
        # Away being worked on (accounting.processing): not on the shelf.
        .filter(processing_line__isnull=True)
        # Its two siblings — the product search and order_create_barcode_check
        # — narrow to the working book; this one never did, so it offered
        # another business's shelf to anyone who knew the SKU. Ordering by
        # cost turned that from a latent leak into the default: the same SKU
        # stands in Laleli Fabrika at $2.16 and Ergene Fabrika at $2.40, so
        # the cheapest-first list put the other book's stock first.
        .filter(product__warehouse__accounting_book__in=books)
        .filter(Q(product__catalog_variant__variant_sku__iexact=sku) | Q(product__sku__iexact=sku))
        .annotate(unit_cost=F("unit_cost_base"))
    )
    if on_storefront:
        # Second-quality items are sold in person, never offered online.
        rolls = rolls.filter(product__warehouse__on_storefront=True, is_second=False)
    order = [TruncDate("scanned_at"), F("barcode").asc(nulls_last=True),
             "unit_cost", "pk"]
    if first_book:
        order.insert(0, _book_first(first_book))
    rolls = rolls.order_by(*order)
    rolls = list(rolls[:limit] if limit else rolls)
    # One grouped aggregate for the whole page of stock_items, not
    # _roll_available_meters() per roll — that was a SUM query each, and
    # against a remote database 60 stock items meant 60 round trips before the
    # card's list could render at all.
    from django.db.models import Sum
    from .models import OrderStockReservation
    holds = OrderStockReservation.objects.filter(stock_item__in=rolls, consumed=False)
    if exclude_order_id is not None:
        holds = holds.exclude(order_id=exclude_order_id)
    reserved = dict(holds.values_list("stock_item_id").annotate(s=Sum("quantity")))

    free = []
    for roll in rolls:
        phys = roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity
        avail = (phys or _PDecimal("0")) - reserved.get(roll.pk, _PDecimal("0"))
        if avail > 0:
            free.append((roll, avail))
    return free


@login_required
@require_POST
def order_pack_complete(request, pk):
    """Confirm packing. Moves the order to 'packaging' (Paketleniyor).
    Re-runnable; no stock cut. Scanned meters don't have to fully cover
    every order line's ordered meters — a mismatch is allowed (the current account/
    invoice bill only what was actually scanned, see
    Order.billable_value), only "nothing scanned at all" is rejected."""
    order = get_object_or_404(Order, pk=pk)
    if order.status in _SHIPPED_CLASS:
        return JsonResponse({"ok": False, "error": _gettext("The order has already shipped.")}, status=400)
    if order.status in {"cancelled", "returned"}:
        # Also blocks the raw status='packaging' save below from
        # reviving a terminal order outside the status funnel.
        return JsonResponse({"ok": False, "error": _gettext("A cancelled order can't be re-opened.")}, status=400)
    from .cancel_approval import frozen_error
    if frozen := frozen_error(order):
        return JsonResponse({"ok": False, "error": frozen}, status=400)
    n = order.stock_reservations.filter(consumed=False).count()
    if n < 1:
        return JsonResponse({"ok": False,
                             "error": _gettext("Scan at least one stock item to finish packing.")}, status=400)
    if order.status != "packaging":
        # Through the status funnel, so a split order's halves are packed
        # together. As the system's own step (no user), as the plain save
        # this replaces was: finishing the scan is what packs the order.
        from .views_warehouse import apply_order_status_change
        ok, code = apply_order_status_change(order, "packaging")
        if not ok:
            return JsonResponse({"ok": False, "error": code}, status=400)
    return JsonResponse({"ok": True, "status": "packaging",
                         "redirect": reverse("operating:order_detail", args=[order.pk])})


# ---------------------------------------------------------------------------
# Order change history — the audit trail written by operating/audit.py.
# Preview card on the detail page + a dedicated filterable page.
# ---------------------------------------------------------------------------
# A change is labelled by its field and action as English reads them
# ("order status", "Item added"); the catalogue holds the other languages,
# under the context below so "price" here cannot borrow a button's wording.
_CHANGE_CONTEXT = "order change"


# The money in a history row is written as bare figures — "200.00 × 2.00",
# "Delivery 45.00" — because an order's lines are logged before its
# currency is stamped. These find the figures to name in its currency;
# a row written before then already carries its own "$" and is left be.
_LINE_PRICE_RE = re.compile(r"( × )(-?\d[\d.]*)$")
_CHARGE_AMOUNT_RE = re.compile(r"(?<= )(-?\d[\d.]*)(?= · |$)")


def _decorate_order_changes(changes, order):
    """Attach display attrs (translated labels, resolved status/carrier
    names, money in `order`'s currency) to OrderChange rows for the
    templates."""
    from django.utils.translation import pgettext
    from .models import ORDER_STATUS_CHOICES, CARRIER_CHOICES
    status_map = {k: str(v) for k, v in ORDER_STATUS_CHOICES}
    from .models import Carrier
    carrier_map = dict(Carrier.objects.values_list("code", "name"))

    symbol = order.currency_symbol

    def val_display(c, v):
        if v is None:
            return None
        if c.field == "status":
            return status_map.get(v, v)
        if c.field == "carrier":
            return carrier_map.get(v, v)
        if c.field == "price" and v[:1] in "-0123456789":
            return f"{symbol}{v}"
        if c.field == "charges_and_discounts":
            return _CHARGE_AMOUNT_RE.sub(lambda m: symbol + m.group(1), v)
        if c.action in ("item_added", "item_removed") or c.field == "product":
            return _LINE_PRICE_RE.sub(lambda m: m.group(1) + symbol + m.group(2), v)
        return v

    for c in changes:
        c.action_display = pgettext(_CHANGE_CONTEXT, str(c.get_action_display()))
        if c.field:
            c.field_display = pgettext(_CHANGE_CONTEXT, c.field.replace("_", " "))
        else:
            c.field_display = None
        c.old_display = val_display(c, c.old_value)
        c.new_display = val_display(c, c.new_value)
    return changes


def _purchase_changes_for_order(order, user, qs=None):
    """The history of the purchases bought for `order`, as rows its own
    history shows beside the order's: each one says which purchase it is
    (c.purchase). Only what was done on the purchase — a change made on
    the order and passed to the purchase is the order's own row already.
    Nobody who may not see the order's purchases sees these: a purchase's
    history carries supplier prices. `qs` narrows it (the history page's
    filters); rows come back decorated, newest first."""
    from accounting.models_accounts import PurchaseChange
    from accounting.purchase_audit import decorate_changes
    from erp.roles import is_sales_rep

    if is_sales_rep(user):
        return []
    if qs is None:
        qs = PurchaseChange.objects.all()
    rows = list(qs.filter(invoice__for_order=order, origin="purchase")
                .select_related("created_by", "invoice").order_by("-created_at", "-id"))
    decorate_changes(rows)
    for c in rows:
        c.purchase = c.invoice
        c.old_display, c.new_display = c.old_value, c.new_value
    return rows


def _newest_first(*histories):
    return sorted((c for rows in histories for c in rows),
                  key=lambda c: c.created_at, reverse=True)


@login_required
def order_changes(request, pk):
    """Dedicated filterable page for an order's full change history.
    Query params: action ('' | created | status | item_added |
    item_removed | item_updated | field), from/to (YYYY-MM-DD), q, page."""
    from datetime import datetime as _dt
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    from django.db.models import Q as _Q
    from .models import OrderChange

    from accounting.models_accounts import PurchaseChange

    order = get_object_or_404(Order, pk=pk)
    qs = (OrderChange.objects.filter(order=order)
          .select_related("created_by"))
    # The order's purchases' history reads alongside its own, through the
    # same filters (both logs share their action names).
    pqs = PurchaseChange.objects.all()

    action = (request.GET.get("action") or "").strip()
    if action in {k for k, _ in OrderChange.ACTION_CHOICES}:
        qs = qs.filter(action=action)
        pqs = pqs.filter(action=action)

    date_from = (request.GET.get("from") or "").strip()
    date_to = (request.GET.get("to") or "").strip()
    try:
        if date_from:
            day = _dt.strptime(date_from, "%Y-%m-%d").date()
            qs = qs.filter(created_at__date__gte=day)
            pqs = pqs.filter(created_at__date__gte=day)
    except ValueError:
        pass
    try:
        if date_to:
            day = _dt.strptime(date_to, "%Y-%m-%d").date()
            qs = qs.filter(created_at__date__lte=day)
            pqs = pqs.filter(created_at__date__lte=day)
    except ValueError:
        pass

    q = (request.GET.get("q") or "").strip()
    if q:
        match = (_Q(item_label__icontains=q) | _Q(field__icontains=q)
                 | _Q(old_value__icontains=q) | _Q(new_value__icontains=q)
                 | _Q(created_by__username__icontains=q))
        qs = qs.filter(match)
        pqs = pqs.filter(match | _Q(invoice__number__icontains=q))

    qs = qs.order_by("-created_at", "-id")
    purchase_rows = _purchase_changes_for_order(order, request.user, pqs)

    if purchase_rows:
        rows = _newest_first(_decorate_order_changes(list(qs), order), purchase_rows)
    else:
        rows = qs
    paginator = Paginator(rows, 50)
    try:
        page = paginator.page(request.GET.get("page", 1))
    except (EmptyPage, PageNotAnInteger, ValueError):
        page = paginator.page(1)

    qd = request.GET.copy()
    qd.pop("page", None)

    return render(request, "operating/order_changes.html", {
        "order": order,
        "page_obj": page,
        "paginator": paginator,
        "changes": (list(page.object_list) if purchase_rows
                    else _decorate_order_changes(list(page.object_list), order)),
        "filter_qs": qd.urlencode(),
        "filters": {"action": action, "from": date_from, "to": date_to, "q": q},
    })


# ---------------------------------------------------------------------------
# Customer card partial — full HTMX flow.
# Single endpoint that handles GET (refresh) + POST (mutations) and always
# returns the rendered card HTML so HTMX can swap it into the page without
# any client-side reload.
# ---------------------------------------------------------------------------
@login_required
def order_customer_card_view(request, pk):
    from .models import Order
    from crm.models import Contact, Company
    from accounting.services_accounts import (
        get_or_create_current_account_for_order, post_order_movement, reverse_order_movement,
    )

    order = get_object_or_404(Order, pk=pk)
    member = getattr(request.user, "member", None)

    def _save_current_account_link(prev_current_account_id):
        """After contact/company on the order changed, re-resolve the current account
        and move the order_sale movement to the new account."""
        try:
            new_current_account = get_or_create_current_account_for_order(order, member=member)
            if new_current_account and order.current_account_id != new_current_account.pk:
                order.current_account = new_current_account
                order.save(update_fields=["current_account", "updated_at"])
            if new_current_account:
                post_order_movement(order, member=member)
            elif order.current_account_id:
                reverse_order_movement(order)
                order.current_account = None
                order.save(update_fields=["current_account", "updated_at"])
        except Exception:
            pass

    mode = "view"
    create_error = None

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        # A web order came from the customer themselves: whose it is
        # stays, and so does who pays: the person, never their company.
        # The delivery details can still change.
        if order.web_client_id and action in {"switch", "clear", "create_customer", "charge_to"}:
            return HttpResponse(status=403)

        # ── Switch to an existing customer ───────────────────
        if action == "switch":
            ctype = (request.POST.get("customer_type") or "").strip()
            try:
                cpk = int(request.POST.get("customer_pk") or 0)
            except (TypeError, ValueError):
                cpk = 0
            prev_current_account_id = order.current_account_id
            fields_changed = ["contact", "company", "web_client",
                              "is_guest_order", "charge_contact_personally",
                              "updated_at"]
            # Clear all customer linkages first so the swap is atomic.
            # A new customer starts on the default charge (their company,
            # if they are filed under one); the card then offers the choice.
            order.contact = None
            order.company = None
            order.web_client = None
            order.is_guest_order = False
            order.charge_contact_personally = False
            if ctype == "contact" and cpk:
                order.contact = get_object_or_404(Contact, pk=cpk)
            elif ctype == "company" and cpk:
                order.company = get_object_or_404(Company, pk=cpk)
            elif ctype == "web_client" and cpk:
                from authentication.models import WebClient
                order.web_client = get_object_or_404(WebClient, pk=cpk)
            elif ctype == "guest":
                order.is_guest_order = True
            order.save(update_fields=fields_changed)
            _save_current_account_link(prev_current_account_id)
            # Picked: the card shows them, as the order form folds its step.
            mode = "view"

        # ── Clear linked customer ────────────────────────────
        elif action == "clear":
            prev_current_account_id = order.current_account_id
            order.contact = None
            order.company = None
            order.charge_contact_personally = False
            order.save(update_fields=["contact", "company",
                                      "charge_contact_personally", "updated_at"])
            _save_current_account_link(prev_current_account_id)
            mode = "edit"

        # ── Charge the contact's company, or the contact personally ──
        # Offered only for a contact filed under a company. A split
        # order's halves are one order to the person taking it, so every
        # half with this contact follows, each in its own book.
        elif action == "charge_to" and order.contact_id and order.contact.company_id:
            personally = (request.POST.get("charge_to") or "").strip() == "contact"
            halves = [order]
            if order.split_group:
                halves = list(Order.objects.filter(
                    split_group=order.split_group, contact_id=order.contact_id))
            for half in halves:
                if half.charge_contact_personally == personally:
                    continue
                half.charge_contact_personally = personally
                half.save(update_fields=["charge_contact_personally", "updated_at"])
                try:
                    own_book = half.current_account.book if half.current_account_id else None
                    account = get_or_create_current_account_for_order(
                        half, member=member, book=own_book)
                    if account and half.current_account_id != account.pk:
                        half.current_account = account
                        half.save(update_fields=["current_account", "updated_at"])
                    if account:
                        post_order_movement(half, member=member)
                except Exception:
                    pass
            mode = "view"

        # ── Inline field edit on the linked contact/company ──
        elif action == "update_field":
            from django.contrib.postgres.fields import ArrayField as _ArrayField
            field = (request.POST.get("field") or "").strip()
            value = (request.POST.get("value") or "").strip()
            target = order.contact or order.company
            allowed = {
                "contact": {"name", "job_title", "email", "phone", "address", "country"},
                "company": {"name", "email", "phone", "address", "country", "website"},
            }
            if target:
                kind = "contact" if order.contact_id else "company"
                if field in allowed[kind]:
                    # email / phone are ArrayField on both models — store as
                    # a single-item list so the existing display logic shows it.
                    try:
                        model_field = target.__class__._meta.get_field(field)
                        if isinstance(model_field, _ArrayField):
                            setattr(target, field, [value] if value else [])
                        else:
                            setattr(target, field, value)
                        target.save(update_fields=[field])
                    except Exception:
                        pass
                    # If the contact's name changed AND the current account was named
                    # after it, keep the current account label in sync. Safe / cheap.
                    if field == "name" and order.current_account_id:
                        try:
                            order.current_account.name = value or order.current_account.name
                            order.current_account.save(update_fields=["name"])
                        except Exception:
                            pass
            mode = "edit"

        # ── Inline delivery-address edit (order-level) ──────
        elif action == "update_delivery":
            field = (request.POST.get("field") or "").strip()
            value = (request.POST.get("value") or "").strip()
            allowed = {"delivery_address_title", "delivery_address",
                       "delivery_city", "delivery_country", "delivery_phone"}
            if field in allowed:
                setattr(order, field, value)
                order.save(update_fields=[field, "updated_at"])
            mode = "edit"

        # ── Inline guest field edit ──────────────────────────
        elif action == "update_guest":
            field = (request.POST.get("field") or "").strip()
            value = (request.POST.get(field) or "").strip() or None
            if field in {"guest_first_name", "guest_last_name",
                          "guest_email", "guest_phone"}:
                setattr(order, field, value)
                order.save(update_fields=[field, "updated_at"])
            mode = "edit"

        # ── A new customer, made and linked ──────────────────────
        # The order form's "create new" panel, on the card: a person (and
        # the company they work for, found or made) or a company, reached
        # from a search that found nothing (crm.views.create_quick_customer).
        elif action == "create_customer":
            from django.utils.translation import gettext as _g
            from crm.models import DuplicateName
            from crm.views import create_quick_customer
            kind = "company" if request.POST.get("kind") == "company" else "contact"
            name = (request.POST.get("name") or "").strip()
            model = Company if kind == "company" else Contact
            duplicate = (_g("A company named %(name)s already exists — search for it and link it instead.")
                         if kind == "company" else
                         _g("A contact named %(name)s already exists — search for it and link it instead."))
            if not name:
                mode = "create"
            elif model(name=name).name_is_taken():
                # Made with no city or country: a twin is one of this name
                # with neither (crm.models.UniqueNameMixin).
                create_error = duplicate % {"name": name}
                mode = "create"
            else:
                prev_current_account_id = order.current_account_id
                try:
                    customer = create_quick_customer(
                        kind=kind, name=name,
                        phone=(request.POST.get("phone") or "").strip(),
                        email=(request.POST.get("email") or "").strip(),
                        address=(request.POST.get("address") or "").strip(),
                        company=(request.POST.get("company") or "").strip(),
                    )
                except DuplicateName:
                    create_error = duplicate % {"name": name}
                    mode = "create"
                else:
                    order.contact = customer if kind == "contact" else None
                    order.company = customer if kind == "company" else None
                    order.charge_contact_personally = False
                    order.save(update_fields=["contact", "company",
                                              "charge_contact_personally", "updated_at"])
                    _save_current_account_link(prev_current_account_id)
                    mode = "view"

    elif request.method == "GET":
        mode = request.GET.get("mode") or "view"

    # Re-fetch order to ensure related .current account, .contact etc. are fresh
    # for the template (the snapshot used by HTMX swap is independent of
    # whatever client mode toggle was in effect when the form fired).
    order = get_object_or_404(Order, pk=pk)
    response = render(request, "operating/partials/_customer_card.html", {
        "order": order,
        "cust_card_mode": mode,
        "cust_card_error": create_error,
        "cust_card_posted": request.POST if create_error else {},
    })
    if request.method == "POST" and request.POST.get("action") == "charge_to":
        # The account, its balance and the order's currency are shown
        # elsewhere on the page too; all of them just changed.
        response["HX-Refresh"] = "true"
    return response


def base_currency_facts(book=None):
    """The book's own currency, for a form that prices before it knows the
    customer's. Replaced the moment one is picked (customer_currency)."""
    from django.conf import settings as _s
    from accounting.models import CurrencyCategory
    from accounting.services_accounts import new_customer_currency

    code = getattr(_s, "BASE_CURRENCY_CODE", "USD")
    cur = CurrencyCategory.objects.filter(code=code).first()
    catalog_symbol = cur.symbol if (cur and cur.symbol) else "$"
    # The form STARTS in the currency the book trades in — a branch that
    # charges in tenge opens its order form in tenge, before any customer
    # is picked — while catalogue prices stay in the deployment's currency
    # and are converted from it (catalog_currency_*).
    start = new_customer_currency(book) if book is not None else cur
    start_code = start.code if start is not None else code
    return {"base_currency_code": start_code,
            "base_currency_symbol": ((start.symbol or start.code) if start is not None
                                     else catalog_symbol),
            "base_is_reporting": start_code == code,
            "catalog_currency_code": code,
            "catalog_currency_symbol": catalog_symbol,
            # What the book sells in, kept apart from base_currency_* (an
            # edit restates those as the order's): a cost read in the
            # catalogue's currency is shown in it too, in brackets.
            "trading_currency_code": start_code,
            "trading_currency_symbol": ((start.symbol or start.code) if start is not None
                                        else catalog_symbol),
            # What a customer made on the form can be billed in, and what
            # one starts on: the currency this book opens customers in.
            "currencies": CurrencyCategory.objects.order_by("code"),
            "new_customer_currency_code": (new_customer_currency(book).code
                                           if book is not None else code),
            # What one unit of the book's currency is worth in each other
            # one today, so a catalogue price in dollars can be offered in
            # the customer's currency instead of as the same bare number.
            "currency_rates_json": json.dumps(_rates_from_base(code))}


def _rates_from_base(code):
    """{currency code: units of it per one unit of `code`, today} — the
    rates the order form converts a dollar price with. A currency nobody
    can rate today is left out, and its prices are not converted."""
    from accounting.models import CurrencyCategory
    from accounting.services import get_exchange_rate

    rates = {}
    for other in CurrencyCategory.objects.values_list("code", flat=True):
        if other == code:
            rates[other] = 1.0
            continue
        rate = get_exchange_rate(code, other)
        if rate:
            rates[other] = float(rate)
    return rates


def _base_currency_symbol():
    """The symbol for figures the BOOK holds — what everything converts to."""
    from django.conf import settings as _s
    from accounting.models import CurrencyCategory

    code = getattr(_s, "BASE_CURRENCY_CODE", "USD")
    cur = CurrencyCategory.objects.filter(code=code).first()
    return (cur.symbol if (cur and cur.symbol) else "$")


def build_order_print_rows(order):
    """The decorated line rows an order prints, and what they come to.

    Pulled out of OrderPrint so the combined sheet (several orders on one
    page — OrderPrintCombined) builds its lines through this same rule:
    the half-up rounding InvoiceItem.compute uses, the variant and
    goods-type wording the packing list uses, the same pack counting. A
    line has to read identically whether it is printed alone or beneath
    two other orders'.

    Returns (rows, total, total_quantity, pack_ids). The packs come back
    as the SET of roll ids rather than a count, so a caller merging
    orders unions them: one physical pack scanned onto two lines is one
    pack, and adding counts would call it two.
    """
    from decimal import Decimal, ROUND_HALF_UP

    # Physical packs scanned for this order (a "stock item"/roll for fabric,
    # but the goods aren't only fabric — the printed document calls
    # them packs), per line and in total. Consumed reservations count
    # too: on a shipped order those ARE the packs that went out. The
    # same pack scanned twice on one line is still one physical
    # pack, hence the sets.
    packs_by_item, all_pack_ids = {}, set()
    for r in order.stock_reservations.values("order_item_id", "stock_item_id"):
        all_pack_ids.add(r["stock_item_id"])
        if r["order_item_id"]:
            packs_by_item.setdefault(r["order_item_id"], set()).add(r["stock_item_id"])

    items = []
    total = Decimal("0.00")
    total_qty = Decimal("0")
    # The variant's attributes are a M2M, so they are prefetched
    # rather than joined — one extra query for the order, not one per
    # line. Same shape _pack_roll_rows uses. So are the photos each line
    # prints (line_gallery).
    attr_values = "product_variant_attribute_values__product_variant_attribute"
    for it in (order.items.all()
               .select_related("product", "product__category", "product_variant")
               .prefetch_related(f"product_variant__{attr_values}",
                                 "product__files", "product_variant__files")):
        qty = it.quantity or Decimal("0")
        price = it.price or Decimal("0")
        # Half up, matching InvoiceItem.compute — an order line and
        # the invoice raised from it must not differ by a cent.
        line_total = (qty * price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP)
        it.line_total_calc = line_total
        it.pack_count = len(packs_by_item.get(it.pk, ()))
        # What the quantity is counted in ("m") and what its packs are
        # ("rolls"), both facts of the product — see marketing/units.py.
        it.unit_short = it.product.unit_short
        it.pack_type = it.product.pack_type
        # Loose stock comes off a shelf, not out of a container: the line
        # prints its quantity and no pack count, and adds none to the foot.
        if not units.counts_packs(it.pack_type):
            all_pack_ids -= packs_by_item.get(it.pk, set())
            it.pack_count = 0
        it.pack_noun = units.pack_noun(it.pack_type, it.pack_count)
        # What KIND of goods the line is ("Fabric"). Same helper the
        # packing list and the invoice print use, so a customer
        # holding all three documents reads the same word. Its "-"
        # for an unclassified product becomes None here: the packing
        # list has a column to fill, this layout has a line it can
        # simply leave out.
        label = _product_group_label(it.product)
        it.product_group_label = None if label == "-" else label
        # Which variant, by NAME ("Bej-Gümüş") rather than by the
        # SKU the row used to show: MRK00061 tells a customer
        # nothing about the colour they ordered. Same helper, and so
        # the same word, as the packing list's variant column.
        variant = _variant_label(
            it.product_variant if it.product_variant_id else None)
        it.variant_label = None if variant == "-" else variant
        # The product's own SKU and the variant's are read straight off
        # the row in the template — each has a column of its own, so a
        # mill-coded product printing "MT-3016" under both Product and
        # SKU is the column doing its job, not the repetition it was
        # when the two sat on one line.
        items.append(it)
        total += line_total
        total_qty += qty
    # Delivery, a discount: in the total, and printed as their own rows
    # under this order's lines (order_print.html walks
    # g.order.adjustments). Without them the sheet and the invoice
    # raised from the same order would quote the customer two figures.
    total += order.adjustments_total()
    if total < 0:
        total = Decimal("0.00")
    return items, total, total_qty, all_pack_ids


def order_print_shelves(order, items):
    """An order's print rows under the warehouse their rolls are picked
    from — the rows build_order_print_rows made, cut by the warehouse of
    each line's reserved rolls. Returns (shelves, has_rolls); has_rolls
    is False when nothing is reserved yet, and the sheet then prints no
    warehouse headings at all.

    A line whose rolls stand in two warehouses prints under each with
    that warehouse's meters and rolls, but only when those meters make up
    the line exactly: a line typed by hand, or picked short, has meters no
    warehouse accounts for, so it prints whole under the warehouse holding
    most of it. Split amounts round like the whole line does, the last
    piece taking what is left, so the pieces add up to it to the cent. A
    line with nothing reserved closes the sheet, under no warehouse.

    The meters no reserved roll covers, on a line a supplier purchase
    still on order brings in (attach_line_purchases — the same rolls the
    order page draws in purple), print as their own row under "On the
    way", after the warehouses: its quantity marked ≈, its rolls the
    plan's guess. Without it the sheet printed 185 m beside the 4 rolls
    holding 113 of them. The purchase is not named: this sheet goes to
    the customer, and the supplier's paperwork is not theirs."""
    from decimal import Decimal, ROUND_HALF_UP
    from types import SimpleNamespace

    attach_line_purchases(items, order.supplier_purchases.exclude(status="cancelled")
                          .select_related("intake_warehouse"))

    held = {}
    for r in (order.stock_reservations.filter(order_item__isnull=False)
              .values("order_item_id", "stock_item_id", "quantity",
                      "stock_item__product__warehouse_id",
                      "stock_item__product__warehouse__name")):
        per = held.setdefault(r["order_item_id"], {})
        wh = per.setdefault(r["stock_item__product__warehouse_id"],
                            [r["stock_item__product__warehouse__name"] or "", set(), Decimal("0")])
        wh[1].add(r["stock_item_id"])
        wh[2] += r["quantity"] or Decimal("0")

    shelves = {}
    EXPECTED = "expected"

    def shelf(key, name):
        return shelves.setdefault(key, SimpleNamespace(name=name, rows=[], rolls=set(),
                                                       expected=key == EXPECTED,
                                                       expected_rolls=0))

    for it in items:
        per = held.get(it.pk) or {}
        qty = it.quantity or Decimal("0")
        coming = qty - sum((w[2] for w in per.values()), Decimal("0"))
        if it.expected_rolls and coming > 0:
            # Each warehouse's held meters, then what is on its way.
            pieces = [(key, name, rolls, meters)
                      for key, (name, rolls, meters) in sorted(per.items(), key=lambda kv: kv[1][0])]
            pieces.append((EXPECTED, "", None, coming))
            spent = Decimal("0.00")
            for n, (key, name, rolls, meters) in enumerate(pieces, start=1):
                amount = (it.line_total_calc - spent if n == len(pieces) else
                          (meters * (it.price or Decimal("0"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                spent += amount
                s = shelf(key, name)
                if rolls is None:
                    count = len(it.expected_rolls) if units.counts_packs(it.pack_type) else 0
                    s.expected_rolls += count
                else:
                    count = len(rolls) if units.counts_packs(it.pack_type) else 0
                    s.rolls |= rolls
                s.rows.append(SimpleNamespace(item=it, quantity=meters, amount=amount,
                                              pack_count=count, expected=rolls is None,
                                              pack_noun=units.pack_noun(it.pack_type, count)))
            continue
        whole = SimpleNamespace(item=it, quantity=qty, amount=it.line_total_calc,
                                pack_count=it.pack_count, pack_noun=it.pack_noun)
        if not per:
            shelf(None, "").rows.append(whole)
            continue
        if len(per) == 1 or sum(w[2] for w in per.values()) != qty:
            key = max(per, key=lambda k: per[k][2])
            s = shelf(key, per[key][0])
            s.rows.append(whole)
            for w in per.values():
                s.rolls |= w[1]
            continue
        pieces = sorted(per.items(), key=lambda kv: kv[1][0])
        spent = Decimal("0.00")
        for n, (key, (name, rolls, meters)) in enumerate(pieces, start=1):
            amount = (it.line_total_calc - spent if n == len(pieces) else
                      (meters * (it.price or Decimal("0"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            spent += amount
            s = shelf(key, name)
            s.rows.append(SimpleNamespace(item=it, quantity=meters, amount=amount,
                                          pack_count=len(rolls),
                                          pack_noun=units.pack_noun(it.pack_type, len(rolls))))
            s.rolls |= rolls

    ordered = sorted((s for k, s in shelves.items() if k not in (None, EXPECTED)),
                     key=lambda s: s.name)
    for key in (EXPECTED, None):
        if key in shelves:
            ordered.append(shelves[key])
    for s in ordered:
        s.roll_count = s.expected_rolls if s.expected else len(s.rolls)
    return ordered, bool(held) or EXPECTED in shelves


def expected_roll_count(shelves):
    """The rolls the sheet's "On the way" rows say are coming — the
    plan's guess, added to the foot's count of rolls in hand so the foot
    adds up the rows above it (the foot then prints it ≈)."""
    return sum(s.roll_count for s in shelves if s.expected)


def order_print_totals_units(items, pack_count):
    """The unit and pack noun the foot of an order's lines prints.

    Only when every line shares them: meters and pieces added together
    are a number with no unit, and printing "m" after it would say
    otherwise. Mixed packs fall back to the generic "packs".
    """
    unit_set = {it.unit_short for it in items}
    pack_set = {it.pack_type for it in items
                if it.pack_count or getattr(it, "expected_rolls", None)}
    return {
        "order_total_unit": unit_set.pop() if len(unit_set) == 1 else "",
        "order_total_pack_noun": (units.pack_noun(pack_set.pop(), pack_count)
                                  if len(pack_set) == 1 else
                                  ngettext("pack", "packs", pack_count)),
    }


def order_has_delivery_info(order):
    """Whether this order carries an address worth printing.

    Drives the Customer/Delivery card layout: show only the side(s)
    that have real data instead of a "No customer attached" /
    "No delivery address" placeholder on a printed document.
    """
    return bool(
        (order.delivery_address or "").strip()
        or (order.delivery_city or "").strip()
        or (order.billing_address or "").strip()
    )


@method_decorator(login_required, name="dispatch")
class OrderPrint(DetailView):
    """The order as a PDF, rendered from the printable template.

    Served inline, so it opens in a tab the way the packing list does.
    It is WeasyPrint that renders it — the CSS engine lays out the cards
    and the table, which is why the design can go on living in HTML.
    (xhtml2pdf was tried years ago and could not: it scattered the blocks
    down the page and spilled onto a second sheet.)

    ?html=1 serves the page itself, which is how you work on the design,
    and is also what a host with no Pango libraries falls back to — see
    erp.pdf_render.document_response."""
    model = Order
    template_name = "operating/order_print.html"
    context_object_name = "order"

    def get_context_data(self, **kwargs):
        from accounting.services_accounts import brand_name_for, house_address_lines
        ctx = super().get_context_data(**kwargs)
        order = self.object
        # A split order prints whole from either half, for whoever may
        # open that half — the order page shows them every half's lines
        # and the one total, and the sheet must not quote them less.
        from .split_orders import split_halves
        halves = split_halves(order)
        if len(halves) > 1:
            ctx.update(combined_print_context(halves, self.request))
            ctx["is_pdf"] = True
            return ctx
        # Who the document signs as: the order's own print header, else
        # the ledger book's brand name. Resolved here rather than in the
        # template so the printed order, its Excel and the invoice
        # raised from it all go through one rule.
        ctx["brand_line"] = brand_name_for()
        ctx["house_address"] = house_address_lines()
        items, total, total_qty, pack_ids = build_order_print_rows(order)
        # A single group, so the template walks the same loop the
        # combined sheet walks — see OrderPrintCombined. `combined` is
        # what puts a heading above each group; one order needs none.
        shelves, has_rolls = order_print_shelves(order, items)
        ctx["order_groups"] = [{"order": order, "items": items,
                                "shelves": shelves, "has_rolls": has_rolls}]
        ctx["order_items"] = items
        ctx["order_total"] = total
        ctx["order_currency_symbol"] = order.currency_symbol
        ctx["order_total_quantity"] = total_qty
        coming = expected_roll_count(shelves)
        ctx["order_total_packs"] = len(pack_ids) + coming
        ctx["order_total_packs_estimated"] = bool(coming)
        ctx.update(order_print_totals_units(items, len(pack_ids) + coming))
        ctx["is_pdf"] = True   # template can strip JS auto-print when rendering for PDF
        ctx["has_customer_info"] = bool(order.contact_id or order.company_id or order.web_client_id)
        ctx["has_delivery_info"] = order_has_delivery_info(order)
        from .order_balance import order_balances
        ctx["order_balances"] = order_balances(
            [order], {order.pk: total}, getattr(self.request.user, "member", None))
        return ctx

    def render_to_response(self, context, **response_kwargs):
        from erp.download_names import client_filename
        from erp.pdf_render import document_response, thumbnail_hook

        order = self.object
        return document_response(
            self.request, self.template_name,
            apply_print_choices(self.request, dict(context)),
            client_filename(order.client_name(),
                            f"order_{order.order_number or order.pk}.pdf"),
            image_hook=thumbnail_hook)


def print_choices(request):
    """What the Print button's menu asked for, as (white_label, balance).

    A click on the button itself prints with the business's name and the
    customer's balance; the chevron's menu (components/_label_print_menu)
    adds ?white_label=1 for a sheet with no name on it, or ?balance=0 for
    one without the balance. Shared by the printed sheet and its Excel."""
    return bool(request.GET.get("white_label")), request.GET.get("balance") != "0"


def apply_print_choices(request, ctx):
    """`ctx` as print_choices says the sheet should print."""
    white_label, balance = print_choices(request)
    if white_label:
        ctx["white_label"] = True
        ctx["brand_line"] = ""
    if not balance:
        ctx["order_balances"] = []
    return ctx


def select_combined_orders(request):
    """The orders a combined document is being asked for, or a refusal.

    Returns (orders, None) or (None, response). Shared by the printable
    sheet and its Excel — the two are one document in two formats, and a
    rule enforced in only one of them is not a rule. The refusals:

      * nothing picked, or nothing that parses as an id;
      * an id that matches no order — printing two of the three asked
        for would put a wrong total on a document handed to a customer;
      * more than one customer, or an order with nobody attached: one
        sheet is addressed to one customer, and the orders are named by
        id in a URL anyone can retype;
      * a book the viewer is not assigned to. This is the rule
        book_guarded applies to an order page, asked here per order
        because a combined sheet may legitimately span books.
    """
    from django.utils.translation import gettext as _
    from accounting.services_accounts import member_can_use_book

    ids, seen = [], set()
    for part in (request.GET.get("ids") or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) not in seen:
            seen.add(int(part))
            ids.append(int(part))
    if not ids:
        return None, HttpResponseBadRequest(_("Pick at least one order."))

    orders = list(
        Order.objects.filter(pk__in=ids)
        .select_related("contact", "company", "web_client", "current_account", "current_account__book")
        .order_by("order_date", "pk")
    )
    if len(orders) != len(ids):
        raise Http404("No such order.")

    who = {(o.contact_id, o.company_id, o.web_client_id) for o in orders}
    if len(who) > 1 or who == {(None, None, None)}:
        return None, HttpResponseBadRequest(
            _("A combined sheet covers one customer's orders."))

    member = getattr(request.user, "member", None)
    for o in orders:
        book = o.current_account.book if o.current_account_id else None
        if book is not None and not member_can_use_book(member, book):
            raise Http404("No such order.")

    return orders, None


class OrderPrintCombined(LoginRequiredMixin, View):
    """Several of one customer's orders on a single printable sheet.

    The same document OrderPrint produces — same header, same customer
    block, same four columns — with the chosen orders' lines run under
    one another beneath a heading each, and ONE grand total at the foot.
    Picked from the contact page, which is where a customer's whole
    order history is listed.

    It records NOTHING. No invoice is raised and no ledger row written:
    the receivable already sits on each order (post_order_movement puts
    it there the moment the order is saved), so a document that posted
    again would claim the same money twice. This is a sheet to hand the
    customer, not a second claim on them.

    That is also what lets it cross books. An Invoice belongs to exactly
    one book because its money does; this belongs to none, so Ergene's
    order and Laleli's can be read on one page while their receivables
    stay in the two ledgers they belong to.
    """

    def get(self, request):
        from erp.download_names import client_filename
        from erp.pdf_render import document_response, thumbnail_hook

        orders, refusal = select_combined_orders(request)
        if refusal is not None:
            return refusal
        ctx = apply_print_choices(request, combined_print_context(orders, request))
        order = ctx["order"]
        return document_response(request, "operating/order_print.html", ctx,
                                 client_filename(order.client_name(),
                                                 f"orders_{order.order_number or order.pk}.pdf"),
                                 image_hook=thumbnail_hook)


def combined_print_context(orders, request=None):
    """What the combined sheet prints for `orders`: their lines under a
    heading each and one grand total. OrderPrintCombined's, and also a
    split order's own print — the halves are one order, so either half
    prints all of it (see split_orders). `request` is whose books the
    balance counts (operating.order_balance)."""
    from decimal import Decimal
    from accounting.services_accounts import brand_name_for, house_address_lines

    groups, items = [], []
    total, total_qty, pack_ids = Decimal("0.00"), Decimal("0"), set()
    coming = 0
    # One sheet, one total — so it has to be in ONE currency. Orders
    # for the same customer usually share theirs; where they don't
    # (an order raised before orders carried one is dollars, a newer
    # one may be euros) the sheet totals in base, which is what the
    # book records anyway, and says so rather than adding the two.
    base_total = Decimal("0.00")
    codes = {o.currency_code for o in orders}
    totals = {}
    for o in orders:
        rows, o_total, o_qty, o_packs = build_order_print_rows(o)
        totals[o.pk] = o_total
        shelves, has_rolls = order_print_shelves(o, rows)
        groups.append({"order": o, "items": rows, "shelves": shelves, "has_rolls": has_rolls})
        coming += expected_roll_count(shelves)
        items.extend(rows)
        total += o_total
        base_total += o.to_base(o_total)
        total_qty += o_qty
        # Union, not a sum: an order's pack set may overlap another's
        # only if the same roll went out twice, which it cannot — but
        # unioning is what makes the total a count of PACKS rather
        # than a count of scans, the same way it does within an order.
        pack_ids |= o_packs

    # The customer block is one block for the whole sheet. Which
    # order fills it matters only for the address: the customer is
    # the same on all of them (checked above), but an older order's
    # address is where a past delivery went, not where these goods
    # are going. So: the most recent order carrying an address, and
    # the most recent order at all when none of them do.
    primary = next((o for o in reversed(orders) if order_has_delivery_info(o)),
                   orders[-1])

    # The span the header prints. Undated orders are left out of it
    # rather than emptying it: Postgres sorts NULLs last, so one
    # order saved without a date would otherwise become the range's
    # end and print nothing at all.
    dates = [o.order_date for o in orders if o.order_date]

    from .split_orders import combined_number
    from .order_balance import order_balances
    return {
        "order": primary,
        "combined": True,
        "combined_orders": orders,
        "combined_label": combined_number(orders),
        "combined_from": dates[0] if dates else None,
        "combined_to": dates[-1] if dates else None,
        "order_groups": groups,
        "order_items": items,
        "order_total": total if len(codes) == 1 else base_total,
        "order_currency_symbol": (primary.currency_symbol if len(codes) == 1
                                  else _base_currency_symbol()),
        "combined_mixed_currency": sorted(codes) if len(codes) > 1 else None,
        "order_total_quantity": total_qty,
        "order_total_packs": len(pack_ids) + coming,
        "order_total_packs_estimated": bool(coming),
        **order_print_totals_units(items, len(pack_ids) + coming),
        "brand_line": brand_name_for(),
        "house_address": house_address_lines(),
        "has_customer_info": bool(primary.contact_id or primary.company_id
                                  or primary.web_client_id),
        "has_delivery_info": order_has_delivery_info(primary),
        "order_balances": order_balances(
            orders, totals, getattr(getattr(request, "user", None), "member", None)),
    }


def save_order_adjustments(order, raw):
    """Replace `order`'s adjustment lines from the form's JSON.

    `raw` is what the form posts as adjustments_json: a list of
    {"label", "amount"}. A row with no label or a zero amount is dropped
    — the form leaves an empty pair behind whenever someone clicks Add
    and thinks better of it, and a blank ₺0.00 line on an invoice is
    worse than no line.

    Replaced wholesale rather than matched up row by row: these are two
    small fields with no history of their own, and the alternative is an
    id round-trip that can only go wrong. `None` means the form did not
    carry the field at all (an older page, another endpoint), which must
    leave what the order already has alone — not silently clear it.
    """
    from decimal import Decimal, InvalidOperation

    if raw is None:
        return
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            return
    if not isinstance(raw, list):
        return

    rows = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        label = (entry.get("label") or "").strip()[:120]
        try:
            amount = Decimal(str(entry.get("amount") or "0").replace(",", "."))
        except (InvalidOperation, ValueError):
            continue
        amount = amount.quantize(Decimal("0.01"))
        if not label or amount == 0:
            continue
        rows.append((label, amount))

    from .audit import log_adjustments
    before = [(a.label, a.amount) for a in order.adjustments.order_by("position", "pk")]
    order.adjustments.all().delete()
    OrderAdjustment.objects.bulk_create([
        OrderAdjustment(order=order, label=label, amount=amount, position=i)
        for i, (label, amount) in enumerate(rows)
    ])
    log_adjustments(order, before, rows)


def _pending_new_customer(request):
    """The new customer the order form is carrying, or None.

    The form's "create new" panel no longer writes to CRM on its own; it
    posts `new_customer_json` and the customer is made with the order.
    """
    raw = request.POST.get("new_customer_json")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    name = (data.get("name") or "").strip()
    if not name:
        return None
    return {
        "name": name,
        "phone": (data.get("phone") or "").strip(),
        "email": (data.get("email") or "").strip(),
        "address": (data.get("address") or "").strip(),
        # The company a new contact works for, by name. Made with the
        # contact (or found, if CRM already has it) and linked to it.
        "company": (data.get("company") or "").strip(),
        # The currency their new account is opened in (a code). Not a
        # CRM field — OrderCreate.post takes it off before the record is
        # made and hands it to the account instead.
        "currency": (data.get("currency") or "").strip().upper(),
    }


def _new_customer_currency_clash(new_customer, currency, groups):
    """Why a new contact can't be billed in `currency`, or None.

    The contact is new, but the company they are linked to may not be:
    one CRM already has can hold an account in these books, and the order
    goes on that account. If it has transactions in another currency it
    can't be moved, and the prices typed in `currency` would be read as
    that one — so the save is refused rather than quietly billed wrong.
    An account with no transactions is simply moved over, as a split does.
    """
    from accounting.services_accounts import existing_customer_account
    name = new_customer.get("company")
    company = name and Company.objects.here().filter(name__iexact=name).order_by("pk").first()
    if not company:
        return None
    for book, _lines in groups:
        account = existing_customer_account(book=book, company=company, currency=currency)
        if (account and account.default_currency_id != currency.pk
                and account.currency_is_locked):
            from django.utils.translation import gettext as _
            return _("%(company)s is billed in %(account_currency)s in %(book)s and "
                     "already has transactions, so this order can't be in "
                     "%(currency)s. Pick %(account_currency)s instead.") % {
                "company": company.name, "book": book.name,
                "account_currency": account.default_currency.code,
                "currency": currency.code,
            }
    return None


# Behind the sign-in like every other order page: served open, the form
# handed out the book names, the product search and the roll list to
# anyone who asked.
@method_decorator(login_required, name="dispatch")
class OrderCreate(View):
    """The one place an order is created, wearing either of two faces.

    A page (book in the URL) and a drawer (htmx, book in ?book=) render
    the SAME partial from the SAME context. Neither knows anything the
    other does not: whatever tells them which book they are in is settled
    here, once, before either is rendered — so a third way in later needs
    to supply the book and nothing else.

    The book matters because every line that names no book of its own is
    filed under it. Getting it from `request.book` alone worked for the
    page and silently gave the drawer the member's default book instead
    of the one they were looking at.
    """

    page_template = "operating/create_order_page.html"
    partial_template = "operating/partials/create_order_form.html"

    def get(self, request):
        self._settle_book(request)
        form = OrderForm()
        template = (self.partial_template
                    if request.headers.get("HX-Request") else self.page_template)
        return render(request, template, {
            "form": form,
            "deposit_cash_boxes": _deposit_cash_boxes(),
            **base_currency_facts(getattr(request, "book", None)),
        })

    def _settle_book(self, request):
        """Put the book this form is being opened in on the request, so the
        `current_book` context processor — and through it the form's hidden
        book field — answers the same for both faces.

        `request.book` is already set when the URL named one (the page,
        through book_scoped). A drawer has no URL of its own to name it, so
        it sends ?book=; checked against the member's assignments, because
        it arrives from the browser and may claim anything. Falling through
        leaves current_book to its own default, which is the right answer
        for a caller that genuinely has no book in mind.
        """
        if getattr(request, "book", None) is not None:
            return
        asked = (request.GET.get("book") or "").strip()
        if not asked.isdigit():
            return
        from accounting.services_accounts import member_books
        member = getattr(request.user, "member", None)
        book = member_books(member).filter(pk=int(asked)).first()
        if book is not None:
            request.book = book

    def post(self, request):
        form = OrderForm(request.POST)

        customer_pk = request.POST.get("customer_pk")
        customer_type = request.POST.get("customer_type")
        # A customer typed into the form's "create new" panel. Not a CRM
        # record yet: it is made below, with the order, so abandoning the
        # form leaves nothing behind.
        new_customer = _pending_new_customer(request)
        new_currency = None
        if new_customer:
            from accounting.models import CurrencyCategory
            code = new_customer.pop("currency")
            new_currency = code and CurrencyCategory.objects.filter(code=code).first() or None
        # One record per name: a company or contact already in CRM, in any
        # case, is not made again — the search above finds it to link to.
        new_kind = Company if customer_type == "company" else Contact
        if new_customer and customer_type in {"company", "contact"} and not customer_pk \
                and new_kind.objects.filter(name__iexact=new_customer["name"]).exists():
            from django.utils.translation import gettext as _
            msg = (_("A company named %(name)s already exists — search for it above and link to it instead.")
                   if new_kind is Company else
                   _("A contact named %(name)s already exists — search for it above and link to it instead.")) \
                % {"name": new_customer["name"]}
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "error": str(msg)})
            messages.error(request, msg)
            return render(request, self.page_template, {"form": OrderForm(request.POST)})

        # A customer is mandatory. An order saved without one has no current account
        # to bill, prints with a blank Customer card, and can't be fixed
        # from the order page afterwards — so refuse it at the door
        # instead of creating a record nobody can attach a client to.
        # "retail" is a valid pick (the shared Perakende current account), a CRM
        # contact/company needs its pk — or the details to make one.
        if not (customer_type == "retail"
                or (customer_type in {"contact", "company"} and (customer_pk or new_customer))):
            from django.utils.translation import gettext as _
            msg = _("Pick a customer before saving the order.")
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "error": str(msg)})
            messages.error(request, msg)
            return render(request, self.page_template, {"form": form})

        product_json_input = request.POST.get("product_json_input")
        if product_json_input:
            try:
                product_json_input = json.loads(product_json_input)
            except json.JSONDecodeError:
                messages.error(request, "Invalid product data format.")
                return render(request, self.page_template, {"form": form})

        # Stock validation removed — orders can be placed for products
        # that exceed current stock (back-order). Catalog stock isn't
        # deducted until the order moves into a fulfilment status
        # (shipped / delivered), so insufficient stock at create time
        # is fine. UI shows an amber back-order chip as a heads-up.

        member = getattr(request.user, "member", None)
        failed_barcodes = []
        # Lines whose quantity had to come down on save because less was
        # still reservable than the form had picked.
        short_lines = []

        # Stock belongs to the book that owns its warehouse, so one
        # customer wanting goods off two books' shelves is not one order:
        # it would promise a second business's asset and bill it to the
        # first book's current account. Split the lines by the book each
        # was picked from and give every book its own order — its own
        # current account, its own reservations, its own deposit — tied
        # back together by a shared split_group.
        try:
            groups = _split_items_by_book(product_json_input or [], request, member)
            # One currency for every half, or no split at all.
            split_currency = _split_currency_at_create(
                request, member, groups, customer_type, customer_pk)
            if new_currency is not None and not customer_pk:
                clash = _new_customer_currency_clash(new_customer, new_currency, groups)
                if clash:
                    raise ValueError(clash)
                # A customer made with the order has no account anywhere
                # yet: each book's is opened in the currency picked for
                # them — the same one across a split, as a split needs.
                split_currency = new_currency
            # Retail is paid at the counter: no order without the cash
            # account the money went into.
            if customer_type == "retail":
                problem = _retail_box_problem(request, groups)
                if problem:
                    raise ValueError(problem)
        except ValueError as _e:
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "error": str(_e)})
            messages.error(request, str(_e))
            return render(request, self.page_template, {"form": form})

        if form.is_valid():
            try:
                # Only a real split gets a group id. Stamping every
                # single-book order with one would make "is this part of
                # something bigger?" un-askable.
                split_group = uuid4() if len(groups) > 1 else None
                created = []
                with transaction.atomic():
                    if new_customer and not customer_pk:
                        # Inside the transaction on purpose: an order that
                        # fails to save takes its new customer with it.
                        from crm.views import create_quick_customer
                        customer_pk = create_quick_customer(
                            kind=customer_type, **new_customer).pk
                    for book, book_items in groups:
                        _o, _stayed = self._create_one_order(
                            request,
                            book=book,
                            items=book_items,
                            notes=form.cleaned_data.get("notes") or "",
                            internal_notes=form.cleaned_data.get("internal_notes") or "",
                            customer_type=customer_type,
                            customer_pk=customer_pk,
                            split_group=split_group,
                            member=member,
                            failed_barcodes=failed_barcodes,
                            short_lines=short_lines,
                        )
                        created.append((_o, book, _stayed))

                # ── NO warehouse stock-out at create ──────────────────
                # New orders start "Açık" (Open) and reserve/deduct
                # nothing (retail orders may auto-advance to "Paketleniyor"
                # above once rolls are reserved, but that's still just a
                # reservation — no physical stock moves). Rolls are only
                # physically cut when the order is shipped (cargo info
                # entered, or the retail no-cargo confirm). See
                # views_warehouse.consume_reservations_for_order.
                if failed_barcodes:
                    messages.warning(
                        request,
                        _gettext("The order was created, but these barcodes could not be reserved — "
                                 "try again from the packing page: ") + ", ".join(failed_barcodes),
                    )
                # Saying it is the whole point: the meters were quietly
                # unavailable, and a line that silently bills less than
                # was picked is the thing this guards against.
                if short_lines:
                    from django.utils.translation import gettext as _
                    messages.warning(
                        request,
                        _("Less stock was still free than had been picked, so "
                          "these lines were reduced to what is actually held: ")
                        + ", ".join(short_lines),
                    )
                for order, _book, stayed_open in created:
                    if stayed_open:
                        from .views_warehouse import reservation_shortfall_message
                        messages.warning(
                            request,
                            _gettext("The order was created but stayed Open: ")
                            + reservation_shortfall_message(order),
                        )

                for order, book, _stayed in created:
                    self._finalise_order(request, order, book=book, member=member,
                                         split_currency=split_currency,
                                         confirm_to_customer=order is created[-1][0])

                if len(created) > 1:
                    messages.success(
                        request,
                        _split_summary_message(created),
                    )
                return redirect("operating:order_detail", pk=created[0][0].pk)
            except Exception as e:
                messages.error(request, f"Order creation failed: {e}")
                return render(request, self.page_template, {"form": form})

    def _create_one_order(self, request, *, book, items, notes, customer_type,
                          customer_pk, split_group, member, failed_barcodes,
                          short_lines=None, internal_notes=""):
        """Create ONE order, holding only the lines picked off `book`'s
        shelves. Returns (order, stayed_open).

        Everything here was the body of post() when an order could only
        ever belong to one book. It still only ever belongs to one — that
        is the whole point — so the split calls this once per book rather
        than teaching any of it to straddle two.
        """
        order = Order(notes=notes, internal_notes=internal_notes)

        # Customer — order kind is derived from WHICH customer
        # was picked, not a separate radio: a CRM contact/
        # company means a normal (B2B) order, the "retail"
        # pseudo-customer means a Perakende walk-in sale.
        order.is_retail_order = (customer_type == "retail")
        if customer_type == "contact" and customer_pk:
            try:
                order.contact = Contact.objects.get(pk=customer_pk)
            except Contact.DoesNotExist:
                pass
            order.charge_contact_personally = _charge_contact_personally(
                request, order.contact)
        elif customer_type == "company" and customer_pk:
            try:
                order.company = Company.objects.get(pk=customer_pk)
            except Company.DoesNotExist:
                pass
        elif customer_type == "retail":
            rname = request.POST.get("retail_customer_name", "").strip()
            rphone = request.POST.get("retail_customer_phone", "").strip()
            raddress = request.POST.get("retail_customer_address", "").strip()
            if rname or rphone or raddress:
                order.is_guest_order = True
                order.guest_first_name = rname
                order.guest_phone = rphone
                order.delivery_address = raddress

        # Notification opt-in — staff ticked "Send customer
        # emails for this order" in the create sidebar.
        order.notify_customer = bool(request.POST.get("notify_customer"))

        # Payment method / amount-paid fields removed from
        # the form — deposit is handled separately below as
        # a proper current account collection. We leave the fields on
        # the model alone (they stay NULL for new orders).

        # Delivery Address — CRM/B2B orders only (retail's
        # simplified name/phone/address is handled above).
        if customer_type != "retail":
            order.delivery_address_title = request.POST.get("delivery_address_title", "")
            order.delivery_address = request.POST.get("delivery_address", "")
            order.delivery_city = request.POST.get("delivery_city", "")
            order.delivery_country = request.POST.get("delivery_country", "")
            order.delivery_phone = request.POST.get("delivery_phone", "")

        order.split_group = split_group
        order.save()

        # Order Items
        for item_data in items:
            is_custom = item_data.get("is_custom_curtain", False)
            variant = _line_variant_or_404(item_data["product"])
            product = variant.product

            order_item = OrderItem.objects.create(
                order=order,
                product=product,
                product_variant=variant,
                description=item_data.get("description", ""),
                quantity=_as_line_decimal(item_data.get("quantity", 1)),
                outsourced_quantity=_outsourced_qty(item_data),
                price=_as_line_decimal(item_data.get("price", 0)),
                is_custom_curtain=is_custom,
            )

            # Custom curtain fields
            if is_custom:
                order_item.custom_width = item_data.get("custom_width") or None
                order_item.custom_height = item_data.get("custom_height") or None
                order_item.custom_pleat_type = item_data.get("custom_pleat_type") or None
                order_item.custom_pleat_density = item_data.get("custom_pleat_density") or None
                order_item.custom_mounting_type = item_data.get("custom_mounting_type") or None
                order_item.custom_wing_type = item_data.get("custom_wing_type") or None
                order_item.custom_fabric_used_meters = item_data.get("custom_fabric_used_meters") or None
                order_item.save()

            # Roll (stock item) reservations — entered right on this
            # product card instead of a later packing-scan
            # visit, for ANY order (not just Perakende). Each
            # already passed the live order_create_barcode_check
            # or was picked from the browsable roll list while
            # building the line; re-validated here for real,
            # against the just-created order_item. A bad/raced
            # barcode is skipped (never fails the whole order)
            # and surfaced as a warning below.
            for roll_data in (item_data.get("rolls") or []):
                bc = (roll_data.get("barcode") or "").strip()
                if not bc:
                    continue
                target_sku = variant.variant_sku if variant else (product.sku or "")
                # Scoped to THIS order's book. The line was tagged with
                # the shelf it was picked from, so a barcode that has
                # wandered to another book's shelf since is refused here
                # rather than quietly reserving a stranger's stock.
                roll, rerr = _lookup_roll_by_barcode_for_sku(
                    bc, target_sku, books=[book])
                if rerr:
                    failed_barcodes.append(bc)
                    continue
                raw_m = roll_data.get("quantity")
                try:
                    req_m = _PDecimal(str(raw_m)) if raw_m else None
                except Exception:
                    req_m = None
                _r, _capped, rerr = _create_roll_reservation(order, order_item, roll, req_m, request.user)
                if rerr:
                    failed_barcodes.append(bc)

            # Once this line's holds are final: the quantity says what
            # they add up to, not what the form hoped they would.
            _moved = _sync_line_to_reservations(order_item)
            if _moved and short_lines is not None:
                short_lines.append(
                    _line_short_label(order_item, _moved[0], _moved[1]))

        # Delivery, a discount — saved with the goods, because the
        # snapshot and the ledger movement that _finalise_order takes
        # next both have to include them.
        save_order_adjustments(order, request.POST.get("adjustments_json"))

        # Generate QR code
        generate_machine_qr_for_order(order)

        # Orders with rolls reserved right on the create form
        # skip the manual "Paketleniyor" scan step. The funnel's
        # packaging gate requires FULL meter coverage; when the
        # picked rolls don't cover the ordered quantities the
        # order simply stays "Açık" and we tell the user below.
        order_stayed_open = False
        if order.stock_reservations.filter(consumed=False).exists():
            from .views_warehouse import apply_order_status_change
            _adv_ok, _adv_code = apply_order_status_change(order, "packaging", user=member)
            order_stayed_open = (not _adv_ok and _adv_code == "insufficient_reservation")

        return order, order_stayed_open

    def _finalise_order(self, request, order, *, book, member, split_currency=None,
                        confirm_to_customer=True):
        """Current-account link and deposit for one saved order.

        Runs OUTSIDE the creating transaction, exactly as it always has:
        a ledger hiccup warns and leaves the order standing rather than
        rolling back goods the customer has already been promised.
        """
        # ── Auto-link to a CurrentAccount + log the sales-order
        # movement so the customer's ledger reflects this
        # order immediately — retail included: Perakende orders
        # post their sale to the shared retail current account right at
        # create (the auto COLLECTION + defter mirror still
        # happen at completion via apply_order_status_change;
        # post_order_movement there is idempotent so nothing
        # double-posts on ship).
        try:
            from accounting.services_accounts import (
                get_or_create_current_account_for_order, post_order_movement,
                get_or_create_retail_current_account, stamp_order_currency,
            )
            if order.is_retail_order:
                current_account = get_or_create_retail_current_account(
                    member=member, book=book)
            else:
                current_account = get_or_create_current_account_for_order(
                    order, member=member, book=book)
            if current_account and order.current_account_id != current_account.pk:
                order.current_account = current_account
                order.save(update_fields=["current_account"])
            # A split order is in one currency across its books: each
            # half's account is put in it (checked possible before the
            # orders were made) before the half takes its currency.
            if split_currency is not None:
                from accounting.services_accounts import align_split_account_currency
                align_split_account_currency(current_account, split_currency)
            # What the order is priced in — the customer's own currency,
            # settled here at the one moment the order is raised, before
            # anything posts against it.
            stamp_order_currency(order, current_account)
            post_order_movement(order, member=member)
        except Exception as _e:
            messages.warning(request, f"Order saved but current account sync had an issue: {_e}")

        # ── Deposit (collection) — post against the current account if the
        # user ticked "Deposit received" and entered an amount.
        # Creates + confirms a Payment so it lands in the current account
        # ledger as a deduction.
        deposit_flag = (request.POST.get("deposit_received") or "").strip()
        deposit_amount = _deposit_amount_for_book(request, book)
        # A retail order is paid in full at the counter, there and then:
        # the whole of what it bills, whatever the form sent.
        paid_at_counter = order.is_retail_order
        if paid_at_counter:
            deposit_flag = "1"
            deposit_amount = float(order.billable_value() or 0)
        if deposit_flag and deposit_amount > 0 and order.current_account_id:
            try:
                from decimal import Decimal
                from datetime import date
                from accounting.models import Payment
                from accounting.views_payment import _next_payment_number
                from accounting.services_accounts import _resolve_currency

                # The deposit belongs in the SAME book as the
                # account it is collected against — never a
                # guessed one. Guessing here meant a deposit
                # taken by an Ergene member on a Laleli order
                # created a Payment in Ergene whose current account lived
                # in Laleli. A split order takes this further: each
                # book's half collects its own deposit, because one
                # payment cannot land in two businesses' books.
                pay_book = order.current_account.book
                currency = _resolve_currency(order)
                # A cash deposit is only confirmed with the kasa it went
                # into — the same rule as Take Payment. The form requires
                # one; if none arrives anyway the deposit is kept as a
                # draft to finish rather than lost or booked to no kasa.
                box = _deposit_cash_box_for_book(request, pay_book)
                pay = Payment.objects.create(
                    current_account=order.current_account, book=pay_book,
                    number=_next_payment_number(pay_book, "collection"),
                    type="collection", method="cash", status="draft",
                    date=date.today(),
                    amount=Decimal(str(deposit_amount)),
                    currency=currency,
                    cash_account=box,
                    description=(f"Paid at the counter for Order #{order.pk}"
                                 if paid_at_counter else f"Deposit for Order #{order.pk}"),
                    notes=f"ORD-{order.pk}",
                    created_by=member,
                )
                from .models import OrderPayment
                OrderPayment.objects.create(order=order, payment=pay)
                if box is None:
                    from django.utils.translation import gettext as _g
                    messages.warning(request, _g(
                        "Deposit %(number)s was saved as a draft: choose the cash "
                        "box it went into and confirm it.") % {"number": pay.number})
                else:
                    pay.confirm(user=request.user if request.user.is_authenticated else None)
            except Exception as _e:
                messages.warning(request, f"Order saved but deposit posting failed: {_e}")

        # ── Customer notification email ───────────────────────
        # Best-effort — never blocks the order save. Sends only
        # when notify_customer is True (staff opt-in) AND the
        # order has a usable customer email.
        try:
            # A split order is confirmed once, for every half (the mail
            # lists them all): the caller asks for it on the last one.
            if order.notify_customer and confirm_to_customer:
                from .order_notifications import send_order_event_email
                send_order_event_email(order, "created", attach_pdf=True)
        except Exception as _e:
            messages.warning(request, f"Order saved but confirmation email failed: {_e}")

        # ── A retail sale is over when it is made ─────────────────
        # Paid at the counter and handed over: completed at once, so the
        # money, the sale and the stock leaving are one moment and the
        # Retail Sales account never shows the payment ahead of the sale.
        # Through the one status funnel, as Complete order goes — a split
        # moves all its halves, so the last half asks for it, after every
        # half has taken its payment. A refusal (a sales rep, goods still
        # on their way in) leaves the order where it is and says why.
        last_half = (order.split_group is None or not Order.objects.filter(
            split_group=order.split_group, pk__gt=order.pk).exists())
        if order.is_retail_order and last_half:
            from django.utils.translation import gettext as _g
            from .views_warehouse import apply_order_status_change
            try:
                done, code = apply_order_status_change(
                    order, "shipped", user=request.user, require_cargo_for_ship=False)
            except Exception as _e:
                done, code = False, str(_e)
            if not done:
                messages.warning(request, _g(
                    "The retail sale was saved and paid for but not completed (%(reason)s) — "
                    "complete it from the order page.") % {"reason": code})


class OrderEdit(UpdateView):
    model = Order
    form_class = OrderForm
    template_name = "operating/edit_order_page.html"

    def _is_ajax(self):
        return self.request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def get_template_names(self):
        # When opened in the side panel, reuse the SAME partial as the
        # create-order sidebar so create and edit feel identical. The
        # partial branches on `order` in context to switch action URL,
        # submit label, and to hydrate existing items / customer.
        if self._is_ajax():
            return ["operating/partials/create_order_form.html"]
        # Full page: the same partial again, wrapped in a page instead of
        # a drawer. Not the old edit_order.html, which is the unstyled
        # pre-sidebar form and has drifted from what the partial does.
        return ["operating/edit_order_page.html"]

    # prevent editing completed orders.
    def dispatch(self, request, *args, **kwargs):
        self.object = self.get_object()
        # Who may touch someone else's order: admins, the person who
        # raised it, and a sales rep. The rep edits any open order in her
        # books, a split order's half included, whoever raised it: the
        # route is book_guarded, so reaching here already means the
        # order's book is hers. Checked before the status rules below so
        # a refusal gives the honest reason rather than the order's status.
        from erp.ownership import can_edit
        from erp.roles import is_sales_rep

        if not (can_edit(request.user, self.object) or is_sales_rep(request.user)):
            messages.error(request, "You can only edit orders you created.")
            return redirect("operating:order_detail", pk=self.object.pk)
        # Cancelled is TERMINAL (apply_order_status_change refuses any
        # transition away from it); returned is locked the same way while
        # in that status (it can only be revived through the status panel).
        # Editing either would silently mutate items and re-trigger
        # current account/catalog signals on a dead order.
        if self.object.status in {"cancelled", "returned"}:
            messages.error(request, _gettext("A cancelled order can't be edited."))
            return redirect("operating:order_detail", pk=self.object.pk)
        from .cancel_approval import frozen_error
        frozen = frozen_error(self.object)
        if frozen:
            messages.error(request, frozen)
            return redirect("operating:order_detail", pk=self.object.pk)
        # Once an order is shipped its rolls are already cut and its
        # reservations consumed. Editing items then would desync catalog
        # vs warehouse stock (the item signals adjust catalog while the
        # consumed reservations are never revisited), so block it.
        if self.object.status in {"shipped", "in_transit", "out_for_delivery", "delivered"}:
            messages.error(request, _gettext("Shipped orders can't be edited."))
            return redirect("operating:order_detail", pk=self.object.pk)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        account = getattr(self.object, "current_account", None)
        context.update(base_currency_facts(getattr(account, "book", None)))
        # An order being edited already knows what it is priced in, so the
        # form states that rather than the book's own currency.
        context["base_currency_symbol"] = self.object.currency_symbol
        context["base_currency_code"] = self.object.currency_code
        context["base_is_reporting"] = (
            self.object.currency_code == context["catalog_currency_code"])
        # A split order is edited whole: the other halves' lines are on the
        # form too, each saved back onto its own half (see form_valid).
        from .split_orders import combined_number, order_book
        halves = _editable_halves(self.object, self.request.user)
        book_of = {o.pk: order_book(o) for o in [self.object, *halves]}
        context["combined_number"] = (
            combined_number(sorted([self.object, *halves], key=lambda o: o.pk))
            if halves else "")
        items = (OrderItem.objects.filter(order__in=[self.object, *halves])
                 .order_by("order_id", "pk")
                 .select_related("product", "product_variant")
                 .prefetch_related(
                     "stock_reservations__stock_item__product__warehouse",
                     "product_variant__warehouse_products",
                     "product_variant__product_variant_attribute_values"
                     "__product_variant_attribute",
                 ))
        context["order_items"] = items
        # Lines a purchase still on its way in owns: shown read-only on
        # their cards, changed on the purchase (_locked_edit_error).
        from erp.roles import may_see_profit
        sees_profit = may_see_profit(self.request.user)
        from .order_purchases import purchase_locked_lines
        locked = {}
        buy_from = {}   # order pk → where a purchase for it is started
        for o in {it.order for it in items}:
            locked.update(purchase_locked_lines(o))
            buy_from[o.pk] = _link_purchase_url(o, self.request.user)
        context["buy_from_supplier"] = any(buy_from.values())
        # JSON-safe payload for the JS to hydrate order_data with.
        # Using a dedicated list keeps it parser-tolerant of any title
        # containing apostrophes, quotes, or newlines.
        def _card_title(it):
            title = (getattr(it.product, "title", "") or "").strip()
            label = _order_item_variant_label(it)
            if title and label:
                return f"{title} — {label}"
            return title or label or ""
        context["order_items_payload"] = [
            {
                "item_id": it.pk,
                # The book of the half the line is on, which a split
                # order's form shows on the card.
                "book_id": getattr(book_of.get(it.order_id), "pk", None),
                "book": getattr(book_of.get(it.order_id), "name", "") or "",
                # Human title for the product card header — the sidebar
                # otherwise falls back to the (often auto-minted,
                # meaningless) SKU and staff can't tell products apart.
                "title": _card_title(it),
                "sku": (
                    it.product_variant.variant_sku
                    if it.product_variant
                    else (it.product.sku if it.product else "")
                ),
                "variant": bool(it.product_variant),
                "description": it.description or "",
                "quantity": float(it.quantity) if it.quantity is not None else 0,
                # Explicit "depo dışı" meters. null (not 0) for lines saved
                # before the column existed, so the sidebar knows to fall
                # back to deriving it from quantity − reservations rather
                # than showing a real 0 as an empty box.
                "outsourced": (
                    float(it.outsourced_quantity)
                    if it.outsourced_quantity is not None else None
                ),
                "price": float(it.price) if it.price is not None else 0,
                # Sold by count: the edit form draws this line's card in
                # its own shape from the start.
                "counted": bool(it.product and it.product.sold_by_count),
                # The draft purchases that own this line, if any.
                "purchases": [{"number": p.number,
                               "url": reverse("accounts:purchase_order_detail", args=[p.pk])}
                              for p in locked.get(it.pk, [])],
                # "Buy from a supplier" in the line's outsourced box: a new
                # purchase for this line, opened over the form.
                "buy_url": (f"{buy_from[it.order_id]}&line={it.pk}"
                            if buy_from.get(it.order_id) and it.pk not in locked else None),
                # Cost per unit in the order's currency, as the order's
                # gross profit counts it — for whoever may read the margin.
                "unit_cost": (float(it.unit_cost() or 0) if sees_profit else None),
                # Stock items already reserved for this line — shown read-only in
                # the product card. "available" excludes this reservation's
                # OWN hold from the other-reservations subtraction (same
                # rule order_pack_reserve_update uses), so it's already the
                # correct ceiling — not "+ this reservation's meters", which
                # would double-count the same physical length.
                "rolls": [
                    {
                        # reservation_id lets the edit sidebar RELEASE a
                        # saved stock item explicitly (posts to
                        # order_pack_reserve_remove) — an intentional
                        # user action, not the silent auto-release that
                        # was reverted earlier.
                        "reservation_id": r.pk,
                        "barcode": r.stock_item.pick_key if r.stock_item else "",
                        "warehouse": (r.stock_item.product.warehouse.name
                                     if (r.stock_item and r.stock_item.product and r.stock_item.product.warehouse_id)
                                     else ""),
                        "quantity": float(r.quantity or 0),
                        # The shelf's book, so a saved stock item carries the
                        # same fact a freshly picked one does and the card
                        # can say where each barcode is from.
                        "book_id": (r.stock_item.product.warehouse.accounting_book_id
                                    if (r.stock_item and r.stock_item.product
                                        and r.stock_item.product.warehouse_id) else None),
                        "book": (r.stock_item.product.warehouse.accounting_book.name
                                 if (r.stock_item and r.stock_item.product
                                     and r.stock_item.product.warehouse_id
                                     and r.stock_item.product.warehouse.accounting_book_id)
                                 else ""),
                        "available": float(
                            _roll_available_meters(r.stock_item, exclude_reservation_id=r.pk)
                            if r.stock_item else (r.quantity or 0)
                        ),
                    }
                    for r in it.stock_reservations.all()
                    if not r.consumed
                ],
            }
            for it in items
        ]
        # Admins get an editable order-date field in the form.
        from .views_warehouse import _is_admin
        context["is_admin"] = _is_admin(self.request.user)
        return context

    def get(self, request, *args, **kwargs):
        # The order's lines as the form loads them, for a form already
        # open: a purchase saved from its panel changed some, and the form
        # puts those back in place (njPurchaseSaved) instead of reloading.
        if request.GET.get("lines") == "1" and self._is_ajax():
            self.object = self.get_object()
            return JsonResponse({"items": self.get_context_data()["order_items_payload"]})
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        # Stock validation removed — back-order is allowed; deduction
        # happens only when the order ships (see operating.signals).
        if form.is_valid():
            return self.form_valid(form)
        else:
            return self.form_invalid(form)

    def form_valid(self, form):
        # Lines a purchase still on its way in owns are changed there:
        # refused before anything is saved, so nothing half-applies.
        locked_error = _locked_edit_error(
            [self.object, *_editable_halves(self.object, self.request.user)],
            self.request.POST.get("product_json_input"),
            self.request.POST.get("deleted_items"))
        if locked_error:
            if self._is_ajax():
                return JsonResponse({"ok": False, "error": locked_error}, status=400)
            messages.error(self.request, locked_error)
            return redirect("operating:edit_order", pk=self.object.pk)
        try:
            with transaction.atomic():
                # Save the order
                self.object = form.save()
                # order = self.object

                # Notification preference — read from POST since OrderForm
                # doesn't include the field. Lets staff toggle it from
                # the same Edit sidebar.
                new_notify = bool(self.request.POST.get("notify_customer"))
                if self.object.notify_customer != new_notify:
                    self.object.notify_customer = new_notify
                    self.object.save(update_fields=["notify_customer", "updated_at"])

                # Admin-only: change the user-facing order date (backdating
                # for accounting / late data entry). Silently ignored for
                # non-admins so the field can safely sit in the shared form.
                from .views_warehouse import _is_admin
                if _is_admin(self.request.user):
                    raw_date = (self.request.POST.get("order_date") or "").strip()
                    if raw_date:
                        from datetime import date as _date
                        try:
                            y, m, d = raw_date.split("-")
                            new_date = _date(int(y), int(m), int(d))
                            if self.object.order_date != new_date:
                                self.object.order_date = new_date
                                self.object.save(update_fields=["order_date", "updated_at"])
                        except (ValueError, TypeError):
                            pass  # bad input — keep existing

                # Handle customer update. Not on a web order: it came from
                # the customer themselves, so whose it is stays.
                customer_pk = self.request.POST.get("customer_pk")
                customer_type = self.request.POST.get("customer_type")

                if self.object.web_client_id:
                    pass
                elif customer_type == "retail":
                    rname = self.request.POST.get("retail_customer_name", "").strip()
                    rphone = self.request.POST.get("retail_customer_phone", "").strip()
                    raddress = self.request.POST.get("retail_customer_address", "").strip()
                    self.object.guest_first_name = rname
                    self.object.guest_phone = rphone
                    self.object.delivery_address = raddress
                    if rname or rphone or raddress:
                        self.object.is_guest_order = True
                elif customer_pk and customer_type:
                    if customer_type == "contact":
                        self.object.contact = get_object_or_404(Contact, pk=customer_pk)
                        self.object.company = None
                        # change later: book, currency
                        # accounts_receivable = AssetAccountsReceivable(
                        #     book=Book.objects.get(pk=1),
                        #     currency=CurrencyCategory.objects.get(pk=1),
                        #     amount=self.object.total_value(),
                        #     contact=self.object.contact,
                        # )
                        # invoice = Invoice(
                        #     book=Book.objects.get(pk=1),
                        #     currency=CurrencyCategory.objects.get(code="usd"),
                        #     order=order,
                        #     contact=order.contact,
                        # )
                        # invoice = Invoice.objects.get_or_create(order=order, book=Book.objects.get(pk=1),currency=CurrencyCategory.objects.get(code="usd"), contact=order.contact,)
                        # asset_accounts_receivable = AssetAccountsReceivable(
                        #     book=Book.objects.get(pk=1),
                        #     currency=CurrencyCategory.objects.get(code="usd"),
                        #     contact=order.contact,
                        # )
                    elif customer_type == "company":
                        self.object.company = get_object_or_404(Company, pk=customer_pk)
                        self.object.contact = None
                        # invoice = Invoice.objects.get_or_create(order=order, book=Book.objects.get(pk=1),currency=CurrencyCategory.objects.get(code="usd"), company=order.company,)

                        # accounts_receivable = AssetAccountsReceivable(
                        #     book=1,
                        #     currency=1,
                        #     amount=self.object.total_value(),
                        #     company=self.object.company,
                        # )
                        # # AssetAccountsReceivable.objects.update_or_create(
                        # #     book=1,
                        # #     currency=1,
                        # #     amount=self.object.total_value(),
                        # #     company=self.object.company,
                        # # )
                        # accounts_receivable.full_clean()  # Will raise ValidationError if something is wrong
                        # accounts_receivable.save()

                # Handle order items
                product_json_input = self.request.POST.get("product_json_input")
                deleted_items_json = self.request.POST.get("deleted_items")
                # A split order's other halves the form showed: their lines
                # are saved back onto them, see _editable_halves.
                halves = _editable_halves(self.object, self.request.user)

                # Delete removed items, off whichever half each was on.
                if deleted_items_json:
                    try:
                        deleted_items = json.loads(deleted_items_json)
                        for half in [self.object, *halves]:
                            _remove_edit_lines(self.request, half, deleted_items)
                    except json.JSONDecodeError:
                        messages.error(self.request, "Invalid deleted items format.")

                # Update existing items and add new ones
                failed_barcodes = []
                short_lines = []
                # Defined before the branch below: an edit that submits no
                # items at all — emptying an order is a real, saveable
                # state — still reaches the routing step further down, and
                # a name bound only inside the branch would not be there.
                edit_member = getattr(self.request.user, "member", None)
                foreign_groups = []
                half_lines = {}
                split_currency = None
                if product_json_input:
                    try:
                        product_json_input = json.loads(product_json_input)
                        # product_json_input = [
                        #   {
                        #     "item_no": 1,
                        #     "product": {
                        #       "sku": "RK12471GW8",
                        #       "variant": true
                        #     },
                        #     "description": "firat",
                        #     "quantity": 1,
                        #     "price": 2,
                        #     "item_id": 7
                        #   },
                        #   {
                        #     "item_no": 2,
                        #     "product": {
                        #       "sku": "yoursku",
                        #       "variant": false
                        #     },
                        #     "description": "firat2",
                        #     "quantity": 3,
                        #     "price": 3,
                        #     "item_id": 8
                        #   }]

                        # An order belongs to one book, so a line from
                        # another cannot join THIS one — but it is still a
                        # line the customer asked for, so it goes to that
                        # book's order instead of being refused. Taken out
                        # here, before anything below counts the payload as
                        # this order's own; added to their own orders once
                        # this one is finished, further down. The other
                        # halves' saved lines are taken out too, and saved
                        # back onto their own halves.
                        product_json_input, half_lines, foreign_groups, moved = _route_edit_lines(
                            self.object, halves, product_json_input, edit_member)
                        # Lines for another book only go if that book's
                        # order can be in this order's currency — raised
                        # here, the whole edit rolls back untouched.
                        split_currency = _split_currency_at_edit(
                            self.object, foreign_groups)
                        for half in [self.object, *halves]:
                            _remove_edit_lines(self.request, half, moved)

                        # Unticked stock items go back to the pool BEFORE any line
                        # reserves, so a stock item moved between lines in one save
                        # isn't blocked by its own soon-to-be-dropped hold.
                        _order_edit_release_unticked(self.object, product_json_input)
                        for half in halves:
                            _order_edit_release_unticked(half, half_lines.get(half.pk, []))
                        for half in halves:
                            for item_data in half_lines.get(half.pk, []):
                                _update_half_line(half, item_data, self.request.user,
                                                  failed_barcodes, short_lines=short_lines)

                        for item_data in product_json_input:
                            if "item_id" in item_data:
                                # Update existing item
                                try:
                                    order_item = OrderItem.objects.get(
                                        pk=item_data["item_id"], order=self.object
                                    )
                                    order_item.description = item_data.get(
                                        "description", ""
                                    )
                                    order_item.quantity = _as_line_decimal(item_data.get("quantity", 1))
                                    order_item.outsourced_quantity = _outsourced_qty(item_data)
                                    order_item.price = _as_line_decimal(item_data.get("price", 0))
                                    order_item.save()
                                    _order_edit_reserve_rolls(
                                        self.object, order_item, item_data.get("rolls") or [],
                                        self.request.user, failed_barcodes,
                                        short_lines=short_lines,
                                    )
                                except OrderItem.DoesNotExist:
                                    continue
                            else:
                                # Add new item
                                variant = _line_variant_or_404(item_data["product"])
                                order_item = OrderItem(
                                    order=self.object,
                                    product=variant.product,
                                    product_variant=variant,
                                    description=item_data.get("description", ""),
                                    quantity=_as_line_decimal(item_data.get("quantity", 1)),
                                    outsourced_quantity=_outsourced_qty(item_data),
                                    price=_as_line_decimal(item_data.get("price", 0)),
                                )
                                # add the qr code to the order item
                                try:
                                    order_item.save()
                                except Exception as e:
                                    print("youre dead")
                                    messages.error(
                                        self.request, f"Failed to save order item: {e}"
                                    )
                                    return self.form_invalid(form)
                                # qr_code_url = generate_qr_for_order_item(
                                #     order_item, "pending"
                                # )
                                # order_item.qr_code_url = qr_code_url
                                # order_item.save()
                                _order_edit_reserve_rolls(
                                    self.object, order_item, item_data.get("rolls") or [],
                                    self.request.user, failed_barcodes,
                                    short_lines=short_lines,
                                )
                    except json.JSONDecodeError:
                        messages.error(self.request, "Invalid product data format.")
                        return self.form_invalid(form)
                # ── Lines belonging to another book ──────────────────
                # Each goes to that book's order: the one this was already
                # split with, or a new one joined to it by split_group. Done
                # after this order's own lines so a stock item moved from
                # here to there has already let go of its hold.
                spun_off = []
                for _book, _lines in (foreign_groups or []):
                    sibling, is_new = _sibling_order_for_book(
                        self.object, _book, edit_member)
                    _append_lines_to_order(
                        sibling, _book, _lines, self.request.user, failed_barcodes,
                        short_lines=short_lines)
                    _settle_sibling(self.request, sibling, _book, edit_member,
                                    currency=split_currency)
                    spun_off.append((sibling, _book, is_new))
                # The other halves the form showed post what their lines
                # now come to; one that took new lines above already has.
                settled = {sibling.pk for sibling, _book, _new in spun_off}
                for half in halves:
                    if half.pk in settled:
                        continue
                    try:
                        from accounting.services_accounts import post_order_movement
                        post_order_movement(half, member=edit_member)
                    except Exception as _e:
                        messages.warning(self.request, _gettext(
                            "Order updated, but %(number)s's current account could not "
                            "be updated: %(error)s") % {"number": half.order_number or f"#{half.pk}",
                                                       "error": _e})

                if failed_barcodes:
                    messages.warning(
                        self.request,
                        _gettext("The order was updated, but these barcodes could not be reserved — "
                                 "try again from the packing page: ") + ", ".join(failed_barcodes),
                    )
                if short_lines:
                    from django.utils.translation import gettext as _
                    messages.warning(
                        self.request,
                        _("Less stock was still free than had been picked, so "
                          "these lines were reduced to what is actually held: ")
                        + ", ".join(short_lines),
                    )
                if spun_off:
                    messages.success(
                        self.request,
                        _spun_off_message(spun_off),
                    )
                self.object.save()

                # Delivery, a discount — replaced before the movement
                # below is re-posted, so the account follows the edit in
                # the same step the lines do.
                save_order_adjustments(
                    self.object, self.request.POST.get("adjustments_json"))

                # ── NO warehouse stock movement on edit ───────────────
                # Editing an Açık/Paketleniyor order never touches
                # warehouse rolls. Physical stock is only cut at ship
                # time from the reservations scanned during packing, so
                # there is nothing to reverse/reapply here.

                # ── Sync current account + movement after edit. If the customer
                # was swapped, the order moves to the new current account and
                # post_order_movement() updates the amount in place
                # for the existing source-linked movement.
                try:
                    from accounting.services_accounts import (
                        get_or_create_current_account_for_order, post_order_movement,
                    )
                    member = getattr(self.request.user, "member", None)
                    # In the order's own book. Left to the editor's default
                    # book, editing one half of a split order from the other
                    # book moved it onto an account in the wrong book.
                    own_book = getattr(self.object.current_account, "book", None) \
                        if self.object.current_account_id else None
                    current_account = get_or_create_current_account_for_order(
                        self.object, member=member, book=own_book)
                    if current_account and self.object.current_account_id != current_account.pk:
                        self.object.current_account = current_account
                        self.object.save(update_fields=["current_account"])
                    post_order_movement(self.object, member=member)
                except Exception as _e:
                    messages.warning(self.request, f"Order updated but current account sync had an issue: {_e}")

                messages.success(self.request, "Order updated successfully.")

                # A retail sale is over when it is saved, as when it was
                # made (OrderCreate): a reopened one is completed again
                # here, and its counter money settled with it — nothing
                # left half-edited, nothing left on Retail Sales.
                if (self.object.is_retail_order
                        and self.object.status not in _SHIPPED_CLASS):
                    from django.utils.translation import gettext as _g
                    from .views_warehouse import apply_order_status_change
                    done, code = apply_order_status_change(
                        self.object, "shipped", user=self.request.user,
                        require_cargo_for_ship=False)
                    if done:
                        messages.success(self.request, _g("Retail sale completed again."))
                        _counter_settled_notice(self.request, self.object)
                    else:
                        messages.warning(self.request, _g(
                            "The retail sale was saved but not completed (%(reason)s) — "
                            "complete it from the order page.") % {"reason": code})
                if self.request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return JsonResponse({
                        "success": True,
                        "redirect_url": reverse("operating:order_detail", args=[self.object.pk]),
                    })
                return redirect("operating:order_detail", pk=self.object.pk)

        except Exception as e:
            messages.error(self.request, f"Order update failed: {e}")
            print("form is invalid")
            return self.form_invalid(form)

    def get_success_url(self):
        return reverse_lazy("operating:order_detail", kwargs={"pk": self.object.pk})


class OrderListRedirect(RedirectView):
    """Send the pre-split /operating/orders/ to the working book.

    Kept rather than deleted because the address is linked from the nav,
    the mobile drawer, the top bar and every current account detail page, none of
    which know which book the reader is in.
    """
    permanent = False

    def get_redirect_url(self, *args, **kwargs):
        from accounting.services_accounts import get_default_book
        book = get_default_book(getattr(self.request.user, "member", None))
        url = reverse("operating:order_list_scoped", kwargs={"book_id": book.pk})
        query = self.request.META.get("QUERY_STRING", "")
        return f"{url}?{query}" if query else url


def _draft_purchases_prefetch():
    """Each row's purchases still awaiting delivery, as
    Order.draft_purchase_numbers reads them: deleting a selection of
    orders cancels those, and the confirmation names them."""
    from django.db.models import Prefetch
    from accounting.models_accounts import Invoice
    return Prefetch("supplier_purchases",
                    queryset=Invoice.objects.filter(status="ordered").order_by("pk"),
                    to_attr="draft_purchases")


# An order nothing has shipped on yet. The list keeps these in view past
# the end of their month: an unfinished order that drops off the page on
# the 1st is one that gets forgotten.
ORDER_LIST_OPEN_STATUSES = ("pending", "confirmed", "preparing", "packaging")


def _order_list_month(request):
    """The first day of the month the list is asked for, or None for all
    time. `?month=2026-09` names one, `?month=all` lifts the limit;
    anything else — nothing at all, or a value that is not a month — is
    this month."""
    import datetime
    from django.utils import timezone
    raw = (request.GET.get("month") or "").strip()
    if raw == "all":
        return None
    try:
        return datetime.datetime.strptime(raw, "%Y-%m").date()
    except ValueError:
        return timezone.localdate().replace(day=1)


class OrderList(ListView):
    model = Order
    template_name = "operating/order_list.html"
    context_object_name = "orders"
    ordering = ["-created_at"]

    def get_queryset(self):
        # Optimize with select_related and prefetch_related to avoid N+1 queries.
        # `items__product` and `items__product_variant` are needed because
        # the gross_profit() helper reads cost from those — without
        # prefetching, each order row would fire two extra queries per
        # line item. `current account` joins for the same reason: the customer cell
        # names the account a retail order posts to. `currency` joins
        # because every row prints its total's code and symbol.
        qs = Order.with_pre_order_flag(
            Order.objects
            .select_related('contact', 'company', 'web_client', 'current_account', 'currency')
            .prefetch_related('items__product', 'items__product_variant',
                              # Every row's total is net of them, so without
                              # this the list fires one more query per order.
                              'adjustments',
                              _draft_purchases_prefetch())
            .order_by("-created_at")
        )
        # One book's orders. An Order carries no book of its own; the
        # link is its current account, which is where the sale actually posts, so
        # the book of the account is the book of the order.
        qs = qs.filter(current_account__book=self.request.book)
        # ?account=<id>: one customer's orders, as the account page's
        # "All" opens them.
        account = (self.request.GET.get("account") or "").strip()
        if account.isdigit():
            qs = qs.filter(current_account_id=int(account))
        return qs

    def _filter_account(self):
        from accounting.models_accounts import CurrentAccount
        account = (self.request.GET.get("account") or "").strip()
        if not account.isdigit():
            return None
        return CurrentAccount.objects.filter(pk=int(account), book=self.request.book).first()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # The account the list is narrowed to, named above it with a way
        # out; the month links carry it along.
        filter_account = self._filter_account()
        context['filter_account'] = filter_account
        context['account_q'] = f"account={filter_account.pk}&" if filter_account else ""

        # Use the already-evaluated list to share prefetch cache across tabs
        all_orders = list(context.get('orders', []))

        # Open orders lead, the longest-waiting first: they are the work
        # still to do. Everything finished follows, newest first as the
        # queryset has it, and the cancelled ones — never completed —
        # come last under their own heading.
        def _day(order):
            return order.order_date or order.created_at.date()
        for order in all_orders:
            order.list_group = ("open" if order.status in ORDER_LIST_OPEN_STATUSES
                                else "cancelled" if order.status == "cancelled"
                                else "done")
        all_orders = (
            sorted((o for o in all_orders if o.list_group == "open"),
                   key=lambda o: (_day(o), o.created_at))
            + [o for o in all_orders if o.list_group == "done"]
            + [o for o in all_orders if o.list_group == "cancelled"])
        context['orders'] = all_orders

        # What an order is worth and who it is for are the sale's: a member
        # without Prices and customers (Operations) gets neither, and the
        # gross profit is money too, whatever their profit grant says.
        from erp.roles import may_see_profit, sees_order_money
        money = sees_order_money(self.request.user)
        context['shows_profit'] = money and may_see_profit(self.request.user)

        # Every line's cost in one query: the gross profit column reads a
        # variant's cost from the stock it has on hand, which is otherwise
        # one query per line.
        from .views_warehouse import _is_admin
        if money and (context['shows_profit'] or _is_admin(self.request.user)):
            from marketing.models import attach_live_costs
            attach_live_costs(item.product_variant for order in all_orders
                              for item in order.items.all() if item.product_variant_id)
            _attach_list_gross_profit(all_orders)

        # What the search box actually filters on. Attached per row rather
        # than built in the template so all four panes index the same
        # thing — the tabs are the SAME orders, and a query that finds an
        # order under "All" has to find it under "Retail" too.
        for order in all_orders:
            order.search_index = _order_search_index(order, customer=money)
        # A split order's row carries the combined name and the books of
        # its other halves, which this list (one book's) never shows.
        from .split_orders import label_split_rows
        label_split_rows(all_orders)

        # The period the list opens on. Every order is still on the page —
        # the search box reaches across all time — but a row outside the
        # period stays hidden until a search finds it, and the tabs count
        # only the period's.
        import datetime
        from django.utils import timezone
        month = _order_list_month(self.request)
        this_month = timezone.localdate().replace(day=1)
        carried = 0
        if month is not None:
            after = (month + datetime.timedelta(days=32)).replace(day=1)
        for order in all_orders:
            if month is None:
                order.in_period = True
                continue
            day = order.order_date or timezone.localtime(order.created_at).date()
            # This month also carries what is still open from before it.
            still_open = (month == this_month and day < month
                          and order.status in ORDER_LIST_OPEN_STATUSES)
            order.in_period = month <= day < after or still_open
            carried += still_open
        in_period = [order for order in all_orders if order.in_period]
        context['period_start'] = month
        context['period_month'] = month.strftime("%Y-%m") if month else ""
        context['period_is_current'] = month == this_month
        context['last_month'] = (this_month - datetime.timedelta(days=1)).strftime("%Y-%m")
        context['carried_count'] = carried
        # The arrows beside the month and the footer under the list step
        # one month at a time: back no further than the book's first
        # order, forward no further than this month.
        if month is not None:
            first = min((order.order_date or timezone.localtime(order.created_at).date()
                         for order in all_orders), default=month).replace(day=1)
            prev_month = (month - datetime.timedelta(days=1)).replace(day=1)
            context['prev_month'] = prev_month if prev_month >= first else None
            context['next_month'] = after if after <= this_month else None

        # B2B orders: Has contact OR company, but NO web_client
        b2b_orders = [
            order for order in all_orders 
            if (order.contact or order.company) and not order.web_client
        ]
        
        # B2C orders: Has web_client (regardless of contact/company)
        b2c_orders = [
            order for order in all_orders
            if order.web_client
        ]

        # Retail (Perakende) orders — flagged at create time; always
        # guest orders (no contact/company/web_client), so this never
        # overlaps with B2B/B2C above.
        retail_orders = [
            order for order in all_orders
            if order.is_retail_order
        ]

        # Add to context
        context['b2b_orders'] = b2b_orders
        context['b2c_orders'] = b2c_orders
        context['retail_orders'] = retail_orders
        context['total_count'] = len(in_period)
        context['b2b_count'] = sum(o.in_period for o in b2b_orders)
        context['b2c_count'] = sum(o.in_period for o in b2c_orders)
        context['retail_count'] = sum(o.in_period for o in retail_orders)
        # Rows print only the symbol, so each tab's Total header names
        # the currencies its rows are in — more than one when mixed.
        context['all_currencies'] = _currency_codes(all_orders)
        context['b2b_currencies'] = _currency_codes(b2b_orders)
        context['b2c_currencies'] = _currency_codes(b2c_orders)
        context['retail_currencies'] = _currency_codes(retail_orders)

        # Bulk-delete: admins skip the password prompt (server re-checks).
        from .views_warehouse import _is_admin
        context['is_admin'] = _is_admin(self.request.user)

        return context


# Orders whose goods have left: their cost is what the ledger took out of
# stock for them, not what the same goods would cost today.
ORDER_LIST_SHIPPED_STATUSES = ("shipped", "in_transit", "out_for_delivery", "delivered")
# Orders that made no sale, so they add nothing to the list's profit total.
ORDER_LIST_UNSOLD_STATUSES = ("cancelled", "returned")


def _attach_list_gross_profit(orders):
    """Set `list_gross_profit` on each order: its gross profit in its own
    currency, at the cost the goods actually went out at.

    A shipped order's cost is the cost of goods sold its stock movements
    posted — each roll at what it was carried at — net of anything put
    back. That is the figure the books hold, and it does not move when
    the same product costs something else next month. An open order has
    posted nothing, so it, and a shipped order with no movements behind
    it, keep the live cost gross_profit() reads.

    A few queries for the whole list, however many orders.
    """
    from collections import defaultdict
    from decimal import Decimal, ROUND_HALF_UP
    from django.contrib.contenttypes.models import ContentType
    from accounting.models_ledger import JournalLine
    from accounting.services_posting import COST_OF_GOODS_SOLD
    from .models import StockMovement

    shipped = {o.pk: o for o in orders if o.status in ORDER_LIST_SHIPPED_STATUSES}
    movement_order = dict(
        StockMovement.objects.filter(order_id__in=shipped).values_list("pk", "order_id"))
    recorded = defaultdict(Decimal)
    for source_id, debit, credit in (
            JournalLine.objects
            .filter(account__code=COST_OF_GOODS_SOLD,
                    entry__source_type=ContentType.objects.get_for_model(StockMovement),
                    entry__source_id__in=list(movement_order))
            .values_list("entry__source_id", "debit", "credit")):
        recorded[movement_order[source_id]] += debit - credit

    # What each open line actually costs — held rolls, a purchase still
    # coming — for every order on the page at once (OrderItem.unit_cost_base).
    from .order_purchases import known_line_costs_for
    known = known_line_costs_for(orders)
    for order in orders:
        order._known_line_costs = known.get(order.pk, {})

    for order in orders:
        profit = order.gross_profit()
        if order.pk in recorded:
            live = sum((item.line_cost() for item in order.items.all()), Decimal("0"))
            rate = order.rate_to_base() or Decimal("1")
            cost = (recorded[order.pk] / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            profit += live - cost
        order.list_gross_profit = profit
        order.counts_in_profit = order.status not in ORDER_LIST_UNSOLD_STATUSES


def _currency_codes(orders):
    """The distinct currency codes of these orders, upper-cased, joined."""
    return ", ".join(sorted({(o.currency_code or "").upper() for o in orders} - {""}))


def _order_search_index(order, customer=True):
    """Everything the list's search box promises to match on one row.

    The box says "order no, customer, product", so all three have to be
    IN the row — the filter is client-side over what the page shipped,
    and a name that was never rendered can never be typed to find it.

    The customer is whichever of the four kinds this order actually has.
    A walk-in has no contact/company/web_client at all: it is attached to
    the shared Perakende current account, so the account's name and code ARE its
    customer identity and belong here, not just in the visible cell.

    Products come from the prefetched lines (`items__product`,
    `items__product_variant`), so this costs no extra query. Both title
    and the two SKUs go in: staff search by whichever is on the paper in
    front of them.

    Without `customer` (a member without Prices and customers) no name
    goes in: a row found by its customer would name the customer.
    """
    parts = [str(order.pk), order.order_number or ""]

    if not customer:
        pass
    elif order.contact_id:
        parts.append(order.contact.name)
    elif order.company_id:
        parts.append(order.company.name)
    elif order.web_client_id:
        parts += [order.web_client.name or "", order.web_client.username or ""]
    else:
        parts += [order.guest_first_name or "", order.guest_last_name or ""]
    if customer and order.current_account_id:
        parts += [order.current_account.name or "", order.current_account.code or ""]

    for item in order.items.all():
        product = item.product
        if product is not None:
            parts += [product.title or "", product.sku or ""]
        if item.product_variant_id:
            parts.append(item.product_variant.variant_sku or "")

    seen, out = set(), []
    for part in parts:
        part = (part or "").strip()
        if part and part.lower() not in seen:
            seen.add(part.lower())
            out.append(part)
    return " ".join(out)


class OrderProduction(View):
    template_name = "operating/order_production.html"

    def get(self, request, pk):
        order = get_object_or_404(Order, pk=pk)
        order_items = OrderItem.objects.filter(order=order)

        return render(
            request, self.template_name, {"order": order, "order_items": order_items}
        )


class ProductionOrderListRedirect(RedirectView):
    """Send /operating/production/ — the menu's link, which knows no book —
    to the working book's list, as OrderListRedirect does for orders."""
    permanent = False

    def get_redirect_url(self, *args, **kwargs):
        from accounting.services_accounts import get_default_book
        book = get_default_book(getattr(self.request.user, "member", None))
        return reverse("operating:production_orders_scoped", kwargs={"book_id": book.pk})


class ProductionOrderList(ListView):
    """Production, in beta: one book's open orders, each opening its
    production sheet. The sheet used to sit among an order's documents;
    it lives here until it is ready for daily use."""
    template_name = "operating/production_order_list.html"
    context_object_name = "orders"

    def get_queryset(self):
        from django.db.models import Count
        return (Order.objects
                .filter(current_account__book=self.request.book,
                        status__in=ORDER_LIST_OPEN_STATUSES)
                .select_related("contact", "company", "web_client")
                .annotate(line_count=Count("items"))
                .order_by("-created_at"))


# This is how machines read and update the order status.
@csrf_exempt
def machine_update_status(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        data = json.loads(request.body)
        order_id = data.get("order_id")
        item_ids = data.get("item_ids", [])
        new_status = data.get("new_status")

        order = Order.objects.get(pk=order_id)
        updated_count = 0

        for item in order.items.filter(pk__in=item_ids):
            item.status = new_status
            item.save()
            updated_count += 1

        return JsonResponse({"success": True, "updated_items": updated_count})

    except Exception as e:
        return JsonResponse({"error": str(e)}, status=400)


# machines should not need csrf
@method_decorator(csrf_exempt, name="dispatch")
class MachineStatusUpdate(View):
    def post(self, request, item_id):
        api_key = request.headers.get("X-API-KEY")
        if not api_key:
            return JsonResponse({"error": "API key missing"}, status=400)

        machine = get_machine_from_api_key(api_key)
        if not machine:
            return JsonResponse({"error": "Unauthorized"}, status=401)

        try:
            data = json.loads(request.body)
            new_status = data.get("new_status")
            if not new_status:
                return JsonResponse({"error": "Missing 'new_status'"}, status=400)

            item = OrderItem.objects.get(pk=item_id)
            item.status = new_status
            item.save()

            return JsonResponse(
                {
                    "message": f"Status updated to '{new_status}' by machine '{machine.name}'"
                }
            )

        except OrderItem.DoesNotExist:
            return JsonResponse({"error": "OrderItem not found"}, status=404)
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON"}, status=400)


def _product_group_label(product):
    """Which product group a packed roll belongs to — "Fabric", "Curtain",
    … The invoice print shows the same group, so a customer reading both
    documents sees the same word: the group's catalog wording, else its
    stored name in words (ProductCategory.label)."""
    if product is None or not product.category_id or not product.category.name:
        return "-"
    return product.category.label


def _variant_label(variant):
    """Which variant of the product this is — for a fabric that is its
    colour ("Light Cream"), for other groups whatever attributes the
    variant carries, joined. Attribute VALUES are stored slugged and
    lowercase (`light_cream`, see catalog_sync._norm_value), so un-slug
    them the same way the warehouse variant picker does. A product with
    no variants prints a dash: it is not that the variant is unknown,
    it is that there is only one of it."""
    from marketing.attributes import wording
    # A value somebody has worded for the reader's language prints that
    # way; the rest are un-slugged as before.
    values = [wording(av.product_variant_attribute.name, av.product_variant_attribute_value)
              or av.product_variant_attribute_value.replace("_", " ").strip().title()
              for av in _variant_attribute_values(variant)]
    if not values:
        return "-"
    return " / ".join(values)


def _packing_list_customer(order):
    """The customer name as it prints. Order.get_client() hands back the
    related object rather than a label, and web clients keep their name
    on a different field than contacts do, so resolve it in one place."""
    if order.contact:
        return order.contact.name
    if order.company:
        return order.company.name
    if order.web_client:
        return order.web_client.name or order.web_client.username
    return ""


def _packing_list_delivery(order):
    """Where the sacks go, on one line: the delivery's name, address,
    city, country and phone, whichever are filled in."""
    from .countries import country_name

    parts = [order.delivery_address_title, order.delivery_address, order.delivery_city,
             country_name(order.delivery_country), order.delivery_phone]
    return ", ".join(" ".join(str(p).split()) for p in parts if p and str(p).strip())


def _packing_list_party(order, user):
    """(label, text) for the packing list's header line: the customer, for
    whoever sees an order's customer; otherwise where the goods go — the
    delivery details are all packing and shipping need
    (erp.roles.sees_order_money)."""
    from erp.roles import sees_order_money

    if sees_order_money(user):
        return _gettext("Customer"), _packing_list_customer(order)
    return _gettext("Deliver to"), _packing_list_delivery(order)


def _pack_roll_rows(pack):
    """The physical stock items actually assigned to a Pack, sourced from
    OrderStockReservation.pack — the SAME data order_pack_scan.html's
    drag-into-package UI writes. This is the one place item assignment
    happens; packing_list/PDF only ever READ this, they never let
    staff re-assign, so there's no second place to "pack" an order."""
    rows = []
    # The variant's attributes are a M2M, so they are prefetched rather
    # than joined — one extra query for the pack, not one per roll.
    attr_values = ("product_variant_attribute_values__product_variant_attribute")
    for r in (pack.stock_reservations
              .select_related("stock_item",
                              "order_item__product__category",
                              "order_item__product_variant",
                              "warehouse_product__catalog_variant__product__category")
              .prefetch_related(f"order_item__product_variant__{attr_values}",
                                f"warehouse_product__catalog_variant__{attr_values}")
              .order_by("id")):
        if r.order_item_id and r.order_item.product_id:
            product = r.order_item.product
            variant = (r.order_item.product_variant
                       if r.order_item.product_variant_id else None)
            title = product.title
            sku = variant.variant_sku if variant else (product.sku or "-")
        else:
            wp = r.warehouse_product if r.warehouse_product_id else None
            # A warehouse row carries no group of its own; it borrows the
            # one from the catalog variant its scans are mapped to.
            variant = getattr(wp, "catalog_variant", None)
            product = getattr(variant, "product", None)
            title = wp.name if wp else "-"
            sku = wp.sku if (wp and wp.sku) else "-"
        kg, kg_estimated = net_kg(r.quantity, r.stock_item if r.stock_item_id else None,
                                  product, variant)
        rows.append({
            "title": title, "sku": sku,
            "variant": _variant_label(variant),
            "product_group": _product_group_label(product),
            "barcode": r.stock_item.barcode if r.stock_item_id else "-",
            "quantity": r.quantity,
            "unit": product.unit if product else units.DEFAULT_UNIT,
            "pack_type": product.pack_type if product else units.DEFAULT_PACK,
            "tracking": product.tracking if product else units.DEFAULT_TRACKING,
            "net_kg": kg,
            "net_kg_estimated": kg_estimated,
        })
    return rows


def _pack_weights(pack, rows):
    """A package's net kg — the sum of its lines, None when any line's is
    unknown, since a total missing a roll would read as the whole sack —
    whether any of it is estimated, and the gross kg off the scale."""
    from decimal import Decimal
    known = [r["net_kg"] for r in rows if r["net_kg"] is not None]
    net = sum(known, Decimal("0")) if rows and len(known) == len(rows) else None
    return {"net_kg": net,
            "net_kg_estimated": any(r["net_kg_estimated"] for r in rows),
            "gross_kg": pack.gross_kg,
            "lines": len(rows)}


def _order_weights(pack_weights):
    """(net kg, gross kg) of the whole order, each None unless every
    package it counts has one — a total short a sack is no total. A
    package with no stock items is left out of the net, and out of the
    gross too unless it was weighed."""
    from decimal import Decimal
    nets = [w["net_kg"] for w in pack_weights if w["lines"]]
    grosses = [w["gross_kg"] for w in pack_weights
               if w["lines"] or w["gross_kg"] is not None]
    net = sum(nets, Decimal("0")) if nets and None not in nets else None
    gross = sum(grosses, Decimal("0")) if grosses and None not in grosses else None
    return net, gross


class OrderPackingList(View):
    """Read-only packing list + print/export — NOT an assignment UI.

    Item-to-package assignment happens in exactly ONE place,
    order_pack_scan.html's drag-and-drop (OrderStockReservation.pack).
    This screen used to have its OWN competing assign/unassign
    interface backed by a separate model (PackedOrderItem), which
    never saw what was actually scanned+packed on the other screen —
    packages assigned in order_pack_scan.html showed up empty here,
    so staff ended up "packing" the same order twice with two
    disagreeing results. Fixed by making this purely a report: list
    packs and what's really in them (per _pack_roll_rows), plus PDF
    export, and nothing that writes an assignment.

    GET  → render each pack's real contents + any scanned-but-not-yet-
           -packed stock items. Auto-creates Pack #1 the first time it's opened
           (order_pack_scan.html relies on that pre-existing pack too).
    POST → JSON API, pack HOUSEKEEPING only (no item assignment):
           - action=add_pack    → create the next-numbered Pack
           - action=delete_pack → remove an empty-of-purpose pack
             (its reservations fall back to unassigned via SET_NULL)
    """
    template_name = "operating/order_packing_list.html"

    def get(self, request, pk):
        from .models import OrderStockReservation
        from .split_orders import combined_number, order_packs, pack_holder, split_halves
        order = get_object_or_404(Order, pk=pk)
        # A split order has one list: every half's packages, opened from
        # either half.
        halves = split_halves(order)
        # Auto-create Pack #1 if none exist — order_pack_scan.html's
        # "drag into a package" panel assumes at least one exists. Never
        # on a terminal (cancelled/returned) order, though: that would
        # write a Pack as a GET side effect on a dead order.
        if (not order_packs(order).exists()
                and order.status not in {"cancelled", "returned"}):
            Pack.objects.create(order=pack_holder(order), pack_number=1)
        packs = list(order_packs(order))
        # Item numbers run 1..N across the whole order rather than
        # restarting inside each package, so a number read off this
        # screen means the same thing on the printed list and the Excel.
        item_no = 0
        for p in packs:
            p.rows = _pack_roll_rows(p)
            p.weights = _pack_weights(p, p.rows)
            for r in p.rows:
                item_no += 1
                r["item_no"] = item_no
                r["unit_label"] = units.unit_short(r["unit"])
        net_kg, gross_kg = _order_weights([p.weights for p in packs])

        unassigned_count = OrderStockReservation.objects.filter(
            order__in=halves, pack__isnull=True).count()
        # Whoever packs without seeing the customer still needs to know
        # where the sacks go (erp.roles.sees_order_money).
        from erp.roles import sees_order_money
        deliver_to = None if sees_order_money(request.user) else _packing_list_delivery(order)

        return render(request, self.template_name, {
            "order": order,
            "number": combined_number(halves),
            "deliver_to": deliver_to,
            "packs": packs,
            "net_kg": net_kg,
            "gross_kg": gross_kg,
            "net_kg_estimated": any(p.weights["net_kg_estimated"] for p in packs),
            "unassigned_count": unassigned_count,
            "shipped": order.status in _SHIPPED_CLASS,
        })

    def post(self, request, pk):
        order = get_object_or_404(Order, pk=pk)
        if (request.POST.get("action") or "").strip() == "set_gross_kg":
            return _set_pack_gross_kg(request, order)
        # Same server-side lock as the reserve/assign endpoints — this
        # was previously only enforced by hiding the buttons in the UI,
        # leaving the endpoint itself open on a shipped order.
        if order.status in _SHIPPED_CLASS:
            return JsonResponse({"ok": False, "error": _gettext("The order has shipped — packing is locked.")}, status=400)
        if order.status in {"cancelled", "returned"}:
            return JsonResponse({"ok": False, "error": _gettext("A cancelled order can't be packed.")}, status=400)
        action = (request.POST.get("action") or "").strip()
        from .split_orders import order_packs, pack_holder

        if action == "add_pack":
            # Numbered on from every half's packages, made on the first half.
            next_n = (order_packs(order).aggregate(m=models.Max("pack_number"))["m"] or 0) + 1
            pack = Pack.objects.create(order=pack_holder(order), pack_number=next_n)
            return JsonResponse({
                "ok": True,
                "pack": {
                    "id": pack.pk,
                    "number": pack.pack_number,
                    "code": pack.code,
                    "qr_code_url": pack.qr_code_url,
                }
            })

        if action == "delete_pack":
            try:
                pack_id = int(request.POST.get("pack_id") or 0)
            except (TypeError, ValueError):
                return JsonResponse({"ok": False, "error": "Bad pack_id"}, status=400)
            pack = get_object_or_404(order_packs(order), pk=pack_id)
            # Refuse to delete the last remaining pack.
            if order_packs(order).count() <= 1:
                return JsonResponse({"ok": False, "error": "Cannot delete the only pack"}, status=400)
            had_goods = pack.stock_reservations.exists() or pack.catalog_items.exists()
            with transaction.atomic():
                pack.delete()  # SET_NULL releases its stock_reservations back to unassigned
                numbers = _renumber_packs(order)
            if had_goods:
                _packing_follows_packages(order, request.user)
            return JsonResponse({"ok": True, "numbers": numbers})

        if action == "reorder_packs":
            try:
                ids = [int(x) for x in (request.POST.get("pack_ids") or "").split(",") if x.strip()]
            except ValueError:
                return JsonResponse({"ok": False, "error": "Bad pack_ids"}, status=400)
            with transaction.atomic():
                current = set(order_packs(order).select_for_update(of=("self",))
                              .values_list("pk", flat=True))
                # Every package, each once — a stale screen that missed an
                # add or delete must not leave a package unnumbered.
                if len(ids) != len(current) or set(ids) != current:
                    return JsonResponse({"ok": False, "error": _gettext("The package list is out of date — refresh the page.")}, status=409)
                numbers = _renumber_packs(order, ids)
            return JsonResponse({"ok": True, "numbers": numbers})

        return JsonResponse({"ok": False, "error": "Unknown action"}, status=400)


def _set_pack_gross_kg(request, order):
    """Write what a package weighed on the scale; blank clears it. Open
    on a shipped order too: the weight is paperwork about the sack, it
    moves no stock, and papers are often finished after it has gone."""
    from decimal import Decimal, InvalidOperation
    if order.status in {"cancelled", "returned"}:
        return JsonResponse({"ok": False, "error": _gettext("A cancelled order can't be packed.")}, status=400)
    try:
        pack_id = int(request.POST.get("pack_id") or 0)
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "error": "Bad pack_id"}, status=400)
    from .split_orders import order_packs
    pack = get_object_or_404(order_packs(order), pk=pack_id)
    raw = (request.POST.get("gross_kg") or "").strip().replace(",", ".")
    try:
        value = Decimal(raw).quantize(Decimal("0.01")) if raw else None
    except InvalidOperation:
        value = Decimal("-1")
    if value is not None and not (Decimal("0") < value < Decimal("1000000")):
        return JsonResponse({"ok": False, "error": _gettext("Enter the weight in kg, e.g. 42.5")}, status=400)
    pack.gross_kg = value
    pack.save(update_fields=["gross_kg", "updated_at"])
    return JsonResponse({"ok": True, "gross_kg": str(value) if value is not None else ""})


def _renumber_packs(order, ordered_ids=None):
    """Number an order's packages 1..N — in their current order, or in
    ``ordered_ids`` when the packer has dragged them into a new one.

    Called after a delete to close the gap it leaves: without this,
    deleting #2 of three left #1 and #3, and since the last package can't
    be deleted, clearing them all left a lone #5 that new packages then
    counted on from.

    A package whose number changes gets its code rewritten and its QR
    cleared — the old QR carries the old number — and the label PDF
    draws a fresh one the next time it is printed.

    A split order's packages are numbered as one run across its halves,
    each keeping its own half's number in its code.

    Returns {pack_id: pack_number} for every package, for the screen to
    relabel its cards without a reload."""
    from django.utils import timezone
    from .split_orders import order_packs

    packs = list(order_packs(order))
    if ordered_ids is not None:
        by_id = {p.pk: p for p in packs}
        packs = [by_id[i] for i in ordered_ids]
    moving = [(n, p) for n, p in enumerate(packs, start=1) if p.pack_number != n]
    if moving:
        # Step every moving package aside first: a swap written straight
        # through would collide on unique_together (order, pack_number).
        top = max(p.pack_number for p in packs)
        for k, (_, p) in enumerate(moving, start=1):
            Pack.objects.filter(pk=p.pk).update(pack_number=top + k)
        now = timezone.now()
        for n, p in moving:
            Pack.objects.filter(pk=p.pk).update(
                pack_number=n, code=Pack.code_for(p.order, n), qr_code_url=None, updated_at=now)
    return {p.pk: n for n, p in enumerate(packs, start=1)}


# below is for receiving goods
# In future you need to combine them
class RawMaterialGoodCreate(CreateView):
    model = RawMaterialGood
    fields = "__all__"
    # form_class = RawMaterialGoodReceiptForm
    template_name = "operating/create_raw_material_good.html"
    success_url = reverse_lazy("operating:index")


class RawMaterialGoodReceiptCreate(CreateView):
    model = RawMaterialGoodReceipt
    form_class = RawMaterialGoodReceiptForm
    template_name = "operating/create_raw_material_good_receipt.html"
    success_url = reverse_lazy("operating:create_raw_material_good_receipt")


class RawMaterialGoodItemCreate(CreateView):
    model = RawMaterialGoodItem
    form_class = RawMaterialGoodItemForm
    template_name = "operating/create_raw_material_good_item.html"
    success_url = reverse_lazy("operating:create_raw_material_good_item")


# -------------------------------- function based views  -------------------------------- #

import openpyxl
from openpyxl.styles import Font, Border, Side, Alignment
from openpyxl.utils import get_column_letter


def export_packing_list_excel(request, pk):
    """The same list as the PDF, as a workbook you download and edit —
    that split is deliberate: the PDF is served inline for reading, this
    is the copy staff amend by hand before sending it on. Same columns,
    same item numbering, so the two documents can be read side by side."""
    from decimal import Decimal
    from accounting.services_accounts import brand_name_for
    from openpyxl.styles import PatternFill

    from .split_orders import combined_number, order_packs, split_halves

    order = Order.objects.get(pk=pk)
    packs = list(order_packs(order))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Packing List {pk}"

    headers = ["Pack", "No", "Product", "Variant", "Product Group", "SKU",
               "Barcode", "Meters", "Net kg", "Gross kg"]
    QTY_COL, NET_COL, GROSS_COL = 8, 9, 10
    last_col = len(headers)
    last_letter = get_column_letter(last_col)

    brand_line = brand_name_for()
    _order_dt = order.order_date or order.created_at.date()

    teal = "FF00696A"
    ws.merge_cells(f"A1:{last_letter}1")
    ws["A1"] = brand_line
    ws["A1"].font = Font(size=11, bold=True, color=teal)

    ws.merge_cells(f"A2:{last_letter}2")
    ws["A2"] = f"Packing List {order.pk}"
    ws["A2"].font = Font(size=16, bold=True)

    ws["A3"] = "Order No"
    ws["B3"] = combined_number(split_halves(order))
    ws["A4"] = "Date"
    ws["B4"] = _long_date(_order_dt, False)
    from erp.roles import sees_order_money
    if sees_order_money(request.user):
        ws["A5"], ws["B5"] = "Customer", _packing_list_customer(order) or "-"
    else:
        ws["A5"], ws["B5"] = "Deliver to", _packing_list_delivery(order) or "-"
    for r in (3, 4, 5):
        ws.cell(row=r, column=1).font = Font(bold=True)

    HEADER_ROW = 7
    header_fill = PatternFill("solid", fgColor="FFEAF2F1")
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=HEADER_ROW, column=col_num, value=header)
        cell.font = Font(bold=True, color=teal)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    thin = Side(style="thin", color="FFD8DFE7")
    medium = Side(style="medium", color="FFC9D3DC")
    grid = Border(left=thin, right=thin, top=thin, bottom=thin)

    row = HEADER_ROW + 1
    # Numbered 1..N across the whole order, matching the "No" column on
    # the PDF and the screen — not restarted inside each package.
    item_no = 0
    total_meters = Decimal("0")
    weights = []
    for pack in packs:
        pack_start_row = row
        rows = _pack_roll_rows(pack)
        weights.append(_pack_weights(pack, rows))

        for r in rows:
            item_no += 1
            total_meters += Decimal(r["quantity"] or 0)
            values = [pack.pack_number, item_no, r["title"], r["variant"],
                      r["product_group"], r["sku"], r["barcode"],
                      float(r["quantity"] or 0),
                      float(r["net_kg"]) if r["net_kg"] is not None else None, None]
            for col_index, value in enumerate(values, start=1):
                cell = ws.cell(row=row, column=col_index, value=value)
                cell.border = grid
                if col_index in (6, 7):  # SKU, barcode — see erp.xlsx_utils.TEXT
                    cell.number_format = "@"
                cell.alignment = Alignment(
                    horizontal="right" if col_index in (2, QTY_COL, NET_COL, GROSS_COL) else "left",
                    vertical="center")
            ws.cell(row=row, column=QTY_COL).number_format = '0.00" m"'
            # "~" marks a weight worked out from GSM rather than read off
            # the roll; the value underneath stays a number either way.
            ws.cell(row=row, column=NET_COL).number_format = (
                '"~"0.00' if r["net_kg_estimated"] else "0.00")
            row += 1

        if not rows:
            ws.cell(row=row, column=1, value=pack.pack_number)
            ws.cell(row=row, column=3, value="(empty)")
            for c in range(1, last_col + 1):
                ws.cell(row=row, column=c).border = grid
            row += 1

        # The pack number is one merged block down its own items, the way
        # it prints — plus a heavier rule where the package changes.
        # So is the sack's weight on the scale, which belongs to the sack
        # and not to any one roll in it.
        if row - pack_start_row > 1:
            ws.merge_cells(start_row=pack_start_row, start_column=1,
                           end_row=row - 1, end_column=1)
            ws.merge_cells(start_row=pack_start_row, start_column=GROSS_COL,
                           end_row=row - 1, end_column=GROSS_COL)
        merged_cell = ws.cell(row=pack_start_row, column=1)
        merged_cell.alignment = Alignment(horizontal="center", vertical="center")
        merged_cell.font = Font(bold=True, color=teal)
        gross = ws.cell(row=pack_start_row, column=GROSS_COL,
                        value=float(pack.gross_kg) if pack.gross_kg is not None else None)
        gross.number_format = "0.00"
        gross.alignment = Alignment(horizontal="right", vertical="center")
        for c in range(1, last_col + 1):
            cell = ws.cell(row=row - 1, column=c)
            cell.border = Border(left=thin, right=thin, top=thin, bottom=medium)

    # ── Totals, under the table, mirroring the PDF ───────────────────
    totals_row = row + 1
    net, gross = _order_weights(weights)
    for offset, (label, value) in enumerate((
        ("Total Packages", len(packs)),
        ("Total Items", item_no),
        ("Total Meters", float(total_meters)),
        ("Total Net kg", float(net) if net is not None else "-"),
        ("Total Gross kg", float(gross) if gross is not None else "-"),
    )):
        r = totals_row + offset
        lbl = ws.cell(row=r, column=last_col - 1, value=label)
        lbl.alignment = Alignment(horizontal="right")
        val = ws.cell(row=r, column=last_col, value=value)
        val.font = Font(bold=True)
        val.alignment = Alignment(horizontal="right")
        if label == "Total Meters":
            val.number_format = '0.00" m"'
            lbl.fill = header_fill
            val.fill = header_fill
        elif label == "Total Net kg" and any(w["net_kg_estimated"] for w in weights):
            val.number_format = '"~"0.00'
        elif label.endswith("kg"):
            val.number_format = "0.00"

    from erp.nejum_credit import set_credit_footer
    set_credit_footer(ws)

    ws.column_dimensions["A"].width = 8
    ws.column_dimensions["B"].width = 6
    ws.column_dimensions["C"].width = 38
    ws.column_dimensions["D"].width = 22
    for col in range(5, last_col + 1):
        ws.column_dimensions[get_column_letter(col)].width = 20
    # Header stays put while the list scrolls, and the filter lets staff
    # pull out one product group or one package before editing.
    ws.freeze_panes = ws.cell(row=HEADER_ROW + 1, column=1)
    if item_no:
        ws.auto_filter.ref = f"A{HEADER_ROW}:{last_letter}{row - 1}"

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    from erp.download_names import client_filename, disposition
    filename = client_filename(order.client_name(),
                               f"packing_list_{order.order_number or order.pk}.xlsx")
    response["Content-Disposition"] = disposition(filename, attachment=True)
    wb.save(response)
    return response


def _order_delete_allowed(request):
    """Only admins delete orders (views_warehouse._is_admin). Everyone else
    could once delete with a shared password; it defaulted to a word in this
    public repository, so it is gone. Returns (ok, error_message)."""
    from .views_warehouse import _is_admin
    if _is_admin(request.user):
        return True, None
    return False, _gettext("Only an admin may delete orders.")


@require_POST
def delete_order(request, pk):
    try:
        order = Order.objects.get(pk=pk)
    except Order.DoesNotExist:
        messages.error(request, "Order not found.")
        return redirect("operating:order_list")
    allowed, err = _order_delete_allowed(request)
    if not allowed:
        messages.error(request, err)
        return redirect("operating:order_detail", pk=order.pk)
    # A shipped/completed order's rolls are already cut and its money
    # posted — deleting it would cascade the consumed reservations away
    # WITHOUT restoring stock, orphan the current account sale movement, and (for
    # retail) crash on the defter entry's RESTRICT FK. Force the proper
    # path: re-open first (which reverses everything), then delete.
    if order.status in _SHIPPED_CLASS:
        from django.utils.translation import gettext as _
        messages.error(
            request,
            _("A completed or shipped order cannot be deleted — its stock and "
              "current account records would break. Reopen it first with "
              "'Re-open & Fix' on the order page, then delete it."),
        )
        return redirect("operating:order_detail", pk=order.pk)
    # Goods still on their way in for it are not wanted either — same as
    # cancelling, and a book admin's to decide the same way. A received
    # purchase is stock on the shelf and stays.
    from . import cancel_approval
    if frozen := cancel_approval.frozen_error(order):
        messages.error(request, frozen)
        return redirect("operating:order_detail", pk=order.pk)
    if cancel_approval.needs_approval(request.user, order):
        try:
            cancel_approval.request_approval(order, request.user, "delete",
                                             reason=request.POST.get("reason"))
        except cancel_approval.ApprovalError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, _gettext(
                "Deleting this order cancels supplier purchases still on their way in, so it "
                "was sent to a book admin for approval."))
        return redirect("operating:order_detail", pk=order.pk)
    cancelled = cancel_approval.delete_order(order, request.user)
    messages.success(request, _gettext("Order deleted."))
    if cancelled:
        messages.warning(request, _gettext(
            "Its supplier purchases awaiting delivery were cancelled with it: %(numbers)s")
            % {"numbers": ", ".join(cancelled)})
    return redirect("operating:order_list")


@login_required
@require_POST
def order_cancel_request_decide(request, pk):
    """A book admin approves or rejects a cancel request
    (operating.cancel_approval) — approving makes the change in their name."""
    from . import cancel_approval
    from .models import OrderCancelRequest
    req = get_object_or_404(OrderCancelRequest.objects.select_related("order"), pk=pk)
    order_pk = req.order_id
    decision = request.POST.get("decision")
    try:
        if decision == "approve":
            cancel_approval.approve(req, request.user)
        elif decision == "reject":
            cancel_approval.reject(req, request.user, request.POST.get("note"))
        else:
            raise cancel_approval.ApprovalError(_gettext("Approve or reject it."))
    except cancel_approval.ApprovalError as exc:
        messages.error(request, str(exc))
        return redirect("operating:order_detail", pk=order_pk)
    if decision == "approve" and req.action == "delete":
        messages.success(request, _gettext("Approved — the order was deleted."))
        return redirect("operating:order_list")
    messages.success(request, _gettext("Approved — the change was made.") if decision == "approve"
                     else _gettext("Rejected — the order is unchanged."))
    return redirect("operating:order_detail", pk=order_pk)


@require_POST
def bulk_delete_orders(request):
    """Delete a set of orders by id. Used by the order_list checkbox
    selection + floating "Delete selected" bar. Returns JSON with the
    count actually deleted so the JS can flash a confirmation.

    OrderItem.post_delete signals (stock restore + current account reversal) fire
    naturally as the cascade unfolds — no extra work needed here."""
    ids_raw = request.POST.getlist("order_ids[]") or request.POST.getlist("order_ids")
    if not ids_raw and request.content_type == "application/json":
        try:
            payload = json.loads(request.body.decode() or "{}")
            ids_raw = payload.get("order_ids") or []
        except (json.JSONDecodeError, UnicodeDecodeError):
            ids_raw = []
    ids = []
    for v in ids_raw:
        try:
            ids.append(int(v))
        except (TypeError, ValueError):
            pass
    if not ids:
        return JsonResponse({"ok": False, "error": "No order_ids supplied"}, status=400)
    allowed, err = _order_delete_allowed(request)
    if not allowed:
        return JsonResponse({"ok": False, "error": err}, status=403)
    # Only the orders of customers its reader may see, as delete_order is
    # guarded in the URLconf: an id from another business is simply not
    # among the orders found.
    from crm.models import of_books_in_reach, within_directories
    qs = of_books_in_reach(
        within_directories(Order.objects.filter(pk__in=ids), "contact", "company"),
        "current_account__book")
    # Same guard as delete_order: shipped orders must be re-opened first
    # (stock + money already posted). Skip them and tell the UI which.
    deletable = [o for o in qs if o.status not in _SHIPPED_CLASS]
    skipped_ids = [o.pk for o in qs if o.status in _SHIPPED_CLASS]
    # Iterate so each Order.delete() triggers its cascade signals
    # (OrderItem post_delete restores catalog stock; current account movement is
    # reversed). bulk delete via qs.delete() would still cascade but
    # we keep it per-row for predictable signal ordering on Postgres.
    # Goods still on their way in for it go with it — as on cancel, and a
    # book admin decides that the same way: anyone else's delete of such an
    # order is sent to them instead. A frozen order is left alone.
    from . import cancel_approval
    frozen_ids = [o.pk for o in deletable if cancel_approval.frozen_error(o)]
    deletable = [o for o in deletable if o.pk not in frozen_ids]
    requested = [o for o in deletable if cancel_approval.needs_approval(request.user, o)]
    deletable = [o for o in deletable if o not in requested]
    for o in requested:
        cancel_approval.request_approval(o, request.user, "delete")
    deleted_ids = [o.pk for o in deletable]  # capture BEFORE delete() nulls pk
    purchases_cancelled = []
    for o in deletable:
        purchases_cancelled += cancel_approval.delete_order(o, request.user)
    resp = {"ok": True, "deleted": len(deleted_ids),
            "deleted_ids": deleted_ids,
            "skipped_ids": skipped_ids + frozen_ids,
            "approval_requested": [o.order_number or o.pk for o in requested],
            "purchases_cancelled": purchases_cancelled}
    if skipped_ids:
        resp["warning"] = (
            _gettext("%(count)s completed orders were not deleted — re-open them first "
                     "with 'Re-open & Fix' on the order page.") % {"count": len(skipped_ids)}
        )
    return JsonResponse(resp)



def webclient_autocomplete(request):
    from authentication.models import WebClient
    query = request.GET.get("webclient_q", "").strip().lower()
    if not query:
        return HttpResponse("")
    clients = WebClient.objects.filter(
        Q(email__icontains=query) | Q(username__icontains=query) | Q(name__icontains=query)
    )[:10]
    if not clients:
        return HttpResponse("<div class='product_autocomplete_list'><ul><li style='color:#9ca3af;padding:10px;'>No web clients found</li></ul></div>")
    items = []
    for c in clients:
        name = escape(c.name or c.username)
        email = escape(c.email)
        items.append(
            f"<li onclick=\"selectWebClient({c.pk}, '{name.replace(chr(39), chr(92)+chr(39))}')\">"
            f"<strong>{name}</strong> <span style='color:#6b7280;'>— {email}</span></li>"
        )
    return HttpResponse(f"<div class='product_autocomplete_list'><ul>{''.join(items)}</ul></div>")


# escape(product.title) will turn < into &lt;, > into &gt;, & into &amp;, etc.
# This ensures that if a product title or variant SKU contains special characters (like <, >, &, or quotes), they won't break your HTML or allow malicious code to run.
def product_autocomplete(request):
    """Order-create/edit product search.

    What the list answers by default is "what can I ship": WAREHOUSE
    products, anything held on a shelf of the book being worked in
    (searched by warehouse name/SKU and by the linked catalog
    title/variant-sku, Turkish İ/ı-folded), with stock shown per
    warehouse. A product held in both places surfaces HERE.

    Catalog-only products — no warehouse row anywhere — are a different
    question, so they wait behind a click rather than padding every
    search. They are still reachable: most of the assortment sits on no
    shelf, and dropping them would make those products unsellable from
    this form. When the warehouse has no answer at all they open
    straight away, because there is then nothing to defer to.

    Every row is built by one `row()` skeleton so the two sources cannot
    drift apart in wording or badge shape. Appearance lives in
    erp/css/product_autocomplete.css.
    """
    from functools import reduce
    import operator as _op
    from django.utils.translation import gettext as _
    from .views_warehouse import _tr_ci_variants
    from .models import WarehouseProduct

    query = request.GET.get("product", "").strip().lower()
    if not query:
        return HttpResponse("")

    q_variants = _tr_ci_variants(query)

    def _fq(field):
        return reduce(_op.or_, (Q(**{f"{field}__icontains": v}) for v in q_variants))

    # ── 1) Warehouse hits, grouped by their catalog variant ──────────
    # Every book the member is assigned. A line off another book's shelf
    # is not billed to this one: the save sends it to that book's own
    # order. Each row names the books holding it, so the reader knows
    # whose stock it is before picking.
    allowed = _books_in_scope(request)
    # The book the form is working in, when it named one of them. Its
    # shelves are listed first, and it decides which shelf's cost a row
    # pre-fills with; see warehouse_cost.
    working_book_id = _picker_working_book_id(request, allowed)
    # With only one book, every row would carry the same badge.
    several_books = allowed.count() > 1

    order = ["name"]
    if working_book_id:
        order.insert(0, _book_first(working_book_id, "warehouse__accounting_book_id"))
    wh_rows = (
        WarehouseProduct.objects
        .filter(catalog_variant__isnull=False)
        .filter(warehouse__accounting_book__in=allowed)
        .filter(_fq("name") | _fq("sku")
                | _fq("catalog_variant__variant_sku")
                | _fq("catalog_variant__product__title"))
        .select_related("warehouse", "warehouse__accounting_book",
                        "catalog_variant__product__category")
        .prefetch_related("catalog_variant__product_variant_attribute_values"
                          "__product_variant_attribute")
        .order_by(*order)[:60]
    )
    # What is actually SELLABLE, not what is on the shelf: meters already
    # reserved into another order are spoken for, and offering them here is
    # how a roll gets promised twice. One query for the whole result set.
    from decimal import Decimal as _D
    from decimal import ROUND_HALF_UP as _ROUND_HALF_UP
    from .models import OrderStockReservation
    reserved_by_wp = {}
    for wp_id, meters in (OrderStockReservation.objects
                          .filter(warehouse_product__in=[w.pk for w in wh_rows], consumed=False)
                          .values_list("warehouse_product_id", "quantity")):
        reserved_by_wp[wp_id] = reserved_by_wp.get(wp_id, _D("0")) + (meters or _D("0"))

    # One row per variant, however many shelves hold it — a product is one
    # product, and two rows offering the same fabric only make the reader
    # choose between things they cannot tell apart. The shelves come with
    # it, and the stock item list on the card names the shelf (and, across
    # books, the book) of every barcode.
    #
    # This used to group by (variant, book) so a pick could say which book
    # it meant. The book is a fact about the ROLL, not about the product,
    # and reading it off the rolls says it exactly once, where it is true.
    #
    # Rows and their shelves keep the query's order, so whatever the
    # working book holds comes first.
    wh_groups = {}          # variant_id -> {"wp", "wps", "books", "stocks"}
    for wp in wh_rows:
        wh = wp.warehouse
        book = wh.accounting_book if (wh and wh.accounting_book_id) else None
        g = wh_groups.setdefault(
            wp.catalog_variant_id,
            {"wp": wp, "wps": [], "books": {}, "stocks": []})
        # Every shelf, because the cost shown falls back to what the stock
        # actually cost and one variant can stand on several of them.
        g["wps"].append(wp)
        if book is not None:
            g["books"][book.pk] = book.name
        free = (wp.quantity or _D("0")) - reserved_by_wp.get(wp.pk, _D("0"))
        g["stocks"].append((wh.name if wh else "", free, wp))
    wh_variant_ids = set(wh_groups.keys())

    # ── 2) Catalog-only fallback (nothing already shown as warehouse) ─
    products = (
        Product.objects.filter(
            _fq("title") | _fq("sku") | _fq("variants__variant_sku")
        )
        .select_related("category")
        .distinct()
        .prefetch_related("variants__product_variant_attribute_values"
                          "__product_variant_attribute")[:12]
    )
    # A row's price is worked out from its variant's cost (marketing/
    # pricing.py): every row's cost in one query, not one each.
    from marketing.models import attach_live_costs
    from marketing.pricing import book_costs, book_price
    attach_live_costs([wp.catalog_variant for wp in wh_rows]
                      + [v for p in products for v in p.variants.all()])
    # A stock row is priced from what the WORKING book's stock of it cost —
    # an order is billed to one book and ships off its shelves.
    costs_by_book = book_costs({wp.catalog_variant_id for wp in wh_rows})

    def js_str(s):
        """Escape string for safe use inside JS onclick single quotes"""
        return (s or "").replace("\\", "\\\\").replace("'", "\\'").replace('"', '&quot;').replace("\n", " ")

    def variant_pairs(variant):
        """Which variant of the product this is: [(name, value), …].

        The dropdown row shows the names too, because a bare value is often
        not self-describing — "yes" and "g54" say nothing on their own. Both
        read in the reader's language (catalog wording), the way the product
        page prints them; only shown, never saved on the order.
        """
        from marketing.attributes import attribute_label, display_value
        pairs = []
        for v in variant.product_variant_attribute_values.all():
            stored = (v.product_variant_attribute_value or "").strip()
            if not stored:
                continue
            raw_name = getattr(v.product_variant_attribute, "name", "") or ""
            pairs.append((attribute_label(raw_name) if raw_name.strip() else "",
                          display_value(raw_name, stored)))
        return pairs

    def variant_values(variant):
        """The values alone, for the order line the pick creates, where the
        product is already named and the card wants to stay short."""
        return ", ".join(value for _name, value in variant_pairs(variant))

    def sale_price(product, variant=None):
        """The SELLING price, or None: the variant's cost marked up
        (marketing/pricing.py). A product has no price of its own."""
        if variant:
            return variant.live_price or None
        return None

    # The USD/TRY rate, fetched at most once for the whole search rather
    # than per row. unit_cost_usd() would look it up again for every
    # TRY-priced shelf, which on a 60-row page is 60 lookups for one
    # number — the same reason _total_value_annotations inlines it.
    _rate = {}

    def usd_try_rate():
        if "v" not in _rate:
            _rate["v"] = WarehouseProduct._usd_try_rate()
        return _rate["v"]

    from erp.roles import is_sales_rep
    rep = is_sales_rep(request.user)

    def shelf_cost_usd(wp):
        """What one unit on THIS shelf cost, in USD, or None.

        Mirrors WarehouseProduct.unit_cost_usd — stored cost_usd first,
        then the purchase price converted from its own currency — but
        against the rate above instead of fetching one per call.
        """
        if wp.cost_usd is not None:
            return wp.cost_usd
        if wp.purchase_price is None:
            return None
        cur = (wp.purchase_currency or "USD").upper()
        if cur in ("USD", "EUR"):
            # EUR ≈ USD, coarse but better than nothing; same allowance
            # unit_cost_usd makes.
            return wp.purchase_price
        if cur == "TRY":
            rate = usd_try_rate()
            if rate and rate > 0:
                return (wp.purchase_price / rate).quantize(_D("0.0001"))
        return None

    def warehouse_cost(group):
        """The one cost this row pre-fills an order line with, or None.

        The WORKING BOOK's shelves decide it. Where shelves disagree they
        almost always disagree across books — Laleli and Ergene each
        bought the fabric, at their own price, 48 variants over — and an
        order line is billed to one book and shipped off that book's
        shelf. Quoting the other business's cost would describe stock
        this line is not going to move.

        Only when the working book holds none of it does this fall back
        to the highest on offer, which is the safe direction for a figure
        somebody is about to quote: overstating cost loses a little
        margin, understating it sells below cost.

        Every shelf's own cost is on its chip either way, so the number
        picked here is a default and not the whole answer.
        """
        mine = [c for c in (shelf_cost_usd(wp) for wp in group["wps"]
                            if working_book_id and wp.warehouse
                            and wp.warehouse.accounting_book_id == working_book_id)
                if c is not None]
        rest = [c for c in (shelf_cost_usd(wp) for wp in group["wps"])
                if c is not None]
        costs = mine or rest
        if not costs:
            return None
        # To the cent, like every other money figure here. A shelf cost
        # is stored to four places for valuation; a price someone is
        # about to be quoted is not.
        chosen = max(mine) if mine else max(rest)
        return chosen.quantize(_D("0.01"), rounding=_ROUND_HALF_UP)

    def price_cell(price, is_cost):
        """A cost fallback says so ON the row. It used to be an amber
        tint plus a title= tooltip, which is invisible to anyone not
        hovering — a rep reading this list was quoting purchase cost as
        if it were a sale price. The word is translated: "Cost" reads
        "Maliyet" for a Turkish reader."""
        if is_cost:
            return (
                f"<span class='pa-price pa-price--cost'>${price}"
                f"<small class='pa-price-note'>{escape(_('Cost'))}</small></span>"
            )
        return f"<span class='pa-price'>${price}</span>"

    def stock_cell(qty, allow_oversell):
        """Catalog stock — a plain count, no warehouse behind it."""
        if qty is None:
            return ""
        q = float(qty)
        if q > 0:
            state = "ok"
        elif allow_oversell:
            state = "backorder"
        else:
            state = "out"
        return (f"<span class='pa-stock pa-stock--{state}'>"
                f"{escape(_('Stock'))} {q:g}</span>")

    def warehouse_cells(stocks, with_cost=False):
        """Warehouse stock — named shelves and meters. At most three; the
        JS still receives the total.

        With `with_cost`, each shelf also carries what ITS stock cost.
        The same fabric stands in Laleli and in Ergene at two prices —
        two businesses that each bought it — and 48 variants here
        disagree that way. One number in the corner has to pick a side
        and then says nothing about the other; the chips can just show
        both, beside the meters they belong to, and the reader decides.
        """
        out = []
        for wh, q, wp in stocks[:3]:
            cost = shelf_cost_usd(wp) if with_cost else None
            money = (f"<small class='pa-stock-cost'>${cost.quantize(_D('0.01'), rounding=_ROUND_HALF_UP)}</small>"
                     if cost is not None else "")
            out.append(
                f"<span class='pa-stock pa-stock--wh'>"
                f"{escape((wh or '')[:14])} {float(q or 0):g} {escape(wp.unit_short)}{money}</span>")
        return "".join(out)

    def book_cell(books):
        """Which books hold this product. Drawn only for a member with
        more than one book — with a single book every row would carry the
        same badge, which tells the reader nothing and crowds the row. A
        product held by two businesses shows both, because that is the
        useful thing to know before opening it."""
        if not (several_books and books):
            return ""
        return "".join(
            f"<span class='pa-stock pa-stock--book'>{escape((n or '')[:18])}</span>"
            for n in sorted(books.values())
        )

    def row(sku, title, qualifier, price, is_cost, meta,
            js_args, extra_class=""):
        """The ONE row skeleton. Every result — warehouse or catalog —
        goes through here, so a product cannot be named one way on one
        row and another way three rows down, and the badges cannot drift
        apart. Appearance lives in erp/css/product_autocomplete.css; the
        only thing decided here is WHAT the row says.

        `qualifier` says which variant: [(name, value), …] pairs, or plain
        text for a variant with no values (named by its warehouse row). It
        gets a line of its own under the title — run on after it with a
        dash, title, names and values read as one wrapping sentence."""
        if isinstance(qualifier, str):
            qualifier = [("", qualifier)] if qualifier else []
        vals = "".join(
            "<span class='pa-val'>"
            + (f"<span class='pa-key'>{escape(n)}</span> " if n else "")
            + f"{escape(v)}</span>"
            for n, v in qualifier)
        return (
            f"<li class='pa-row {extra_class}' data-sku='{escape(sku)}' "
            f"onclick=\"selectProduct({js_args})\">"
            f"<span class='pa-main'><strong class='pa-title'>{escape(title)}</strong>"
            f"<code class='pa-sku'>{escape(sku)}</code>"
            + (f"<span class='pa-vals'>{vals}</span>" if vals else "")
            + "</span>"
            f"<span class='pa-meta'>{meta}{price_cell(price, is_cost)}</span>"
            f"</li>"
        )

    def render_item(product, variant, extra_class=""):
        """A catalog row: the variant is not on any shelf of this book."""
        allow_oversell = bool(getattr(product, "selling_while_out_of_stock", False))
        base_title = (product.title or "").strip()
        cat_js = js_str(product.category.name if product.category else "")

        sku = variant.variant_sku or ""
        price, is_cost = (sale_price(product, variant) or 0), False
        stock = variant.live_quantity
        qualifier = variant_pairs(variant)
        card_label = variant_values(variant)

        # The picked item's card must NAME the variant, not just the base
        # product — "2086 — Beyaz", never a bare "2086".
        title_js = js_str(f"{base_title} — {card_label}" if card_label else base_title)
        stock_arg = "null" if stock is None else f"{float(stock):g}"
        js_args = (f"'{escape(js_str(sku))}',true,"
                   f"'{title_js}',{price},'{cat_js}',{stock_arg},"
                   f"{'true' if allow_oversell else 'false'},"
                   f"{'true' if is_cost else 'false'},"
                   # Sold by count: said with the pick, so the card is drawn
                   # in its own shape at once rather than as a roll card
                   # that changes when the stock list arrives.
                   f"{'true' if product.sold_by_count else 'false'}")
        return row(sku, base_title, qualifier, price, is_cost,
                   stock_cell(stock, allow_oversell), js_args, extra_class)

    def render_wh_item(group):
        """A warehouse row: stock this book actually holds, per shelf."""
        wp = group["wp"]
        variant = wp.catalog_variant
        parent = variant.product
        display_name = (wp.name or parent.title or "").strip()
        base_title = (parent.title or "").strip()
        # Which variant: its attribute values, exactly as a catalog row says
        # it. The warehouse name is label text off the supplier's roll
        # ("STAR BLACKOUR 3.20 EN 05 KREM"), with typos that stopped it
        # matching the title, so rows showed the product name twice and
        # Turkish codes nobody could read. It is still SEARCHED (users type
        # Turkish); it is just not what the row is called. Only a variant
        # with no values (one named by its printed barcode) falls back to
        # the warehouse name, as there is nothing else to tell it apart.
        qualifier = variant_pairs(variant)
        card_label = variant_values(variant)
        if not qualifier and display_name and base_title \
                and display_name.lower() != base_title.lower():
            if display_name.lower().startswith(base_title.lower()):
                qualifier = display_name[len(base_title):].strip(" -–—·/")
            else:
                qualifier = display_name
            card_label = qualifier
        if not base_title:
            base_title, qualifier, card_label = (display_name or qualifier), "", ""

        sku = variant.variant_sku or ""
        allow_oversell = bool(getattr(parent, "selling_while_out_of_stock", False))
        # The working book's stock cost, marked up (marketing/pricing.py);
        # with no valued stock, the shelf's own figure marked up the same.
        # Always a price — staff still see each shelf's cost on its chip.
        sale = book_price(variant, working_book_id, costs_by_book,
                          shelf_cost=warehouse_cost(group))
        price, is_cost = (sale or 0), False
        total = sum((q or 0) for _wh, q, _wp in group["stocks"])
        title_js = js_str(f"{base_title} — {card_label}" if card_label else base_title)
        cat_js = js_str(parent.category.name if parent.category else "")
        # No book travels with the pick. A card can hold stock off several
        # shelves — that is what makes it one card — so the book is read
        # off each roll as it is ticked, and the save groups the line by
        # what was actually picked rather than by what the row guessed.
        js_args = (f"'{escape(js_str(sku))}',true,'{title_js}',{price},'{cat_js}',"
                   f"{float(total):g},{'true' if allow_oversell else 'false'},"
                   f"{'true' if is_cost else 'false'},"
                   f"{'true' if wp.sold_by_count else 'false'}")
        return row(sku, base_title, qualifier, price, is_cost,
                   book_cell(group["books"])
                   + warehouse_cells(group["stocks"], with_cost=not rep),
                   js_args)

    def note(text, cls):
        return (f"<li class='{cls}' onmousedown='event.preventDefault()'>"
                f"{escape(text)}</li>")

    items = []

    # ── Warehouse rows: the default answer ───────────────────────────
    # The cap used to be 8 and cut silently, so searching "PETEK" showed
    # seven colours of one fabric and hid the eighth with no sign anything
    # was missing. A list this size is still comfortable to scan, and
    # whatever doesn't fit now says so.
    WH_ROWS = 20
    wh_all = list(wh_groups.values())
    for group in wh_all[:WH_ROWS]:
        items.append(render_wh_item(group))
    if len(wh_all) > WH_ROWS:
        items.append(note(
            _("%(n)d more in the warehouse — type more to narrow it down")
            % {"n": len(wh_all) - WH_ROWS}, "pa-note"))

    # ── Catalog rows: on demand ──────────────────────────────────────
    # These are products no warehouse of this book holds — back-orders and
    # storefront-only goods. They stay reachable (44% of the catalog sits
    # on no shelf, and refusing to list them would make those unsellable
    # from this form) but they are not the answer to "what can I ship",
    # so they wait behind a click instead of padding every search.
    cand_variant_ids = [v.id for p in products for v in p.variants.all()]
    linked_ids = set(
        WarehouseProduct.objects
        .filter(catalog_variant_id__in=cand_variant_ids)
        .values_list("catalog_variant_id", flat=True)
    ) | wh_variant_ids

    CATALOG_ROWS = 12
    catalog_rows = []
    for product in products:
        if len(catalog_rows) >= CATALOG_ROWS:
            break
        matches_parent = (
            query in (product.title or "").lower()
            or query in (product.sku or "").lower()
        )
        # A product is sold as one of its variants, so only they are
        # offered; one with none yet has nothing to order.
        for variant in product.variants.all():
            if variant.id in linked_ids:
                continue
            if matches_parent or query in (variant.variant_sku or "").lower():
                catalog_rows.append((product, variant))

    if catalog_rows:
        # With nothing on the shelf there is no default answer to defer
        # TO — collapsing here would show a list whose every row is
        # hidden behind a click. So the fallback only hides when the
        # warehouse actually answered.
        hidden = bool(items)
        cls = "pa-catalog" if hidden else ""
        if hidden:
            items.append(
                f"<li class='pa-more' onmousedown='event.preventDefault()' "
                f"onclick=\"this.closest('.product_autocomplete_list')"
                f".classList.add('pa-expanded');this.remove()\">"
                f"{escape(_('%(n)d more in the catalog (not in a warehouse)') % {'n': len(catalog_rows)})}"
                f"</li>")
        items.append(f"<li class='pa-group {cls}'>"
                     f"{escape(_('Catalog — not in a warehouse'))}</li>")
        for product, variant in catalog_rows:
            items.append(render_item(product, variant, cls))

    if not items:
        items.append(note(_("No results found"), "pa-empty"))

    html = (f"<div class='product_autocomplete_list'>"
            f"<ul>{''.join(items)}</ul></div>")
    return HttpResponse(html)


@require_POST
def start_production(request):
    try:
        with transaction.atomic():
            print("your row index")
            print("got your post request bro")
            # for key, value in request.POST.items():
            #     print(f"{key}: {value}")
            print("pack count is:", request.POST.get("pack_count"))
            pack_count = request.POST.get("pack_count")
            order_item_id = request.POST.get("order_item_id")
            target_quantity_per_pack = request.POST.get("target_quantity_per_pack")
            print("target_quantity_per_pack:", target_quantity_per_pack)

            if not pack_count or not target_quantity_per_pack or not order_item_id:
                return HttpResponseBadRequest("Missing required fields")

            try:
                pack_count = int(pack_count)
                target_quantity_per_pack = int(target_quantity_per_pack)
            except (ValueError, TypeError):
                return HttpResponseBadRequest("Invalid number format")

            order_item = OrderItem.objects.get(pk=order_item_id)

            order_item.target_quantity_per_pack = target_quantity_per_pack
            order_item.save(update_fields=["target_quantity_per_pack"])

            print("your order item id is:", order_item_id)
            for _ in range(pack_count):
                order_item_unit = OrderItemUnit(
                    order_item=order_item,
                    quantity=target_quantity_per_pack,
                    status="scheduled",
                )
                # order_item_unit.save()
                # order_item_unit.qr_code_url = generate_qr_for_order_item_unit(
                #     order_item_unit, status=order_item_unit.status
                # )
                # order_item_unit.save(update_fields="qr_code_url")
                try:
                    order_item_unit.full_clean()  # Trigger model field validation
                    order_item_unit.save()
                    order_item_unit.qr_code_url = generate_qr_for_order_item_unit(
                        order_item_unit, status=order_item_unit.status
                    )
                    order_item_unit.save(update_fields=["qr_code_url"])
                except ValidationError as ve:
                    print("💥 Validation Error on OrderItemUnit:")
                    print(ve.message_dict)
                    traceback.print_exc()
                    return HttpResponse(
                        f"<span style='color:red;'>❌ Validation Error: {ve.message_dict}</span>",
                        status=400,
                    )
            qr_url = reverse(
                "operating:generate_pdf_qr_for_order_item_units", args=[order_item.pk]
            )
            return HttpResponse(
                # '<a href="{% url \'operating:generate_pdf_qr_for_order_item_units\' item.pk %}" class="print_barcode_button" target="_blank">Print QR Labels</a>'
                f'<a href="{qr_url}" class="print_barcode_button" target="_blank">Print QR Labels</a>'
                # "<span>Hello</span>"
            )
    except Exception as e:
        return HttpResponse(
            f"<span style='color:red;'>❌ Error: {str(e)}</span>", status=500
        )


from io import BytesIO
from PIL import Image
import requests
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
import os


def generate_pdf_qr_for_order_item_units(request, pk):
    order_item = OrderItem.objects.get(pk=pk)
    order_item_units = order_item.units.all()

    # This object is an in-memory buffer that will hold the file content. It acts as a stream, allowing us to read from or write to it as if it were a file on disk.
    buffer = BytesIO()
    # page_width, page_height = letter
    # page_width = 2 * inch
    # page_height = 3 * inch
    # 2 by 3 inches
    width, height = 2 * inch, 3 * inch
    pdf = canvas.Canvas(buffer, pagesize=(width, height))

    for unit in order_item_units:
        # load qr image from url
        qr_url = unit.qr_code_url
        try:
            qr_response = requests.get(qr_url)
            qr_response.raise_for_status()
            qr_image_pil = Image.open(BytesIO(qr_response.content)).convert("RGB")
        except Exception as e:
            # continue  # Skip this unit if QR can't be loaded
            return HttpResponse('<p class="error">something went wrong</p>')

        # # save temporarily to save into PDF
        # temp_path = f"/tmp/temp_qr_pdf_{unit.pk}.png"
        # qr_img.save(temp_path)
        qr_width, qr_height = qr_image_pil.size
        scale = (1.6 * inch) / qr_width  # scale to fit
        qr_width_scaled = qr_width * scale
        qr_height_scaled = qr_height * scale

        # Draw QR image
        pdf.drawInlineImage(
            qr_image_pil,
            x=(width - qr_width_scaled) / 2,
            y=height - qr_height_scaled - 0.7 * inch,
            width=qr_width_scaled,
            height=qr_height_scaled,
        )

        # Add OrderItem display name
        pdf.setFont("Helvetica", 9)
        pdf.drawCentredString(width / 2, 0.7 * inch, order_item.display_name())

        # Add Unit ID
        pdf.setFont("Helvetica-Bold", 10)
        pdf.drawCentredString(width / 2, 0.5 * inch, f"Unit #{unit.pk}")

        pdf.showPage()

    pdf.save()
    buffer.seek(0)

    return HttpResponse(
        buffer,
        content_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="order_item_{pk}_qr.pdf"'
        },
    )


def _long_date(d, is_tr):
    """August 20, 2026, or day-month-year in Turkish. strftime("%B") spells
    the month in the server process's C locale, which on the deploy box is
    neither of ours — so the name comes from Django's own month catalogue,
    which follows the active language."""
    from django.utils.dates import MONTHS
    month = MONTHS[d.month]
    if is_tr:
        return f"{d.day} {month} {d.year}"
    return f"{month} {d.day}, {d.year}"


def _packing_list_doc_qr(order):
    """One QR for the whole document, top-right. Per-PACKAGE QRs stay on
    the package labels (pack_label) where a scanner meets a package; on the
    combined list they were one-per-table and left no room for the pack
    column, so this identifies the order instead."""
    import json
    import segno
    from PIL import Image
    buf = BytesIO()
    segno.make(json.dumps({"order_id": order.pk, "doc": "packing_list"}),
               error="m").save(buf, kind="png", scale=6, border=1)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


def order_packing_list_pdf(request, pk):
    """The whole order on ONE table, not a table per package: the package
    is a column of merged cells instead, so item numbers, column widths
    and the totals read continuously down the page. Served inline —
    it opens in a browser tab; the Excel export is the one you download
    and edit."""
    from decimal import Decimal
    from accounting.services_accounts import brand_name_for, house_address_lines
    from django.utils.translation import get_language
    from .models import Order
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.platypus import Image as RLImage
    from .order_notifications import _ensure_pdf_fonts

    from .split_orders import combined_number, order_packs, split_halves

    order = get_object_or_404(Order, pk=pk)
    packs = list(order_packs(order))

    lang = (get_language() or 'tr').lower()
    is_tr = lang.startswith('tr')

    labels = {
        'title': pgettext("document title", "Packing List"),
        'order_no': _gettext("Order No"),
        'date': _gettext("Date"),
        'item_no': "No",
        'pack': _gettext("Pack"),
        'product': _gettext("Product"),
        'variant': _gettext("Variant"),
        'product_group': _gettext("Product Group"),
        'barcode': _gettext("Barcode"),
        'quantity': _gettext("Meters"),
        'net_kg': _gettext("Net kg"),
        'total_packages': _gettext("Total Packages"),
        'total_items': _gettext("Total Items"),
        'total_meters': _gettext("Total Meters"),
        'total_net': _gettext("Total Net Weight"),
        'total_gross': _gettext("Total Gross Weight"),
        'estimated': _gettext("~ worked out from the fabric's GSM and width"),
        'empty_pack': _gettext("(empty)"),
        'no_items': _gettext("Nothing has been packed for this order yet."),
    }

    font = _ensure_pdf_fonts() or "Helvetica"
    font_bold = f"{font}-Bold" if font != "Helvetica" else "Helvetica-Bold"

    TEAL = colors.HexColor("#00696A")
    RULE = colors.HexColor("#E2E8EE")
    MUTED = colors.HexColor("#6B7280")

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=15 * mm,
        leftMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
        title=f"{labels['title']} {order.pk}",
    )
    FULL_W = 180 * mm  # A4 minus the 15mm margins

    brand_style = ParagraphStyle(
        name="BrandStyle", fontName=font_bold, fontSize=11, leading=14,
        textColor=TEAL, spaceAfter=2,
    )
    title_style = ParagraphStyle(
        name="TitleStyle", fontName=font_bold, fontSize=20, leading=24,
        textColor=colors.HexColor("#0F1419"), spaceAfter=8,
    )
    normal_style = ParagraphStyle(
        name="NormalStyle", fontName=font, fontSize=10, leading=14,
        textColor=colors.HexColor("#333333"),
    )
    cell_style = ParagraphStyle(
        name="CellStyle", parent=normal_style, fontSize=9, leading=11.5,
        textColor=colors.HexColor("#111111"),
    )
    num_style = ParagraphStyle(name="NumStyle", parent=cell_style, alignment=2)
    ctr_style = ParagraphStyle(
        name="CtrStyle", parent=cell_style, alignment=1, fontName=font_bold,
        textColor=TEAL,
    )
    th_style = ParagraphStyle(
        name="ThStyle", parent=cell_style, fontName=font_bold, fontSize=8,
        textColor=TEAL,
    )
    th_ctr_style = ParagraphStyle(name="ThCtrStyle", parent=th_style, alignment=1)
    th_num_style = ParagraphStyle(name="ThNumStyle", parent=th_style, alignment=2)
    totals_lbl_style = ParagraphStyle(
        name="TotalsLbl", parent=cell_style, alignment=2, textColor=MUTED,
    )
    totals_val_style = ParagraphStyle(
        name="TotalsVal", parent=cell_style, alignment=2, fontName=font_bold,
    )

    story = []

    # ── Header: brand + document identity left, document QR top-right ──
    party_label, party = _packing_list_party(order, request.user)

    brand_line = brand_name_for()
    _order_dt = order.order_date or order.created_at.date()

    from .order_notifications import brand_flowable
    head_left = [
        brand_flowable(brand_line, brand_style.fontName, brand_style.fontSize,
                       brand_style.textColor, leading=brand_style.leading,
                       space_after=brand_style.spaceAfter),
    ]
    # The house's address under its name, as on the other documents.
    address = house_address_lines()
    if address:
        head_left.append(Paragraph(
            "<br/>".join(escape(line) for line in address),
            ParagraphStyle(name="HouseAddress", parent=normal_style, fontSize=8,
                           leading=10.5, textColor=MUTED, spaceAfter=6)))
    head_left += [
        # The list is numbered by the order's own id — the same 270 that
        # is in the URL of the packing screen this PDF prints.
        Paragraph(f"{labels['title']} {order.pk}", title_style),
        Paragraph(f"<b>{labels['order_no']}:</b> {combined_number(split_halves(order))}", normal_style),
        Paragraph(f"<b>{labels['date']}:</b> {_long_date(_order_dt, is_tr)}", normal_style),
        Paragraph(f"<b>{party_label}:</b> {escape(party) if party else '-'}", normal_style),
    ]

    qr_io = BytesIO()
    _packing_list_doc_qr(order).save(qr_io, format="PNG")
    qr_io.seek(0)
    qr_img = RLImage(qr_io, width=26 * mm, height=26 * mm)
    qr_img.hAlign = 'RIGHT'

    head_tbl = Table([[head_left, qr_img]], colWidths=[FULL_W - 30 * mm, 30 * mm])
    head_tbl.setStyle(TableStyle([
        ('VALIGN', (0, 0), (0, 0), 'BOTTOM'),
        ('VALIGN', (1, 0), (1, 0), 'TOP'),
        ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
    ]))
    story.append(head_tbl)
    story.append(Spacer(1, 14))

    # ── One table for every package ──────────────────────────────────
    data = [[
        Paragraph(labels['pack'], th_ctr_style),
        Paragraph(labels['item_no'], th_style),
        Paragraph(labels['product'], th_style),
        Paragraph(labels['variant'], th_style),
        Paragraph(labels['product_group'], th_style),
        Paragraph(labels['barcode'], th_style),
        Paragraph(labels['quantity'], th_num_style),
        Paragraph(labels['net_kg'], th_num_style),
    ]]
    # The package each row belongs to, and the last row of every package.
    # The pack column is not a merged cell: reportlab cannot break a table
    # inside a span, so one package taller than a page failed the whole
    # PDF. The number goes on the package's first row instead, and again
    # at the top of a page the package runs onto.
    row_packs = [None]
    pack_ends = []
    weights = []

    def kg(value, estimated=False):
        return f"{'~' if estimated else ''}{value:.2f}" if value is not None else "-"

    def pack_cell(pack):
        # The sack's weight on the scale goes under its number, in the
        # pack column — it belongs to the sack, not to any roll in it.
        if pack.gross_kg is None:
            return Paragraph(str(pack.pack_number), ctr_style)
        return Paragraph(f"{pack.pack_number}<br/><font size=7 color='#6B7280'>"
                         f"{pack.gross_kg:.2f} kg</font>", ctr_style)
    item_no = 0
    total_meters = Decimal("0")

    # A barcode has no spaces, so its cell cannot wrap — it has to fit on
    # one line. LZK0300003477 is 26mm at 9pt, and so is a plain 13-digit
    # EAN; the column is sized to the widest code on this list (padding
    # included), and the Product column, which wraps, gives up the room.
    from reportlab.pdfbase.pdfmetrics import stringWidth
    CELL_PAD = 10  # LEFTPADDING + RIGHTPADDING below, in points
    BARCODE_MIN_W, BARCODE_MAX_W = 32 * mm, 45 * mm
    rows_by_pack = [(pack, _pack_roll_rows(pack)) for pack in packs]
    widest = max((stringWidth(str(r['barcode']), font, cell_style.fontSize)
                  for _, rows in rows_by_pack for r in rows), default=0)
    barcode_w = min(max(widest + CELL_PAD + 1 * mm, BARCODE_MIN_W), BARCODE_MAX_W)

    def barcode_cell(code):
        # Longer than even the widest column allows (the longest on file
        # is 18 characters): shrink the type, and past 6pt let it break
        # mid-code rather than run out of the cell.
        room = barcode_w - CELL_PAD
        size = cell_style.fontSize
        width = stringWidth(code, font, size)
        if width <= room:
            return Paragraph(code, cell_style)
        size = max(6, size * room / width)
        return Paragraph(
            code, ParagraphStyle(name="BarcodeStyle", parent=cell_style,
                                 fontSize=size, leading=size + 2,
                                 wordWrap="CJK"))

    for pack, rows in rows_by_pack:
        first = len(data)
        weights.append(_pack_weights(pack, rows))
        if not rows:
            data.append([
                pack_cell(pack),
                "",
                Paragraph(labels['empty_pack'], cell_style),
                "", "", "", "", "",
            ])
            row_packs.append(pack)
        for row in rows:
            item_no += 1
            if row['quantity'] is not None:
                total_meters += row['quantity']
            data.append([
                pack_cell(pack) if len(data) == first else "",
                Paragraph(str(item_no), cell_style),
                Paragraph(
                    f"{row['title']}<br/><font size=8 color='#6B7280'>{row['sku']}</font>",
                    cell_style),
                Paragraph(row['variant'], cell_style),
                Paragraph(row['product_group'], cell_style),
                barcode_cell(str(row['barcode'])),
                Paragraph(f"{row['quantity']:.2f} m" if row['quantity'] is not None else "-",
                          num_style),
                Paragraph(kg(row['net_kg'], row['net_kg_estimated']), num_style),
            ])
            row_packs.append(pack)
        pack_ends.append(len(data) - 1)

    class PackTable(Table):
        """Puts the package number back on the first row of the part that
        goes over onto the next page, when it lands mid-package."""
        def split(self, availWidth, availHeight):
            parts = super().split(availWidth, availHeight)
            if len(parts) == 2:
                top, rest = parts
                # The rest repeats the header row, then carries on.
                rest_packs = [None] + self.row_packs[len(top._cellvalues):]
                top.row_packs, rest.row_packs = self.row_packs, rest_packs
                if len(rest._cellvalues) > 1 and rest._cellvalues[1][0] == "":
                    rest._cellvalues[1][0] = pack_cell(rest_packs[1])
            return parts

    if len(data) == 1:
        story.append(Paragraph(labels['no_items'], normal_style))
    else:
        tbl = PackTable(data,
                    # Product Group needs 28mm to keep its header on one
                    # line; the barcode column is sized above, and the
                    # Product column takes whatever is left of 180mm.
                    colWidths=[16 * mm, 10 * mm, 68 * mm - barcode_w, 24 * mm,
                               28 * mm, barcode_w, 19 * mm, 15 * mm],
                    repeatRows=1)
        tbl.row_packs = row_packs
        style_cmds = [
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('VALIGN', (0, 1), (0, -1), 'TOP'),
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#EAF2F1")),
            ('LINEBELOW', (0, 0), (-1, 0), 0.8, TEAL),
            # No rule across the pack column inside a package, so its
            # rows read as one block under the number.
            ('LINEBELOW', (1, 1), (-1, -1), 0.4, RULE),
            ('BOX', (0, 0), (-1, -1), 0.6, colors.HexColor("#C9D3DC")),
            ('LINEAFTER', (0, 0), (1, -1), 0.4, RULE),
            ('BACKGROUND', (0, 1), (0, -1), colors.HexColor("#FAFCFB")),
            ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
            ('LEFTPADDING', (0, 0), (-1, -1), 5),
            ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ]
        for last in pack_ends:
            # A rule the full width of the table wherever the package
            # changes.
            style_cmds.append(('LINEBELOW', (0, last), (-1, last), 0.8,
                               colors.HexColor("#C9D3DC")))
        tbl.setStyle(TableStyle(style_cmds))
        story.append(tbl)

        # ── Totals, right-aligned under the table ────────────────────
        story.append(Spacer(1, 10))
        net, gross = _order_weights(weights)
        estimated = any(w['net_kg_estimated'] for w in weights)
        totals = [
            (labels['total_packages'], str(len(packs))),
            (labels['total_items'], str(item_no)),
            (labels['total_net'], kg(net, estimated) + (" kg" if net is not None else "")),
            (labels['total_gross'], kg(gross) + (" kg" if gross is not None else "")),
            (labels['total_meters'], f"{total_meters:.2f} m"),
        ]
        totals_tbl = Table(
            [[Paragraph(lbl, totals_lbl_style), Paragraph(val, totals_val_style)]
             for lbl, val in totals],
            colWidths=[40 * mm, 30 * mm], hAlign='RIGHT',
        )
        totals_tbl.setStyle(TableStyle([
            ('LINEABOVE', (0, 0), (-1, 0), 0.8, TEAL),
            ('LINEABOVE', (0, -1), (-1, -1), 0.4, RULE),
            ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor("#EAF2F1")),
            ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
            ('LEFTPADDING', (0, 0), (-1, -1), 6),
            ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ]))
        story.append(totals_tbl)
        if estimated:
            story.append(Spacer(1, 6))
            story.append(Paragraph(labels['estimated'], ParagraphStyle(
                name="NoteStyle", parent=cell_style, fontSize=8, textColor=MUTED, alignment=2)))

    from erp.nejum_credit import draw_credit
    doc.build(story, onFirstPage=draw_credit, onLaterPages=draw_credit)
    buffer.seek(0)

    response = HttpResponse(buffer, content_type='application/pdf')
    # inline, not attachment: this one is for reading in a browser tab.
    # Downloading-and-editing is what the Excel export is for.
    from erp.download_names import client_filename, disposition
    response['Content-Disposition'] = disposition(client_filename(
        order.client_name(), f"packing_list_{order.order_number or order.pk}.pdf"))
    return response


def get_order_status(request, order_id):

    try:
        order = Order.objects.get(pk=order_id)
        return JsonResponse(
            {
                "id": order.pk,
                "status": order.get_status_display(),
                "created_at": order.created_at.isoformat(),
                "updated_at": order.updated_at.isoformat(),
                "items": [
                    {
                        "id": item.pk,
                        "product_category": (
                            item.product.category.name if item.product else ""
                        ),
                        "product_sku": item.product.sku,
                        "product_title": item.product.title,
                        "description": item.description,
                        "quantity": str(item.quantity),
                        "status": item.get_status_display(),
                        "unit_of_measurement": item.product.unit_of_measurement,
                    }
                    for item in order.items.all()
                ],
            }
        )
    except Order.DoesNotExist:
        return JsonResponse({"error": "Order not found"}, status=404)


@csrf_exempt
def update_order_ettn(request, order_id):
    """Update order with ETTN (e-Arşiv invoice number)"""
    if request.method != 'PATCH':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    try:
        order = Order.objects.get(pk=order_id)
        data = json.loads(request.body)
        
        ettn = data.get('ettn')
        invoice_date = data.get('invoice_date')
        
        if ettn:
            order.ettn = ettn
        if invoice_date:
            order.invoice_date = invoice_date
        
        order.save()
        
        return JsonResponse({
            'success': True,
            'message': 'ETTN updated successfully',
            'order_id': order.pk,
            'ettn': order.ettn
        }, status=200)
    except Order.DoesNotExist:
        return JsonResponse({'error': 'Order not found'}, status=404)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
def get_order_detail_api(request, user_id, order_id):
    """Get order detail including ETTN for web clients"""
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    try:
        from authentication.models import WebClient
        
        # Get web client
        try:
            web_client = WebClient.objects.get(pk=user_id)
        except WebClient.DoesNotExist:
            return JsonResponse({'error': 'User not found'}, status=404)
        
        # Get order
        order = Order.objects.get(pk=order_id, web_client=web_client)
        
        # Build order data
        order_data = {
            'id': order.pk,
            'order_number': f'ORD-{order.pk}',
            'status': order.status,
            'status_display': dict(
                order._meta.get_field('status').choices
            ).get(order.status) if order.status else None,
            'created_at': order.created_at.isoformat(),
            'updated_at': order.updated_at.isoformat(),
            'ettn': order.ettn,
            'invoice_date': order.invoice_date.isoformat() if order.invoice_date else None,
            
            # Payment info
            'payment_id': order.payment_id,
            'payment_status': order.payment_status,
            'payment_method': order.payment_method,
            
            # Pricing
            'original_currency': order.original_currency,
            'original_price': str(order.original_price) if order.original_price else None,
            'paid_currency': order.paid_currency,
            'paid_amount': str(order.paid_amount) if order.paid_amount else None,
            'exchange_rate': str(order.exchange_rate) if order.exchange_rate else None,
            
            # Card info
            'card_type': order.card_type,
            'card_association': order.card_association,
            'card_last_four': order.card_last_four,
            
            # Addresses
            'delivery_address_title': order.delivery_address_title,
            'delivery_address': order.delivery_address,
            'delivery_city': order.delivery_city,
            'delivery_country': order.delivery_country,
            'delivery_phone': order.delivery_phone,
            
            'billing_address_title': order.billing_address_title,
            'billing_address': order.billing_address,
            'billing_city': order.billing_city,
            'billing_country': order.billing_country,
            'billing_phone': order.billing_phone,
            
            # Items
            'items': [
                {
                    'id': item.pk,
                    'product_sku': item.product.sku,
                    'product_title': item.product.title,
                    'product_image': getattr(item.product.card_photo, 'file_url', None),
                    'product_variant_sku': item.product_variant.variant_sku if item.product_variant else None,
                    'quantity': str(item.quantity),
                    'price': str(item.price),
                    'subtotal': str(item.subtotal()) if item.quantity and item.price else None,
                    'description': item.description,
                    'status': item.status,
                    # Custom Curtain Fields
                    'is_custom_curtain': item.is_custom_curtain,
                    'custom_fabric_used_meters': str(item.custom_fabric_used_meters) if item.custom_fabric_used_meters else None,
                    'custom_attributes': {
                        'mounting_type': item.custom_mounting_type,
                        'pleat_type': item.custom_pleat_type,
                        'pleat_density': item.custom_pleat_density,
                        'width': str(item.custom_width) if item.custom_width else None,
                        'height': str(item.custom_height) if item.custom_height else None,
                        'wing_type': item.custom_wing_type,
                    } if item.is_custom_curtain else None,
                }
                for item in order.items.all()
            ]
        }
        
        return JsonResponse(order_data, status=200)
    except Order.DoesNotExist:
        return JsonResponse({'error': 'Order not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
def create_web_order(request):
    """API endpoint to create orders from web checkout.

    Only for a signed-in customer: they are read off the token their
    login issued (authentication.client_tokens), never off the body, which
    anybody could fill with somebody else's id. Each line goes to the book
    its stock belongs to (operating.web_orders.lines_by_book) — the rolls
    the customer picked, held at once, to their warehouse's book — and is
    charged to the customer's contact's current account there. A cart off
    two books' shelves becomes two orders tied by one split_group, as the
    order form makes them."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    from uuid import uuid4
    from accounting.services_accounts import SplitCurrencyClash, align_split_account_currency
    from authentication.client_tokens import client_from
    from operating.split_orders import combined_number
    from operating.web_orders import WebOrderRefused, customer_for_order, lines_by_book

    web_client = client_from(request)
    if web_client is None:
        return JsonResponse({'error': 'Sign in again'}, status=401)

    try:
        data = json.loads(request.body)

        # Every line names the variant the customer chose. One that names
        # none, or one the catalog no longer has, refuses the whole order
        # before anything is written: saved without it, the order would
        # either lose the line or not say which colour to send.
        lines = []
        unknown = []
        for item_data in data.get('items', []):
            product_sku = (item_data.get('product_sku') or '').strip()
            variant_sku = (item_data.get('product_variant_sku') or '').strip()
            variant = None
            if variant_sku:
                # Scoped by product too: the same variant SKU string (e.g.
                # "red-m") can exist under more than one product.
                qs = ProductVariant.objects.filter(variant_sku__iexact=variant_sku)
                if product_sku:
                    qs = qs.filter(product__sku__iexact=product_sku)
                variant = qs.select_related('product').first()
            if variant is None:
                unknown.append(variant_sku or product_sku)
                continue
            lines.append((item_data, variant.product, variant))
        if unknown:
            raise WebOrderRefused(
                "Some items in the cart are not in the catalog as chosen.", unknown=unknown)

        with transaction.atomic():
            groups = lines_by_book([(item_data, variant) for item_data, _p, variant in lines],
                                   ship_to=data.get('delivery_country') or '')
            product_of = {id(item_data): product for item_data, product, _v in lines}
            variant_of = {id(item_data): variant for item_data, _p, variant in lines}
            split_group = uuid4() if len(groups) > 1 else None
            orders = []
            for book, parts in groups:
                contact, account, currency = customer_for_order(
                    web_client, data.get('original_currency'), book=book)
                if split_group:
                    # One currency across the halves, the website's.
                    try:
                        align_split_account_currency(account, currency)
                    except SplitCurrencyClash as exc:
                        raise WebOrderRefused(str(exc))
                order = Order.objects.create(
                    web_client=web_client,
                    contact=contact,
                    # The person who ordered is charged, never a company
                    # they may be filed under: said here, so nothing that
                    # re-reads the account moves it to the company's.
                    charge_contact_personally=True,
                    current_account=account,
                    currency=currency,
                    split_group=split_group,
                    status=data.get('status', 'pending'),
                    notes=data.get('notes', ''),

                    # Payment fields
                    payment_id=data.get('payment_id'),
                    payment_method=data.get('payment_method'),
                    payment_status=data.get('payment_status'),
                    card_type=data.get('card_type'),
                    card_association=data.get('card_association'),
                    card_last_four=data.get('card_last_four'),

                    # Pricing fields
                    original_currency=data.get('original_currency'),
                    original_price=data.get('original_price'),
                    paid_currency=data.get('paid_currency'),
                    paid_amount=data.get('paid_amount'),
                    exchange_rate=data.get('exchange_rate'),

                    # Delivery address
                    delivery_address_title=data.get('delivery_address_title'),
                    delivery_address=data.get('delivery_address'),
                    delivery_city=data.get('delivery_city'),
                    delivery_country=data.get('delivery_country'),
                    delivery_phone=data.get('delivery_phone'),

                    # Billing address
                    billing_address_title=data.get('billing_address_title'),
                    billing_address=data.get('billing_address'),
                    billing_city=data.get('billing_city'),
                    billing_country=data.get('billing_country'),
                    billing_phone=data.get('billing_phone'),
                )

                for item_data, picked_quantity, rolls in parts:
                    # Get custom curtain attributes if present
                    custom_attrs = item_data.get('custom_attributes', {}) or {}
                    is_custom = item_data.get('is_custom_curtain', False)

                    line = OrderItem.objects.create(
                        order=order,
                        product=product_of[id(item_data)],
                        product_variant=variant_of[id(item_data)],
                        quantity=(picked_quantity if picked_quantity is not None
                                  else _as_line_decimal(item_data.get('quantity', 1))),
                        price=_as_line_decimal(item_data.get('price', 0)),
                        description=item_data.get('description', ''),
                        # Custom Curtain Fields
                        is_custom_curtain=is_custom,
                        custom_mounting_type=custom_attrs.get('mountingType') if is_custom else None,
                        custom_pleat_type=custom_attrs.get('pleatType') if is_custom else None,
                        custom_pleat_density=custom_attrs.get('pleatDensity') if is_custom else None,
                        custom_width=custom_attrs.get('width') if is_custom else None,
                        custom_height=custom_attrs.get('height') if is_custom else None,
                        custom_wing_type=custom_attrs.get('wingType') if is_custom else None,
                        custom_fabric_used_meters=item_data.get('custom_fabric_used_meters') if is_custom else None,
                    )
                    # The rolls the customer picked, held for this order
                    # now: they were promised on the page. Lines of "this
                    # many" reserve nothing — staff pick them at packing,
                    # as for manual orders.
                    for roll, quantity in rolls:
                        held, capped, err = _create_roll_reservation(order, line, roll, quantity, None)
                        if err or capped:
                            raise WebOrderRefused(
                                "Some of the rolls in the cart are no longer available.", [roll.pk])
                orders.append(order)

            lead = orders[0]
            return JsonResponse({
                'success': True,
                'order_id': lead.pk,
                'order_number': (combined_number(orders) if split_group
                                 else lead.order_number or f"DK{str(lead.pk).zfill(7)}"),
                'orders': [{'order_id': o.pk, 'order_number': o.order_number} for o in orders],
            }, status=201)

    except WebOrderRefused as refused:
        return JsonResponse({'error': str(refused), 'gone': refused.gone,
                             'unknown': refused.unknown, 'blocked': refused.blocked}, status=409)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        return JsonResponse({
            'error': 'Order creation failed',
            'details': str(e)
        }, status=500)


# -------------------------------- Order Tracking API -------------------------------- #

@answers_in_storefront_language
@csrf_exempt
def track_order(request):
    """
    API endpoint for tracking orders by order_number.
    
    GET /operating/orders/track/?order_number=DK0000001
    
    Returns order details including status, tracking info, and items.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET method required'}, status=405)
    
    order_number = request.GET.get('order_number', '').strip()
    
    if not order_number:
        return JsonResponse({
            'error': 'order_number parameter is required'
        }, status=400)
    
    try:
        # Try to find by order_number first
        order = Order.objects.filter(order_number__iexact=order_number).first()
        
        # If not found, try to find by ID (for backward compatibility)
        if not order and order_number.isdigit():
            order = Order.objects.filter(pk=int(order_number)).first()
        
        if not order:
            return JsonResponse({
                'success': False,
                'error': _gettext("Order not found"),
                'message': _gettext("No order matches this order number.")
            }, status=404)
        
        # Get order items
        items = []
        for item in order.items.all():
            item_data = {
                'product_sku': item.product.sku if item.product else None,
                'product_title': item.product.title if item.product else 'Unknown',
                'product_image': getattr(item.product.card_photo, 'file_url', None) if item.product else None,
                'variant_sku': item.product_variant.variant_sku if item.product_variant else None,
                'quantity': str(item.quantity),
                'price': str(item.price),
                'status': item.status,
                # Custom Curtain Fields
                'is_custom_curtain': item.is_custom_curtain,
                'custom_fabric_used_meters': str(item.custom_fabric_used_meters) if item.custom_fabric_used_meters else None,
                'custom_attributes': {
                    'mounting_type': item.custom_mounting_type,
                    'pleat_type': item.custom_pleat_type,
                    'pleat_density': item.custom_pleat_density,
                    'width': str(item.custom_width) if item.custom_width else None,
                    'height': str(item.custom_height) if item.custom_height else None,
                    'wing_type': item.custom_wing_type,
                } if item.is_custom_curtain else None,
            }
            items.append(item_data)
        
        # Build response
        response_data = {
            'success': True,
            'order': {
                'id': order.pk,
                'order_number': order.order_number or f"DK{str(order.pk).zfill(7)}",
                'status': order.status,
                'status_display': dict(order._meta.get_field('status').choices).get(order.status, order.status) if order.status else None,
                'created_at': order.created_at.isoformat() if order.created_at else None,
                'updated_at': order.updated_at.isoformat() if order.updated_at else None,
                
                # Tracking Info
                'carrier': order.carrier,
                'carrier_display': dict(order._meta.get_field('carrier').choices).get(order.carrier, order.carrier) if order.carrier else None,
                'tracking_number': order.tracking_number,
                'shipped_at': order.shipped_at.isoformat() if order.shipped_at else None,
                'delivered_at': order.delivered_at.isoformat() if order.delivered_at else None,
                
                # Pricing
                'original_currency': order.original_currency,
                'original_price': str(order.original_price) if order.original_price else None,
                'paid_currency': order.paid_currency,
                'paid_amount': str(order.paid_amount) if order.paid_amount else None,
                
                # Delivery Address
                'delivery_address': {
                    'title': order.delivery_address_title,
                    'address': order.delivery_address,
                    'city': order.delivery_city,
                    'country': order.delivery_country,
                    'phone': order.delivery_phone,
                },
                
                # Items
                'items': items,
                'total_items': len(items),
            }
        }
        
        return JsonResponse(response_data)
        
    except Exception as e:
        return JsonResponse({
            'success': False,
            'error': _gettext("Order lookup error"),
            'details': str(e)
        }, status=500)


@answers_in_storefront_language
@csrf_exempt
def update_order_status(request, order_id):
    """
    API endpoint for updating order status and tracking information.
    
    POST /operating/orders/<order_id>/update-status/
    
    Body:
    {
        "status": "shipped",  # pending, confirmed, preparing, shipped, delivered, etc.
        "carrier": "yurtici",       # yurtici, mng, aras, ptt, ups
        "tracking_number": "123456789"
    }
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST method required'}, status=405)
    
    try:
        order = Order.objects.get(pk=order_id)

        data = json.loads(request.body)

        # Funnel through the shared atomic helper so this API can't ship
        # an order without cutting its reserved rolls or without cargo.
        from .views_warehouse import apply_order_status_change
        ok, code = apply_order_status_change(
            order,
            (data.get('status') or order.status),
            carrier=data.get('carrier'),
            tracking=data.get('tracking_number'),
            user=request.user if getattr(request, 'user', None) and request.user.is_authenticated else None,
        )
        if not ok:
            if code == "cargo_required":
                return JsonResponse({'error': _gettext("Enter carrier and tracking or receipt number to complete the order.")}, status=400)
            if code == "insufficient_reservation":
                from .views_warehouse import reservation_shortfall_message
                return JsonResponse({'error': reservation_shortfall_message(order)}, status=400)
            if code == "order_cancelled_terminal":
                return JsonResponse({'error': _gettext("A cancelled order can't be re-opened.")}, status=400)
            if code == "cancel_requires_reopen":
                from .views_warehouse import CANCEL_REQUIRES_REOPEN_MSG
                return JsonResponse({'error': str(CANCEL_REQUIRES_REOPEN_MSG)}, status=400)
            if code == "goods_not_received":
                from .views_warehouse import GOODS_NOT_RECEIVED_MSG
                return JsonResponse({'error': str(GOODS_NOT_RECEIVED_MSG)}, status=400)
            if code == "needs_all_books":
                from .views_warehouse import SPLIT_NEEDS_ALL_BOOKS_MSG
                return JsonResponse({'error': str(SPLIT_NEEDS_ALL_BOOKS_MSG)}, status=403)
            if code == "needs_cancel_approval":
                from .views_warehouse import NEEDS_CANCEL_APPROVAL_MSG
                return JsonResponse({'error': str(NEEDS_CANCEL_APPROVAL_MSG)}, status=403)
            if code == "cancel_pending":
                from .views_warehouse import CANCEL_PENDING_MSG
                return JsonResponse({'error': str(CANCEL_PENDING_MSG)}, status=409)
            return JsonResponse({'error': _gettext("Status update error"), 'details': (code or '').replace('error:', '')}, status=500)

        return JsonResponse({
            'success': True,
            'message': _gettext("Order status updated"),
            'order_number': order.order_number,
            'status': order.status,
            'carrier': order.carrier,
            'tracking_number': order.tracking_number
        })

    except Order.DoesNotExist:
        return JsonResponse({
            'error': _gettext("Order not found")
        }, status=404)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        return JsonResponse({
            'error': _gettext("Status update error"),
            'details': str(e)
        }, status=500)


# ============================================================
# ORDER ANALYTICS DASHBOARD
# ============================================================

from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Sum, Count, Avg, F
from django.db.models.functions import TruncDate, TruncWeek, TruncMonth, TruncYear
from datetime import datetime, timedelta
from decimal import Decimal


class OrderAnalytics(LoginRequiredMixin, View):
    """
    Optimized order analytics dashboard with caching for 10K+ users.
    - Uses Django cache for expensive queries
    - Minimized database queries with values_list
    - Single aggregated queries where possible
    """
    template_name = "operating/order_analytics.html"
    
    # Time-window presets exposed in the UI.
    RANGE_DAYS = {"7d": 7, "30d": 30, "90d": 90, "180d": 180, "365d": 365}

    @staticmethod
    def _granularity(days):
        """Pick chart bucket size so the trend line is readable for any
        window — daily for short ranges, weekly mid, monthly for a year."""
        if days <= 31:
            return "daily"
        if days <= 180:
            return "weekly"
        return "monthly"

    def get(self, request):
        from django.utils import timezone
        from django.db.models import Sum, Count, F, Value, DecimalField, Case, When
        from django.db.models.functions import Coalesce, Round, TruncDate, TruncWeek, TruncMonth
        from accounting.models import CurrentAccount
        from datetime import datetime, time

        DEC = DecimalField(max_digits=16, decimal_places=2)

        # ── Filters ──────────────────────────────────────────────
        channel = request.GET.get("channel", "all")        # all | web | manual
        if channel not in ("all", "web", "manual"):
            channel = "all"

        product_type = request.GET.get("product_type", "all")  # all | custom | fabric
        if product_type not in ("all", "custom", "fabric"):
            product_type = "all"

        # Time window — a custom from/to date range (YYYY-MM-DD) takes
        # priority over the preset buttons. The end date is inclusive
        # (covers the whole day). If only one bound or an invalid date
        # is given we fall back to the preset range.
        custom_start_raw = (request.GET.get("start") or "").strip()
        custom_end_raw = (request.GET.get("end") or "").strip()
        custom_range = False
        custom_start = custom_end = ""
        rng = request.GET.get("range", "30d")
        if rng not in self.RANGE_DAYS:
            rng = "30d"

        if custom_start_raw and custom_end_raw:
            try:
                sd = datetime.strptime(custom_start_raw, "%Y-%m-%d").date()
                ed = datetime.strptime(custom_end_raw, "%Y-%m-%d").date()
                if sd > ed:
                    sd, ed = ed, sd  # tolerate reversed inputs
                start_date = timezone.make_aware(datetime.combine(sd, time.min))
                end_date = timezone.make_aware(datetime.combine(ed, time.max))
                days = max((ed - sd).days, 1)
                custom_range = True
                custom_start, custom_end = sd.isoformat(), ed.isoformat()
            except (ValueError, TypeError):
                custom_range = False

        if not custom_range:
            days = self.RANGE_DAYS[rng]
            end_date = timezone.now()
            start_date = end_date - timedelta(days=days)

        # Sales = orders in window, excluding cancelled / returned (not revenue).
        EXCLUDED = ["cancelled", "returned"]
        base_orders = Order.objects.filter(
            created_at__gte=start_date, created_at__lte=end_date
        ).exclude(status__in=EXCLUDED)
        # The page ranks customers by name, so it counts only the orders
        # of customers its reader may see (crm.Directory).
        from crm.models import of_books_in_reach, within_directories
        base_orders = of_books_in_reach(
            within_directories(base_orders, "contact", "company"),
            "current_account__book")

        # Channel predicates — partition EVERY order so web + manual
        # always reconciles with the total. Web = placed through the
        # online store (has a web_client). Manual = anything entered by
        # staff (no web_client), whether or not a customer is attached
        # yet. This matches the business meaning: "internet satışı" vs
        # "manuel satış".
        web_q = Q(web_client_id__isnull=False)
        manual_q = Q(web_client_id__isnull=True)

        if channel == "web":
            filtered_orders = base_orders.filter(web_q)
        elif channel == "manual":
            filtered_orders = base_orders.filter(manual_q)
        else:
            filtered_orders = base_orders
        filtered_ids = list(filtered_orders.values_list("id", flat=True))

        # ── Money — computed from OrderItem lines so it's correct for
        #    BOTH web orders (carry original_price) and manual/B2B orders
        #    (which don't). unit_cost mirrors OrderItem.unit_cost():
        #    the variant's live cost (its stock's average, else its
        #    stored cost), else 0. ──
        from marketing.models import live_cost_expr
        unit_cost_expr = Coalesce(
            live_cost_expr("product_variant__"),
            Value(Decimal("0")), output_field=DEC,
        )
        #    Each line is rounded to cents BEFORE it is summed, exactly as
        #    OrderItem.subtotal() does in Python, so these rollups add up to
        #    the same money the order pages and the Excel export show. Summing
        #    the raw products instead lets sub-cent tails pool into a total
        #    that is off by a cent or more from the orders behind it.
        #    Postgres ROUND(numeric, 2) rounds half away from zero, which is
        #    the ROUND_HALF_UP the model side uses.
        #
        #    IN BASE CURRENCY, every figure on this page. An order is shown
        #    in its customer's currency and recorded to the book in base;
        #    a page that adds many orders together is the book's view, and
        #    summing the raw prices would add euros to dollars. Each line's
        #    revenue is carried across at the rate its own order was raised
        #    at (NULL = an order in base, worth one to one). Costs come from
        #    the catalog, which already keeps them in base, so only the
        #    revenue side converts — which is also why this no longer
        #    mirrors OrderItem.unit_cost(), whose job is to state a cost in
        #    the ORDER's currency for the order page.
        #
        #    A stamped currency_rate only exists once an order completes; an
        #    open order in a foreign currency floats at today's published
        #    rate (Order.rate_to_base). Those have no column to read, so they
        #    are asked one by one and fed in as literals — falling back to 1
        #    would count an open euro order's euros as dollars.
        floating = {}
        for o in (base_orders.filter(currency__isnull=False, currency_rate__isnull=True)
                  .select_related("currency")):
            floating.setdefault(o.rate_to_base(), []).append(o.pk)
        order_rate = Case(
            When(order__currency_rate__isnull=False, then=F("order__currency_rate")),
            *[When(order_id__in=ids, then=Value(rate)) for rate, ids in floating.items()],
            default=Value(Decimal("1")),
            output_field=DecimalField(max_digits=16, decimal_places=8),
        )
        line_rev = Round(F("quantity") * F("price") * order_rate, 2, output_field=DEC)

        items = OrderItem.objects.filter(order_id__in=filtered_ids)
        if product_type == "custom":
            items = items.filter(is_custom_curtain=True)
        elif product_type == "fabric":
            items = items.filter(is_custom_curtain=False)

        money = items.aggregate(
            revenue=Coalesce(Sum(line_rev, output_field=DEC), Value(Decimal("0"), output_field=DEC)),
        )
        total_revenue = money["revenue"] or Decimal("0")
        # Cost line by line, as the order page states it (OrderItem.
        # unit_cost_base): the rolls held for the line and any purchase
        # still coming at their own cost, the catalog cost (unit_cost_expr)
        # only for the rest. That can't be said in SQL, so the lines are
        # read once and the known costs fetched for every order together.
        from decimal import ROUND_HALF_UP
        from .order_purchases import known_line_costs_for, line_unit_cost
        known = known_line_costs_for(filtered_ids)
        total_cost = Decimal("0")
        for pk, order_id, qty, catalog in (items.annotate(catalog=unit_cost_expr)
                                           .values_list("pk", "order_id", "quantity", "catalog")):
            unit = line_unit_cost(known.get(order_id, {}).get(pk), qty, catalog)
            total_cost += ((qty or Decimal("0")) * unit).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
        total_profit = total_revenue - total_cost
        total_orders = filtered_orders.count()
        avg_order = (total_revenue / total_orders) if total_orders else Decimal("0")
        margin_pct = (total_profit / total_revenue * 100) if total_revenue else Decimal("0")

        # ── Channel split — always from base_orders so both web & manual
        #    show regardless of the channel filter selection. ──
        def _channel_money(qfilter):
            ids = list(base_orders.filter(qfilter).values_list("id", flat=True))
            rev = OrderItem.objects.filter(order_id__in=ids).aggregate(
                r=Coalesce(Sum(line_rev, output_field=DEC), Value(Decimal("0"), output_field=DEC))
            )["r"] or Decimal("0")
            return {"orders": len(ids), "revenue": float(rev)}
        web_split = _channel_money(web_q)
        manual_split = _channel_money(manual_q)

        # ── Trend line ──
        gran = self._granularity(days)
        trunc = {"daily": TruncDate, "weekly": TruncWeek, "monthly": TruncMonth}[gran]("order__created_at")
        trend = list(
            OrderItem.objects.filter(order_id__in=filtered_ids)
            .annotate(bucket=trunc)
            .values("bucket")
            .annotate(
                revenue=Sum(line_rev, output_field=DEC),
                orders=Count("order", distinct=True),
            )
            .order_by("bucket")
        )
        fmt = {"daily": "%d %b", "weekly": "%d %b", "monthly": "%b %Y"}[gran]
        trend_labels, trend_rev, trend_cnt = [], [], []
        for t in trend:
            if t["bucket"]:
                trend_labels.append(t["bucket"].strftime(fmt))
                trend_rev.append(float(t["revenue"] or 0))
                trend_cnt.append(t["orders"])

        # ── Top products (by revenue) ──
        top_products = list(
            items.values("product__title", "product__sku")
            .annotate(
                qty=Coalesce(Sum("quantity"), Value(Decimal("0"), output_field=DEC)),
                revenue=Sum(line_rev, output_field=DEC),
                orders=Count("order", distinct=True),
            )
            .order_by("-revenue")[:12]
        )
        for p in top_products:
            p["qty"] = float(p["qty"] or 0)
            p["revenue"] = float(p["revenue"] or 0)
        prod_labels = [(p["product__title"] or "—")[:24] for p in top_products[:8]]
        prod_rev = [p["revenue"] for p in top_products[:8]]

        # ── Top customers — merge company / contact / web-client rankings ──
        cust = []
        for r in (OrderItem.objects.filter(order_id__in=filtered_ids, order__company__isnull=False)
                  .values("order__company__id", "order__company__name")
                  .annotate(spent=Sum(line_rev, output_field=DEC), orders=Count("order", distinct=True))):
            cust.append({"kind": "company", "id": r["order__company__id"],
                         "name": r["order__company__name"] or "—",
                         "spent": float(r["spent"] or 0), "orders": r["orders"]})
        for r in (OrderItem.objects.filter(order_id__in=filtered_ids,
                                            order__company__isnull=True,
                                            order__contact__isnull=False)
                  .values("order__contact__id", "order__contact__name")
                  .annotate(spent=Sum(line_rev, output_field=DEC), orders=Count("order", distinct=True))):
            cust.append({"kind": "contact", "id": r["order__contact__id"],
                         "name": r["order__contact__name"] or "—",
                         "spent": float(r["spent"] or 0), "orders": r["orders"]})
        for r in (OrderItem.objects.filter(order_id__in=filtered_ids, order__web_client__isnull=False)
                  .values("order__web_client__id", "order__web_client__name", "order__web_client__username")
                  .annotate(spent=Sum(line_rev, output_field=DEC), orders=Count("order", distinct=True))):
            nm = r["order__web_client__name"] or r["order__web_client__username"] or "Web customer"
            cust.append({"kind": "web", "id": r["order__web_client__id"],
                         "name": nm, "spent": float(r["spent"] or 0), "orders": r["orders"]})
        cust.sort(key=lambda c: c["spent"], reverse=True)
        top_customers = cust[:10]

        # Attach current account snapshot for company / contact customers.
        comp_ids = [c["id"] for c in top_customers if c["kind"] == "company"]
        cont_ids = [c["id"] for c in top_customers if c["kind"] == "contact"]
        current_account_by_company, current_account_by_contact = {}, {}
        if comp_ids:
            for ca in CurrentAccount.objects.filter(company_id__in=comp_ids).select_related("default_currency").order_by("pk"):
                current_account_by_company.setdefault(ca.company_id, ca)
        if cont_ids:
            for ca in CurrentAccount.objects.filter(contact_id__in=cont_ids).select_related("default_currency").order_by("pk"):
                current_account_by_contact.setdefault(ca.contact_id, ca)
        for c in top_customers:
            ca = current_account_by_company.get(c["id"]) if c["kind"] == "company" else \
                (current_account_by_contact.get(c["id"]) if c["kind"] == "contact" else None)
            if ca:
                c["current_account"] = {
                    "pk": ca.pk, "code": ca.code, "name": ca.name,
                    "balance": float(ca.cached_balance or 0),
                    "abs_balance": float(ca.absolute_balance or 0),
                    "label": str(ca.balance_label),
                    "symbol": ca.display_currency_symbol or "",
                }
            else:
                c["current_account"] = None

        # ── Status distribution (for the mix bar) ──
        status_rows = list(base_orders.values("status").annotate(n=Count("id")).order_by("-n"))

        context = {
            "summary": {
                "total_orders": total_orders,
                "total_revenue": float(total_revenue),
                "total_profit": float(total_profit),
                "total_cost": float(total_cost),
                "avg_order": float(avg_order),
                "margin_pct": round(float(margin_pct), 1),
            },
            "web_split": web_split,
            "manual_split": manual_split,
            "trend_labels": json.dumps(trend_labels),
            "trend_rev": json.dumps(trend_rev),
            "trend_cnt": json.dumps(trend_cnt),
            "channel_chart": json.dumps([web_split["revenue"], manual_split["revenue"]]),
            "prod_labels": json.dumps(prod_labels),
            "prod_rev": json.dumps(prod_rev),
            "top_products": top_products,
            "top_customers": top_customers,
            "status_rows": status_rows,
            "range": rng,
            "channel": channel,
            "product_type": product_type,
            "granularity": gran,
            "custom_range": custom_range,
            "custom_start": custom_start,
            "custom_end": custom_end,
        }
        return render(request, self.template_name, context)


@method_decorator(login_required, name="dispatch")
class WebOrderStatusEdit(View):
    """
    Dedicated view for updating shipping status of web orders.
    Only accessible for  orders with web_client (web orders).
    """
    template_name = "operating/web_order_status.html"
    
    def get(self, request, pk):
        from .models import ORDER_STATUS_CHOICES, CARRIER_CHOICES
        
        order = get_object_or_404(Order, pk=pk)
        
        # Only allow web orders
        if not order.web_client and not order.is_guest_order:
            messages.error(request, "This is not a web order.")
            return redirect('operating:order_detail', pk=pk)
        
        # English status choices for admin UI
        status_choices_en = [
            ("pending", "Pending"),
            ("confirmed", "Confirmed"),
            ("preparing", "Preparing"),
            ("shipped", "Shipped"),
            ("in_transit", "In Transit"),
            ("out_for_delivery", "Out for Delivery"),
            ("delivered", "Delivered"),
            ("cancelled", "Cancelled"),
            ("returned", "Returned"),
        ]
        
        carrier_choices_en = carrier_choices_for(order)
        
        context = {
            'order': order,
            'status_choices': status_choices_en,
            'carrier_choices': carrier_choices_en,
        }
        return render(request, self.template_name, context)
    
    def post(self, request, pk):
        from django.utils import timezone
        
        order = get_object_or_404(Order, pk=pk)
        
        # Only allow web orders
        if not order.web_client and not order.is_guest_order:
            messages.error(request, "This is not a web order.")
            return redirect('operating:order_detail', pk=pk)
        
        # English status choices for admin UI
        status_choices_en = [
            ("pending", "Pending"),
            ("confirmed", "Confirmed"),
            ("preparing", "Preparing"),
            ("shipped", "Shipped"),
            ("in_transit", "In Transit"),
            ("out_for_delivery", "Out for Delivery"),
            ("delivered", "Delivered"),
            ("cancelled", "Cancelled"),
            ("returned", "Returned"),
        ]
        
        carrier_choices_en = carrier_choices_for(order)
        
        # Get form data
        new_status = request.POST.get('status')
        carrier = request.POST.get('carrier')
        tracking_number = request.POST.get('tracking_number')

        # Same atomic funnel as the detail page + JSON API: cargo gate +
        # reservation → stock-out conversion can't be bypassed here.
        from .views_warehouse import apply_order_status_change
        ok, code = apply_order_status_change(
            order, (new_status or order.status),
            carrier=carrier, tracking=tracking_number, user=request.user,
        )
        if not ok:
            if code == "cargo_required":
                messages.error(request, _gettext("Enter carrier and tracking or receipt number to complete the order."))
            elif code == "insufficient_reservation":
                from .views_warehouse import reservation_shortfall_message
                messages.error(request, reservation_shortfall_message(order))
            elif code == "order_cancelled_terminal":
                messages.error(request, _gettext("A cancelled order can't be re-opened."))
            elif code == "cancel_requires_reopen":
                from .views_warehouse import CANCEL_REQUIRES_REOPEN_MSG
                messages.error(request, CANCEL_REQUIRES_REOPEN_MSG)
            elif code == "goods_not_received":
                from .views_warehouse import GOODS_NOT_RECEIVED_MSG
                messages.error(request, GOODS_NOT_RECEIVED_MSG)
            elif code == "needs_all_books":
                from .views_warehouse import SPLIT_NEEDS_ALL_BOOKS_MSG
                messages.error(request, SPLIT_NEEDS_ALL_BOOKS_MSG)
            elif code == "needs_cancel_approval":
                from .views_warehouse import NEEDS_CANCEL_APPROVAL_MSG
                messages.error(request, NEEDS_CANCEL_APPROVAL_MSG)
            elif code == "cancel_pending":
                from .views_warehouse import CANCEL_PENDING_MSG
                messages.error(request, CANCEL_PENDING_MSG)
            else:
                messages.error(request, _gettext("The order could not be updated: %(error)s") % {"error": (code or '').replace('error:', '')})
            next_url = request.POST.get('next') or request.GET.get('next')
            return redirect(next_url or reverse('operating:order_detail', kwargs={'pk': order.pk}))

        status_label = dict(status_choices_en).get(new_status, new_status)
        messages.success(request, f"Order status updated successfully: {status_label}")

        # Honour ?next= so callers can return the user to the detail page
        # (where the inline status changer lives) instead of the dedicated
        # legacy edit screen.
        next_url = request.POST.get('next') or request.GET.get('next')
        if next_url:
            return redirect(next_url)
        # Default: bounce back to the order detail page.
        return redirect('operating:order_detail', pk=order.pk)

# -----------------------------------------------------------------------------
# HTMX / API Views
# -----------------------------------------------------------------------------

def raw_material_search(request):
    """
    Returns JSON list of raw materials matching the query.
    Used for BOM autocomplete.
    """
    query = request.GET.get("q", "")
    if len(query) < 2:
        return JsonResponse([], safe=False)

    materials = RawMaterialGood.objects.filter(
        Q(name__icontains=query) | Q(sku__icontains=query)
    ).prefetch_related('items', 'items__receipt').values("id", "name", "sku", "unit_of_measurement", "quantity")[:10]

    results = []
    for mat in materials:
        # Calculate latest cost
        # We can't easily do this in the header query without complex subqueries or annotations
        # Since we limit to 10, a separate query per item is acceptable or we use the prefetch if we iterate objects
        # But we used .values(). Let's fetch objects instead to use methods or easy related lookups
        pass 

    # Re-doing the query to return objects to easily property/related access
    materials_objs = RawMaterialGood.objects.filter(
        Q(name__icontains=query) | Q(sku__icontains=query)
    ).prefetch_related('items', 'items__receipt')[:10]

    for mat in materials_objs:
        # Find latest item by receipt date
        latest_item = mat.items.select_related('receipt').order_by('-receipt__date', '-id').first()
        cost = latest_item.unit_cost if latest_item else 0

        results.append({
            "id": mat.id,
            "name": mat.name,
            "sku": mat.sku,
            "unit": mat.unit_of_measurement,
            "stock": mat.quantity or 0,
            "cost": cost
        })
    
    return JsonResponse(results, safe=False)


class RawMaterialGoodList(ListView):
    model = RawMaterialGood
    template_name = "operating/raw_material_good_list.html"
    context_object_name = "raw_materials"
    paginate_by = 20

    def get_queryset(self):
        queryset = super().get_queryset()
        search_query = self.request.GET.get('search', '').strip()
        
        if search_query:
            queryset = queryset.filter(
                Q(name__icontains=search_query) |
                Q(sku__icontains=search_query) |
                Q(supplier_sku__icontains=search_query)
            )
        return queryset.order_by('-created_at')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search_query'] = self.request.GET.get('search', '')
        return context


@require_POST
def create_raw_material_good_json(request):
    from django.forms import modelform_factory
    
    try:
        RawMaterialGoodForm = modelform_factory(RawMaterialGood, fields="__all__")
        form = RawMaterialGoodForm(request.POST, request.FILES)
        
        if form.is_valid():
            instance = form.save()
            return JsonResponse({
                "success": True,
                "message": f"Raw Material '{instance.name}' created successfully.",
                "data": {
                    "id": instance.pk,
                    "name": instance.name,
                    "sku": instance.sku
                }
            })
        else:
            # Convert form errors to a simple string
            errors = dict(form.errors.items())
            error_msg = "Validation failed"
            if errors:
                first_field = list(errors.keys())[0]
                first_error = errors[first_field][0]
                error_msg = f"{first_field}: {first_error}"
                
            return JsonResponse({
                "success": False,
                "errors": error_msg,
                "field_errors": errors
            })
            
    except Exception as e:
        return JsonResponse({"success": False, "errors": str(e)})


@require_POST
def create_raw_material_good_receipt_json(request):
    try:
        form = RawMaterialGoodReceiptForm(request.POST, request.FILES)
        
        if form.is_valid():
            instance = form.save()
            return JsonResponse({
                "success": True,
                "message": f"Receipt #{instance.receipt_number} created successfully.",
                "data": {
                    "id": instance.pk,
                    "receipt_number": instance.receipt_number,
                }
            })
        else:
            errors = dict(form.errors.items())
            error_msg = "Validation failed"
            if errors:
                first_field = list(errors.keys())[0]
                first_error = errors[first_field][0]
                error_msg = f"{first_field}: {first_error}"
                
            return JsonResponse({
                "success": False,
                "errors": error_msg,
                "field_errors": errors
            })
            
    except Exception as e:
        return JsonResponse({"success": False, "errors": str(e)})


@require_POST
def create_raw_material_good_item_json(request):
    from django.forms import modelform_factory
    
    try:
        RawMaterialGoodItemForm = modelform_factory(RawMaterialGoodItem, fields="__all__")
        form = RawMaterialGoodItemForm(request.POST, request.FILES)
        
        if form.is_valid():
            instance = form.save()
            return JsonResponse({
                "success": True,
                "message": f"Added {instance.quantity} of {instance.raw_material_good.name} successfully.",
                "data": {
                    "id": instance.pk,
                    "quantity": instance.quantity,
                    "raw_material": instance.raw_material_good.name
                }
            })
        else:
            errors = dict(form.errors.items())
            error_msg = "Validation failed"
            if errors:
                first_field = list(errors.keys())[0]
                first_error = errors[first_field][0]
                error_msg = f"{first_field}: {first_error}"
                
            return JsonResponse({
                "success": False,
                "errors": error_msg,
                "field_errors": errors
            })
            
    except Exception as e:
        return JsonResponse({"success": False, "errors": str(e)})


def get_raw_material_good_json(request, pk):
    raw_material = get_object_or_404(RawMaterialGood, pk=pk)
    return JsonResponse({
        "success": True,
        "data": {
            "id": raw_material.pk,
            "name": raw_material.name,
            "sku": raw_material.sku,
            "supplier_sku": raw_material.supplier_sku or "",
            "raw_type": raw_material.raw_type,
            "unit_of_measurement": raw_material.unit_of_measurement,
            "quantity": raw_material.quantity
        }
    })


@require_POST
def update_raw_material_good_json(request, pk):
    raw_material = get_object_or_404(RawMaterialGood, pk=pk)
    from django.forms import modelform_factory
    
    try:
        RawMaterialGoodForm = modelform_factory(RawMaterialGood, fields="__all__")
        form = RawMaterialGoodForm(request.POST, request.FILES, instance=raw_material)
        
        if form.is_valid():
            instance = form.save()
            return JsonResponse({
                "success": True,
                "message": f"Raw Material '{instance.name}' updated successfully."
            })
        else:
            errors = dict(form.errors.items())
            error_msg = "Validation failed"
            if errors:
                first_field = list(errors.keys())[0]
                first_error = errors[first_field][0]
                error_msg = f"{first_field}: {first_error}"
                
            return JsonResponse({
                "success": False,
                "errors": error_msg,
                "field_errors": errors
            })
            
    except Exception as e:
        return JsonResponse({"success": False, "errors": str(e)})


@require_POST
def delete_raw_material_good_json(request, pk):
    try:
        raw_material = get_object_or_404(RawMaterialGood, pk=pk)
        raw_material.delete()
        return JsonResponse({
            "success": True, 
            "message": "Raw material deleted successfully."
        })
    except Exception as e:
        return JsonResponse({"success": False, "errors": str(e)})


def create_raw_material_receipt_partial(request):
    from datetime import date
    form = RawMaterialGoodReceiptForm(initial={"date": date.today().strftime("%Y-%m-%d")})
    return render(request, "operating/partials/raw_material_receipt_form.html", {"form": form})


def create_raw_material_item_partial(request):
    from django.forms import modelform_factory
    RawMaterialGoodItemForm = modelform_factory(RawMaterialGoodItem, fields="__all__")
    
    # Pre-fill receipt if provided in GET
    initial = {}
    if 'receipt' in request.GET:
        initial['receipt'] = request.GET.get('receipt')
        
    form = RawMaterialGoodItemForm(initial=initial)
    return render(request, "operating/partials/raw_material_item_form.html", {"form": form})


@login_required
@require_POST
def settle_counter(request, pk):
    """Close the gap between what a retail order took at the counter and
    what it bills (Order.counter_gap): collect the rest, or give the
    difference back, through the cash account the sale went into.

    Completing, cancelling or returning a retail order settles it on its
    own (operating.counter); this button is left for a gap that could not
    be settled then — an order completed before that, or one whose cash
    account is not known.
    """
    from django.utils.translation import gettext as _

    order = get_object_or_404(Order, pk=pk)
    if order.counter_gap() is None:
        messages.info(request, _("Nothing to settle: what was taken matches what the order bills."))
        return redirect("operating:order_detail", pk=order.pk)
    from .counter import settle_counter_gap
    _counter_settled_message(request, order, settle_counter_gap(order, request.user))
    return redirect("operating:order_detail", pk=order.pk)


def _counter_settled_notice(request, order):
    """Say what a status change settled at the counter, if anything
    (apply_order_status_change leaves it on the order) — to whoever may
    see the order's money."""
    settled = getattr(order, "_counter_settled", None)
    if settled:
        from erp.roles import sees_order_money
        if sees_order_money(request.user):
            _counter_settled_message(request, order, settled)


def _counter_settled_message(request, order, settled):
    from django.utils.translation import gettext as _
    if settled is None:
        messages.error(request, _("The cash account the sale went into is not known — "
                                  "settle it from the current account instead."))
        return
    kind, amount, box = settled
    text = (_("%(amount)s collected into %(box)s.") if kind == "collection"
            else _("%(amount)s given back from %(box)s."))
    messages.success(request, text % {
        "amount": f"{order.currency_symbol}{amount:,.2f}", "box": box.label})
