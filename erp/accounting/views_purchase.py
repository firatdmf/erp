"""
Purchase order views — a warehouse/procurement-flavoured view of the
same underlying data as the Invoice(type="purchase") records (created
by operating.WarehouseManualAdd on stock intake), deliberately NOT the
generic invoice list/detail. Where the invoice pages show accounting
fields (VAT, e-Arşiv, payment allocations…), these show what a buyer
actually wants to see: which supplier, which products, which physical
stock items (rolls) arrived, and how much it cost.

    /accounting/accounts/purchases/           → PurchaseOrderList
    /accounting/accounts/purchases/<id>/      → PurchaseOrderDetail
    /accounting/accounts/purchases/new/       → GoodsReceipt (blank)
    /accounting/accounts/purchases/<id>/edit/ → GoodsReceipt (pre-filled)
"""
import copy
import json
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Prefetch, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _, gettext as _gettext, ngettext
from django.views import View
from django.views.decorators.clickjacking import xframe_options_sameorigin

from .models import CurrencyCategory, Invoice, InvoiceItem
from .models_accounts import CurrentAccount, CurrentAccountSettings
from .purchase_charges import charge_rows_for_form
from .purchase_audit import (
    decorate_changes, diff_fields, diff_plans, log_purchase, snapshot_fields,
)
from .services_accounts import (
    _currency_by_code, convert_lines_to_currency, invoice_currency_for,
    mark_as_supplier, MixedCurrencyError,
)
from marketing import units
from marketing.models import (
    Product, ProductVariant, ProductVariantAttribute, ProductVariantAttributeValue,
)


def _fallback_code_prefix():
    """Imported lazily: operating already imports accounting."""
    from operating.views_warehouse import _fallback_prefix
    return _fallback_prefix()

from operating.models import (
    StockMovement, Warehouse, WarehouseProduct, WarehouseProductItem,
)


def _parse_date(value):
    """A yyyy-mm-dd string from the form, or None."""
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


@method_decorator(login_required, name="dispatch")
class PurchaseOrderList(View):
    template_name = "accounts/purchase_order_list.html"

    def get(self, request):
        # One book's purchases, not every book's. The route is
        # books/<id>/purchases/, so book_scoped has already resolved
        # request.book; without this filter the page listed all 10
        # purchase invoices under whichever book you opened it in and
        # summed their totals into that book's figure — Ergene showing
        # Laleli's suppliers and Laleli's money.
        qs = (
            Invoice.objects.filter(type="purchase", book=request.book)
            .select_related("current_account", "currency", "for_order")
            .order_by("-date", "-id")
        )

        q = (request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(current_account__name__icontains=q)

        supplier_id = (request.GET.get("supplier") or "").strip()
        if supplier_id.isdigit():
            qs = qs.filter(current_account_id=int(supplier_id))

        # No status chosen = every status, cancelled ones included: they
        # stay in the list where they happened, greyed out by the
        # template. "all" is the same thing under the name the dropdown
        # used to send, so links saved from then still work.
        status = (request.GET.get("status") or "").strip()
        if status == "all":
            status = ""
        if status:
            qs = qs.filter(status=status)

        invoices = list(qs[:500])
        for inv in invoices:
            inv.item_count = inv.items.count()

        # Batch-resolve each invoice's warehouse (see PurchaseOrderDetail for
        # why this is derivable at all) in ONE query, so the list's quick
        # Edit icon doesn't cost an extra query per row.
        warehouse_by_invoice = {}
        for inv_id, wh_id in (
            WarehouseProductItem.objects
            .filter(purchase_invoice_item__invoice_id__in=[i.pk for i in invoices])
            .values_list("purchase_invoice_item__invoice_id", "product__warehouse_id")
        ):
            warehouse_by_invoice.setdefault(inv_id, wh_id)
        for inv in invoices:
            inv.warehouse_id_for_edit = warehouse_by_invoice.get(inv.pk)
        # "2 rolls away · 140 m" beside an order sending our rolls out.
        from .processing import away_summary
        away_summary(invoices)

        # A cancelled amount never sits in the sum — except on the page
        # that was asked for the cancelled ones and nothing else.
        summed = qs if status == "cancelled" else qs.exclude(status="cancelled")
        totals = summed.aggregate(total_sum=Sum("total"))

        # Scoped too: the filter dropdown must not offer a supplier
        # whose invoices this page can never show.
        suppliers = (
            Invoice.objects.filter(type="purchase", book=request.book)
            .values("current_account_id", "current_account__name")
            .distinct()
            .order_by("current_account__name")
        )

        return render(request, self.template_name, {
            "invoices": invoices,
            "n": len(invoices),
            "total_sum": totals["total_sum"] or 0,
            "suppliers": suppliers,
            "q": q,
            "filter_supplier": supplier_id,
            "filter_status": status,
            "status_choices": Invoice.STATUS_CHOICES,
        })


@method_decorator(login_required, name="dispatch")
class PurchaseOrderDetail(View):
    template_name = "accounts/purchase_order_detail.html"

    def get(self, request, pk):
        invoice = get_object_or_404(
            Invoice.objects.select_related("current_account", "currency", "book", "intake_warehouse",
                                           "for_order"),
            pk=pk, type="purchase",
        )
        items = list(
            invoice.items
            .select_related("product", "variant__product")
            .prefetch_related(
                Prefetch(
                    "warehouse_stock_items",
                    # The catalog product behind each stock row says what
                    # the row is counted in ("m", "pcs") — fetched with it
                    # so the rolls print their unit without a query each.
                    queryset=WarehouseProductItem.objects.select_related(
                        "product", "product__warehouse", "product__catalog_variant__product"),
                ),
                # The line spells out what was bought — SKU and every
                # attribute behind it — so fetch the values once for the
                # page rather than once per line as the template walks them.
                # Their order is the model's (by attribute name), so every
                # line reads its attributes in the same sequence.
                Prefetch(
                    "variant__product_variant_attribute_values",
                    queryset=ProductVariantAttributeValue.objects.select_related(
                        "product_variant_attribute"),
                ),
            )
            .order_by("line_no")
        )
        # Not received yet, there are no rolls to list — but the order says
        # which it expects, each with the meters the supplier quoted. Shown
        # in their place, marked approximate. Line order matches
        # plan_lines(), which is what built a draft's items.
        planned = []
        if invoice.status == "ordered" and invoice.intake_plan:
            planned = plan_lines(invoice.intake_plan)
            if len(planned) != len(items):
                planned = []
        # A line is packed the way its product is: rolls of cloth, boxes of
        # fitted sheets. The page names the stock items by that pack, so a
        # receiver counting boxes is not told to count rolls.
        from .processing import rolls_back_on
        # Asked once: only a purchase that sent our goods out for work has
        # any that came back, and only then is each line looked at.
        any_back = invoice.processing_lines.filter(outcome="came_back").exists()
        for i, it in enumerate(items):
            # Its own rolls, and ours that came back from the work as its
            # variant under their own barcode (accounting.processing).
            rolls = list(it.warehouse_stock_items.all()) + (rolls_back_on(it) if any_back else [])
            it.rolls_all = rolls
            plan = planned[i] if planned else None
            it.planned_rolls = plan["rolls"] if plan else []
            it.plan = plan
            # A draft saved before plan_lines() named the product reads just
            # "ecru"; the plan names it now, so the card does too.
            it.title = plan["description"] if plan else it.description
            product = it.product or next(
                (r.product.catalog_product for r in rolls if r.product_id), None)
            pack_type = (product.pack_type if product is not None
                         else (plan and plan["pack_type"]) or units.DEFAULT_PACK)
            it.pack_type = pack_type
            it.unit_short = units.unit_short(it.unit)
            it.pack_count = len(rolls) or len(it.planned_rolls)
            it.pack_one, it.pack_many = units.pack_nouns(pack_type)
            it.pack_noun = units.pack_noun(pack_type, it.pack_count)
            # What a unit of this line costs on the shelf once its share of
            # the delivery is in (purchase_charges._spread): the supplier's
            # price is only part of it. Read off its own rolls, in the
            # book's base currency, as stock is valued.
            own = list(it.warehouse_stock_items.all())
            per_unit = {r.charges_per_unit or 0 for r in own}
            landed = {r.unit_cost_base for r in own if r.unit_cost_base is not None}
            it.charge_per_unit = max(per_unit) if per_unit and max(per_unit) > 0 else None
            it.landed_unit_cost = landed.pop() if len(landed) == 1 else None
        cost = purchase_cost_rows(invoice)
        # What the whole delivery comes to in goods, beside what it costs:
        # so many meters on so many rolls. Only a unit every line shares
        # is printed — meters and pieces added together are a bare number
        # — and mixed packs are called the generic "packs". An order still
        # to be received counts the rolls it expects.
        total_quantity = sum((it.quantity or 0) for it in items)
        total_packs = sum(it.pack_count for it in items)
        unit_set = {it.unit for it in items}
        pack_set = {it.pack_type for it in items}
        total_unit = unit_set.pop() if len(unit_set) == 1 else ""
        total_pack_noun = (units.pack_noun(pack_set.pop(), total_packs)
                           if len(pack_set) == 1 else
                           ngettext("pack", "packs", total_packs))
        # The warehouse is recorded on the invoice from the order onward;
        # falling back to the rolls keeps purchases received before that
        # field existed editable. None = no stock left to trace back to this
        # invoice, so Edit can't be offered — only Cancel (money-only).
        warehouse_id = invoice.intake_warehouse_id or purchase_warehouse_id(invoice.pk)
        from operating.order_purchases import purchase_cancel_warning
        return render(request, self.template_name, {
            "invoice": invoice,
            "items": items,
            "total_quantity": total_quantity,
            "total_unit": total_unit,
            "total_packs": total_packs,
            "total_pack_noun": total_pack_noun,
            "cost": cost,
            "base_symbol": invoice.book.effective_base_currency.symbol,
            "warehouse_id": warehouse_id,
            "is_order": invoice.status == "ordered",
            # Our own rolls it sends out to be worked on (accounting.
            # processing). A received one is changed by undoing its
            # receipt, not on the form (perform_purchase_edit).
            "goods_out": list(invoice.processing_lines.select_related(
                "stock_item__product__catalog_variant")),
            "has_work": invoice.processing_lines.exists(),
            "can_confirm": can_confirm_purchase(request.user),
            "changes": decorate_changes(
                list(invoice.change_logs.select_related("created_by"))),
            # Said in the cancel confirmation: what becomes of the
            # customer's order, which turns on whether packing has started.
            "cancel_order_warning": purchase_cancel_warning(invoice),
        })


def purchase_cost_rows(invoice):
    """Everything the purchase costs, one row per account it is owed to:
    the supplier for the goods, then each delivery cost's carrier. And the
    total, added up.

    The rows may be in different currencies (dollar goods, a lira
    carrier), so the total is in the book's base currency: each row at
    the value it posted at. A row not posted yet and not in base (an order
    with a lira delivery) has no such value until it is received; then
    there is no single total, only the amounts per currency.
    """
    from .models import CurrencyCategory

    base = invoice.book.effective_base_currency
    symbols = dict(CurrencyCategory.objects.values_list("code", "symbol"))

    def row(role, account, amount, code, movement, **extra):
        converted = code != base.code
        return {
            "role": role, "account": account, "amount": amount, "code": code,
            "symbol": symbols.get(code) or code,
            "converted": converted,
            # Its value in base, and the rate that made it: what it posted
            # at. In base already, it is itself; not posted yet, unknown.
            "base": (amount if not converted
                     else abs(movement.amount_base) if movement is not None else None),
            "rate": movement.exchange_rate if converted and movement is not None else None,
            **extra,
        }

    goods_code = invoice.currency.code if invoice.currency_id else base.code
    rows = [row("supplier", invoice.current_account, invoice.total, goods_code,
                invoice.posted_movement)]
    for c in invoice.charges.select_related("current_account__default_currency", "posted_movement"):
        rows.append(row("carrier", c.current_account, c.amount, c.currency_code,
                        c.posted_movement, charge=c))

    by_code = {}
    for r in rows:
        by_code.setdefault(r["code"], [r["symbol"], Decimal("0")])[1] += r["amount"] or 0
    known = [r["base"] for r in rows]
    return {
        "rows": rows,
        "has_charges": len(rows) > 1,
        # The total and the sum behind it, both in base: every row at its
        # base value. None while a row has none yet.
        "total": (sum(known, Decimal("0")) if None not in known else None),
        "base_parts": known if None not in known else [],
        # Only for a sum that can't be made in base yet: each currency's own.
        "per_currency": [(s, a) for s, a in by_code.values()],
    }


def purchase_warehouse_id(invoice_pk):
    """The ONE warehouse a purchase belongs to, or None.

    Every purchase invoice is intrinsically scoped to a single warehouse
    (intake only ever writes into the warehouse whose pk is in its own
    URL), so it is derivable from any surviving linked roll. None means
    every roll link on this invoice has been orphaned (e.g. by the generic
    invoice editor before the dedicated flow existed) — such a purchase
    can no longer be edited, only viewed or cancelled.
    """
    return (
        WarehouseProductItem.objects
        .filter(purchase_invoice_item__invoice_id=invoice_pk)
        .values_list("product__warehouse_id", flat=True)
        .first()
    )


@method_decorator(login_required, name="dispatch")
class PurchaseItemLabels(View):
    """Every roll sticker for ONE purchase line, as a single inline PDF.

    The stickers are made where the goods are: the delivery is entered,
    the rolls are on the bench and the printer is next to it. Sending the
    warehouseman to each product's own page to print its rolls one product
    at a time is the long way round to the same labels, and it loses the
    one grouping that matters at that moment — what arrived on this line.

    Consumed rolls print too, unlike the product page's button: a purchase
    line is a record of what physically arrived, and reprinting the sheet
    for a delivery should give back the sheet that delivery produced.
    """

    def get(self, request, pk, item_pk):
        item = get_object_or_404(
            InvoiceItem.objects.select_related("invoice"),
            pk=item_pk, invoice_id=pk, invoice__type="purchase",
        )
        # Ours that came back from the work as this line's variant print
        # with it: their old sticker names the variant they were.
        from .processing import rolls_back_on
        rolls = list(
            item.warehouse_stock_items
            .select_related("product", "product__warehouse")
            .order_by("id")
        ) + rolls_back_on(item)
        if not rolls:
            raise Http404("This purchase line has no rolls to label.")

        from operating.warehouse_label import inline_pdf_response, label_brand, labels_pdf_bytes

        invoice = item.invoice
        line = (item.description or "").strip()
        title = f"{_('Roll labels')} — {invoice.display_number}{f' — {line}' if line else ''}"
        pdf = labels_pdf_bytes([(r.product, r) for r in rolls], title=title,
                               brand=label_brand(request))
        return inline_pdf_response(pdf, f"rolls-{invoice.display_number}-{item.line_no}")


# The order's purchase panel shows this page in a frame (?embed=1), which
# the site's default X-Frame-Options: DENY refuses. SAMEORIGIN lets our own
# pages frame it and still no one else's.
@method_decorator(xframe_options_sameorigin, name="dispatch")
@method_decorator(login_required, name="dispatch")
class GoodsReceipt(View):
    """"Mal kabul" — the full-page form that receives a delivery into a
    warehouse: it creates the stock (products, variants, physical stock_items)
    AND the supplier purchase invoice in one atomic submit.

    A page rather than the warehouse sidebar it grew out of, because a
    delivery is a document of its own: it is entered from the purchases
    list, it is what a purchase record is made of, and it is long enough
    (several products, each with variants and stock_items) to deserve the room.

    Both modes render the SAME template; the form itself talks to the
    warehouse endpoints that own the write side:
      new  → POST operating:warehouse_manual_add   (warehouse picked here)
      edit → GET/POST operating:warehouse_purchase_edit (warehouse derived)
    """
    template_name = "accounts/goods_receipt_form.html"

    def get(self, request, pk=None):
        from erp.roles import sees_accounts
        from operating.views_warehouse import (
            _account_choices, _pack_type_choices, _product_category_choices,
        )

        # Combined ("ortak") warehouses are browsing views over other
        # warehouses and hold no stock of their own — intake into one is
        # blocked everywhere else too, so they aren't offered here.
        warehouses = Warehouse.objects.exclude(kind="combined").order_by("name")
        for_order = None        # the customer order this purchase is bought for
        prefill = None          # a new purchase's starting plan, from an order line
        cancelled_order = None  # ...or was, before that order was cancelled
        invoice = None          # a RECEIVED purchase: edited against the rolls it has
        order = None            # a DRAFT order: nothing received yet, just a plan
        selected_id = None
        # The scoped route (books/<id>/purchases/new/) names a book; the
        # edit route addresses a document instead, and picks its book up
        # from the document below.
        back_url = (reverse("accounts:purchase_order_list",
                            kwargs={"book_id": request.book.pk})
                    if getattr(request, "book", None) else "")

        if pk is not None:
            doc = get_object_or_404(
                Invoice.objects.select_related("current_account", "currency", "intake_warehouse"),
                pk=pk, type="purchase",
            )
            if doc.status == "cancelled":
                messages.warning(request, _("A cancelled purchase can no longer be edited."))
                return redirect("accounts:purchase_order_detail", pk=doc.pk)
            # Editing reaches this view through an object URL, which names
            # no book — the document's own is the right one, and setting it
            # here keeps every book-scoped link on the page pointing at the
            # purchase's book rather than at whatever the editor happens to
            # be working in.
            request.book = doc.book
            back_url = reverse("accounts:purchase_order_detail", args=[doc.pk])

            from operating.order_purchases import order_bought_for
            for_order = order_bought_for(doc)
            if for_order is None:
                # Bought for an order since cancelled: stock now, and the
                # form only says where it came from.
                cancelled_order = doc.for_order
            if doc.status == "ordered":
                # Still an order — it owns a plan, not stock, so the form
                # opens the way it was left and everything stays editable.
                order = doc
                selected_id = doc.intake_warehouse_id
            else:
                invoice = doc
                selected_id = doc.intake_warehouse_id or purchase_warehouse_id(doc.pk)
                if not selected_id:
                    messages.warning(
                        request,
                        _("This purchase's stock links are missing, so it can't be edited — "
                          "view or cancel it from the purchases page instead."),
                    )
                    return redirect("accounts:purchase_order_detail", pk=doc.pk)

        # Only the working book's shelves: a purchase lands in its book's
        # stock, so another book's warehouse is never the right answer here.
        # (Editing set request.book to the document's own book above.)
        if getattr(request, "book", None):
            warehouses = warehouses.filter(accounting_book=request.book)
        warehouses = list(warehouses)

        if pk is not None:
            if selected_id and not any(w.pk == selected_id for w in warehouses):
                # Its warehouse was turned into a combined view, or moved to
                # another book, after intake — still show where it went.
                w = Warehouse.objects.filter(pk=selected_id).first()
                if w:
                    warehouses.append(w)
        else:
            # Opened from an existing customer order ("Attach a purchase"):
            # the new purchase is bought for that order, not a new one.
            asked_order = (request.GET.get("order") or "").strip()
            if asked_order.isdigit():
                try:
                    for_order = order_to_link(int(asked_order), getattr(request, "book", None))
                except _SaveRefused as exc:
                    messages.warning(request, str(exc))
                    return redirect("operating:order_detail", pk=int(asked_order))
                back_url = reverse("operating:order_detail", args=[for_order.pk])
                # "Buy from a supplier" on one of the order's lines: the
                # purchase opens with that line's variant, the quantity
                # asked for as one roll, and the order's sale price.
                prefill = line_prefill_plan(for_order, request.GET.get("line"),
                                            request.GET.get("qty"))
            asked = (request.GET.get("warehouse") or "").strip()
            if asked.isdigit() and any(w.pk == int(asked) for w in warehouses):
                selected_id = int(asked)
                back_url = reverse("operating:warehouse_detail", args=[selected_id])
            elif len(warehouses) == 1:
                # Nothing to choose between — don't make it a decision.
                selected_id = warehouses[0].pk

        doc = order or invoice
        return render(request, self.template_name, {
            "warehouses": warehouses,
            "selected_warehouse_id": selected_id,
            "edit_invoice": invoice,
            "order_invoice": order,
            # A draft bought for an order has its products in the catalog
            # already (put_plan_in_catalog), so its rows say what renaming
            # them would touch.
            "intake_plan": (_plan_for_editing(order.intake_plan, order)
                            if order and for_order is not None
                            else (order.intake_plan or {}) if order else prefill),
            # Opened inside the order's purchase panel: no site menus, and
            # the page tells the panel when to close.
            "embedded": request.GET.get("embed") == "1",
            # A purchase started from an order goes back to that order
            # once saved, rather than to the purchase's own page.
            "return_url": (back_url if (pk is None and for_order is not None) else ""),
            "for_order": for_order,
            # The order's sale price per variant SKU: the rows naming one
            # show it read-only — it is changed on the order.
            "order_line_prices": {sku: str(price) for sku, price in
                                  order_line_prices(for_order).items()},
            "cancelled_order": cancelled_order,
            # What an existing customer order's prices are billed in.
            "for_order_currency": (
                for_order.current_account.default_currency.code
                if for_order and for_order.current_account_id
                and for_order.current_account.default_currency_id else ""),
            "can_confirm": can_confirm_purchase(request.user),
            "today": date.today().isoformat(),
            "order_date": (doc.date.isoformat() if doc else date.today().isoformat()),
            "delivery_date": (doc.delivery_date.isoformat()
                              if doc and doc.delivery_date else ""),
            "received_on": (invoice.posting_date.isoformat() if invoice else ""),
            # What bringing it cost, owed to whoever brought it.
            "charges": charge_rows_for_form(doc),
            "back_url": back_url,
            # The page's book, same as the warehouses: an account from any
            # other book would be refused on save (_intake_check_book).
            "accounts": _account_choices(getattr(request, "book", None),
                                         include=doc.current_account_id if doc else None,
                                         suppliers_only=not sees_accounts(request.user)),
            "product_categories": _product_category_choices(),
            "pack_types": _pack_type_choices(),
            # Every attribute a variant can be described by, for "+ Attribute".
            "variant_attribute_names": list(
                ProductVariantAttribute.objects.order_by("name").values_list("name", flat=True)),
            # For an account created from the account search.
            "currencies": list(CurrencyCategory.objects.order_by("code")
                               .values_list("code", flat=True)),
            # Read off the fields, so the inputs cap exactly where the model does.
            "sku_max_length": Product._meta.get_field("sku").max_length,
            "variant_sku_max_length": ProductVariant._meta.get_field("variant_sku").max_length,
            # The house's own code, so the SKU the page previews for an
            # account with no consonants to abbreviate is the one the save
            # actually mints — see views_warehouse._fallback_prefix.
            "code_prefix": _fallback_code_prefix(),
        })


def can_confirm_purchase(user):
    """Who may turn a purchase ORDER into stock.

    Confirming writes real inventory AND posts what we owe the supplier, so
    it is held apart from merely writing the order down (which anyone who
    can log in may do). Admins always may; anyone else needs the
    "purchase_confirm" permission on their Member, granted from Django
    admin → Members.
    """
    from operating.views_warehouse import _is_admin

    if _is_admin(user):
        return True
    try:
        return user.member.permissions.filter(name="purchase_confirm").exists()
    except Exception:
        return False


def plan_lines(plan):
    """The invoice lines a saved (not yet received) order shows.

    One line per variant, quantity summed over its rolls — the same shape
    perform_intake() will build at confirm time, so the draft's totals are
    what the goods receipt will actually post. Nothing here touches the
    catalog or the warehouse: an order that is still an order must leave no
    trace outside its own document.
    """
    from marketing.models import Product
    from operating.views_warehouse import _row_label

    lines = []
    products = plan.get("products") or []
    # An existing product is counted in its own unit, whatever the card
    # says — the same rule perform_intake() applies at confirm time.
    def existing_id(p_in):
        mp = p_in.get("main_product") or {}
        pid = str(mp.get("id") or "")
        return int(pid) if mp.get("mode") == "existing" and pid.isdigit() else None

    existing = {pk: (unit, title, sku) for pk, unit, title, sku in
                Product.objects
                .filter(pk__in=[i for i in map(existing_id, products) if i])
                .values_list("pk", "unit", "title", "sku")}
    for p_in in products:
        mp = p_in.get("main_product") or {}
        # Plans saved before products had their own unit carry a single
        # batch-wide one instead.
        ex_unit, ex_title, ex_sku = existing.get(existing_id(p_in), (None, None, None))
        unit = (ex_unit or p_in.get("unit") or plan.get("unit") or "m")[:20]
        # A picked existing product arrives with its title, not a name (the
        # form sends "name" only for a new one), so the line used to read
        # just "ecru". The catalog's own title wins over either.
        base = (ex_title or mp.get("name") or mp.get("title") or "").strip()
        parent_sku = (ex_sku or mp.get("sku") or "").strip()
        for v_in in (p_in.get("variants") or []):
            qty = Decimal("0")
            rolls = []
            for t in (v_in.get("tops") or []):
                try:
                    q = Decimal(str(t.get("qty") or "0").replace(",", "."))
                except (InvalidOperation, ValueError):
                    q = Decimal("0")
                if q > 0:
                    qty += q
                    rolls.append({"quantity": q, "barcode": (t.get("barcode") or "").strip()})
            if qty <= 0:
                continue
            v_name = _row_label(v_in)
            try:
                price = Decimal(str(v_in.get("price") or "0").replace(",", "."))
            except (InvalidOperation, ValueError):
                price = Decimal("0")
            lines.append({
                "description": (f"{base} {v_name}".strip() or v_in.get("sku") or base)[:300],
                "quantity": qty,
                "unit": unit,
                "unit_price": price,
                "currency": v_in.get("currency") or "USD",
                "product": None,
                "variant": None,
                # What the order expects to arrive, roll by roll — shown on
                # the draft's page until the real rolls replace it.
                "rolls": rolls,
                "pack_type": p_in.get("pack_type") or "",
                # Named on the draft's card the way a received line's
                # variant names itself: its product, its SKU, its values.
                "parent_sku": parent_sku,
                "sku": (v_in.get("sku") or "").strip(),
                "attributes": [
                    (str(a.get("name") or "").strip(), str(a.get("value") or "").strip())
                    for a in (v_in.get("attributes") or [])
                    if isinstance(a, dict) and str(a.get("value") or "").strip()],
            })
    return lines


def rebuild_draft_items(invoice, lines):
    """Replace a draft's invoice lines with `lines` and re-total it. A
    draft has no rolls pointing at its items, so there is nothing to
    preserve by editing in place.

    One rebuild at a time per purchase, and all of it or none: two that
    overlap would each delete only what the other had committed so far and
    then both write, leaving the purchase with both sets of lines (PUR-115
    went from 22 to 41 that way, on 2026-11-12). Holding the purchase's row
    makes the second wait, and its delete then finds the first one's lines."""
    with transaction.atomic():
        Invoice.objects.select_for_update().only("pk").get(pk=invoice.pk)
        invoice.items.all().delete()
        for i, line in enumerate(lines, start=1):
            InvoiceItem.objects.create(
                invoice=invoice, line_no=i,
                description=line["description"], quantity=line["quantity"],
                unit=line["unit"], unit_price=line["unit_price"],
                discount_rate=Decimal("0"), tax_rate=Decimal("0"),
            )
        invoice.recompute_totals(save=True)
    invoice.refresh_from_db()


def rewrite_draft_plan(invoice, plan):
    """Store `plan` on a draft purchase and rebuild its lines from it, the
    way PurchaseOrderSave does — so a change pushed from the customer's
    order (operating.order_purchases.mirror_item_on_purchases) lands
    exactly as a save on the purchase form would."""
    lines = convert_lines_to_currency(
        plan_lines(plan), invoice_currency_for(invoice.current_account),
        rates=plan.get("rates"), on_date=invoice.date,
    )
    # The plan and the lines built from it land together, so a purchase
    # never reads one plan while holding another's lines.
    with transaction.atomic():
        Invoice.objects.select_for_update().only("pk").get(pk=invoice.pk)
        invoice.intake_plan = plan
        invoice.save(update_fields=["intake_plan", "updated_at"])
        rebuild_draft_items(invoice, lines)


def line_prefill_plan(order, line_pk, qty):
    """The starting plan for a purchase bought for one of `order`'s lines:
    its product picked, its variant's values and SKU, `qty` (else the whole
    line) as one roll, and the order's sale price. None when `line_pk`
    names no line of the order."""
    from operating.models import OrderItem

    line_pk = str(line_pk or "").strip()
    if not line_pk.isdigit():
        return None
    item = (OrderItem.objects.select_related("product", "product_variant")
            .prefetch_related("product_variant__product_variant_attribute_values"
                              "__product_variant_attribute")
            .filter(pk=int(line_pk), order=order, product_variant__isnull=False).first())
    if item is None:
        return None
    try:
        quantity = Decimal(str(qty).replace(",", ".")) if qty else None
    except (InvalidOperation, ValueError):
        quantity = None
    if not quantity or quantity <= 0:
        quantity = item.quantity
    variant, product = item.product_variant, item.product_variant.product
    return {
        "products": [{
            "main_product": {"mode": "existing", "id": product.pk,
                             "title": product.title, "sku": product.sku or ""},
            "has_variants": True,
            "variants": [{
                "sku": variant.variant_sku,
                "attributes": [
                    {"name": v.product_variant_attribute.name,
                     "value": v.product_variant_attribute_value}
                    for v in variant.product_variant_attribute_values.all()],
                "sale_price": str(item.price),
                "tops": [{"qty": str(quantity), "barcode": ""}],
            }],
        }],
    }


def _plan_for_editing(plan, invoice):
    from operating.order_purchases import plan_for_editing
    return plan_for_editing(plan, invoice)


def order_line_prices(order):
    from operating.order_purchases import order_line_prices as prices
    return prices(order)


class _SaveRefused(Exception):
    """Aborts a purchase save — and rolls back what it wrote — with a
    user-facing message."""


class _Previewed(Exception):
    """Rolls back a save run only to see what it would do to the order
    (payload "preview"): the page asks before the real save."""

    def __init__(self, order, changes):
        super().__init__()
        self.order, self.changes = order, changes


def order_to_link(order_pk, book):
    """The existing customer order a new purchase is to be bought for, or
    _SaveRefused saying why it can't be: it must exist, still be open, and
    keep its account in `book` — a purchase lands in its own book's
    warehouse, so it can only feed an order of that book."""
    from operating.models import Order
    from operating.order_purchases import order_is_open

    order = (Order.objects.select_related("current_account__default_currency")
             .filter(pk=order_pk).first())
    if order is None:
        raise _SaveRefused(_("The order this purchase is for was not found."))
    number = order.order_number or order.pk
    if not order_is_open(order):
        raise _SaveRefused(_("Order %(number)s has already shipped or was cancelled, "
                             "so a purchase can't be linked to it.") % {"number": number})
    if order.current_account_id is None:
        raise _SaveRefused(_("Order %(number)s has no current account yet, so a "
                             "purchase can't be linked to it.") % {"number": number})
    if book is not None and order.current_account.book_id != book.pk:
        raise _SaveRefused(_("Order %(number)s is in another book — link the purchase "
                             "from that book.") % {"number": number})
    return order


@method_decorator(login_required, name="dispatch")
class PurchaseOrderSave(View):
    """Save a purchase as an ORDER — a draft that has NOT reached the
    warehouse. No stock, no catalog rows, no debt: just the document and the
    plan it will be received from, so it stays fully editable until someone
    confirms it.

    POST (no pk) → create; POST /<pk>/save/ → replace an existing draft.
    Body is the goods-receipt payload plus warehouse_id and the two dates.
    """

    def post(self, request, pk=None):
        try:
            data = json.loads((request.body or b"").decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"success": False, "error": _gettext("Invalid data.")}, status=400)

        wh_id = str(data.get("warehouse_id") or "").strip()
        warehouse = Warehouse.objects.filter(pk=int(wh_id)).first() if wh_id.isdigit() else None
        if warehouse is None:
            return JsonResponse({"success": False, "error": _gettext("Pick a warehouse.")}, status=400)
        if warehouse.is_combined:
            return JsonResponse({"success": False,
                                 "error": _gettext("A combined warehouse is virtual — the order must go to one of its member warehouses.")}, status=400)

        current_account = None
        if str(data.get("current_account_id") or "").isdigit():
            current_account = CurrentAccount.objects.filter(pk=int(data["current_account_id"])).first()
        if current_account is None:
            return JsonResponse(
                {"success": False,
                 "error": _("Pick a current account — the purchase is posted to it.")},
                status=400)

        from operating.order_purchases import (
            CustomerOrderError, align_plan_sale_prices, order_bought_for, parse_customer,
            plan_variant_skus, put_plan_in_catalog, sync_customer_order,
        )
        from operating.views_warehouse import (
            IntakeError, _intake_check_book, _intake_check_described,
            _intake_check_supplier_skus,
        )
        try:
            _intake_check_book(warehouse, current_account)
            _intake_check_supplier_skus(data.get("products"), current_account)
            _intake_check_described(data.get("products"))
        except IntakeError as exc:
            return JsonResponse(exc.payload, status=exc.status)
        try:
            customer = parse_customer(data)
        except CustomerOrderError as exc:
            return JsonResponse({"success": False, "error": str(exc)}, status=400)
        from .purchase_charges import ChargeError, parse_charges, save_charges
        try:
            charges = parse_charges(data, current_account)
        except ChargeError as exc:
            return JsonResponse({"success": False, "error": str(exc)}, status=400)

        lines = plan_lines(data)
        # Rolls going out to be worked on may be sent before anyone knows
        # what comes back: an order of goods out alone is an order.
        from .processing import plan_rows as goods_out_rows
        if not lines and not goods_out_rows(data):
            return JsonResponse(
                {"success": False, "error": _gettext("Enter a quantity on at least one product.")}, status=400)

        order_date = _parse_date(data.get("date")) or date.today()
        delivery = _parse_date(data.get("delivery_date"))
        order_warning = None
        price_note = None
        # A preview runs the very save and undoes it, so what the page asks
        # about is what the real save then does.
        preview = [] if data.get("preview") else None
        try:
            with transaction.atomic():
                if pk is not None:
                    invoice = get_object_or_404(
                        Invoice.objects.select_for_update(), pk=pk, type="purchase")
                    if invoice.status != "ordered":
                        return JsonResponse(
                            {"success": False,
                             "error": _gettext("This purchase is confirmed — it can't be edited as an order.")}, status=400)
                else:
                    invoice = Invoice(type="purchase", status="ordered")
                    # A new purchase opened from an existing customer
                    # order feeds that order rather than creating one.
                    if str(data.get("for_order_id") or "").isdigit():
                        if customer is not None:
                            raise _SaveRefused(_(
                                "This purchase is already for an order — it can't "
                                "also name a customer."))
                        invoice.for_order = order_to_link(
                            int(data["for_order_id"]), warehouse.accounting_book)
                # What the purchase said before this save — the log is the
                # difference (purchase_audit).
                before_plan = copy.deepcopy(invoice.intake_plan) if invoice.pk else None
                before_fields = snapshot_fields(invoice)

                # Same rule as the received alım: one currency, the account's
                # own, and any line priced in another restated into it at the
                # rate the order carried. A draft that billed lira as dollars
                # would only be discovered when it was confirmed.
                try:
                    lines = convert_lines_to_currency(
                        lines, invoice_currency_for(current_account),
                        rates=data.get("rates"), on_date=order_date,
                    )
                except MixedCurrencyError as exc:
                    return JsonResponse({"success": False, "error": str(exc)}, status=400)

                invoice.current_account = current_account
                invoice.book = current_account.book
                invoice.currency = _currency_by_code(invoice_currency_for(current_account))
                invoice.date = order_date
                invoice.delivery_date = delivery
                invoice.due_date = order_date + timedelta(days=current_account.payment_term_days or 30)
                invoice.intake_warehouse = warehouse
                previous_skus = plan_variant_skus(invoice.intake_plan)
                invoice.notes = (data.get("notes") or "")[:2000]
                if not invoice.pk:
                    settings_obj = CurrentAccountSettings.for_book(current_account.book)
                    invoice.series = "PUR"
                    invoice.number = settings_obj.next_invoice_number(series="PUR")
                    invoice.created_by = getattr(request.user, "member", None)
                invoice.save()

                # Bought for a customer: the products go in the catalog now, so
                # the customer's order has lines to point at. That rewrites the
                # plan to name them, which is why it is stored only after.
                if customer is not None or order_bought_for(invoice) is not None:
                    if (invoice.for_order_id and invoice.for_order.current_account_id
                            and invoice.for_order.current_account.book_id
                            != warehouse.accounting_book_id):
                        raise _SaveRefused(_(
                            "This purchase is for an order in another book — "
                            "receive it into a warehouse of that book."))
                    renamed = []
                    order_lines = put_plan_in_catalog(data, order=order_bought_for(invoice),
                                                      invoice=invoice, user=request.user,
                                                      renamed=renamed)
                    order_warning = sync_customer_order(
                        invoice, customer, order_lines,
                        book=warehouse.accounting_book,
                        member=getattr(request.user, "member", None),
                        previous_skus=previous_skus,
                        changes=preview,
                        renamed=renamed,
                    )
                    # One sale price per item, the order's: the purchase's
                    # rows for lines the order has follow it.
                    replaced = align_plan_sale_prices(data, invoice.for_order)
                    if replaced:
                        price_note = (_("The sale price of %(skus)s is the order's — change "
                                        "it on order %(number)s.")
                                      % {"skus": ", ".join(replaced),
                                         "number": invoice.for_order.order_number
                                         or invoice.for_order.pk})
                invoice.intake_plan = data
                invoice.save(update_fields=["intake_plan", "updated_at"])

                # Our rolls it sends to be worked on are away from now on.
                from .processing import ProcessingError, save_draft_lines
                try:
                    save_draft_lines(invoice, data, user=request.user)
                except ProcessingError as exc:
                    raise _SaveRefused(str(exc))

                # Rebuilt from the plan every save — a draft has no rolls pointing
                # at its items, so there is nothing to preserve by editing in place.
                rebuild_draft_items(invoice, lines)
                # What bringing it costs: written now, owed once received.
                save_charges(invoice, charges)
                # A draft order is already an intention to buy from them, and it
                # is the account page's own answer to "who do we buy from" that
                # goes stale otherwise.
                mark_as_supplier(current_account)

                if before_plan is None:
                    log_purchase(invoice, "created", user=request.user,
                                 new=(_("for order %(number)s")
                                      % {"number": invoice.for_order.order_number or invoice.for_order.pk}
                                      if invoice.for_order_id else None))
                    diff_plans(invoice, {}, data, user=request.user)
                    if customer is None and invoice.for_order_id:
                        # Attached to an order that already existed: its
                        # history says where the purchase came from.
                        from operating.audit import log_change
                        log_change(invoice.for_order, "field", field="purchase",
                                   new=_("purchase %(number)s attached") % {"number": invoice.number})
                else:
                    diff_fields(invoice, before_fields, user=request.user)
                    diff_plans(invoice, before_plan, data, user=request.user)
                if preview is not None:
                    raise _Previewed(invoice.for_order, preview)
        except _Previewed as done:
            order = done.order
            return JsonResponse({
                "success": True, "preview": done.changes,
                "order": (order.order_number or str(order.pk)) if order is not None else None,
            })
        except (_SaveRefused, CustomerOrderError) as exc:
            # CustomerOrderError reaches here from put_plan_in_catalog — a
            # row with no sale price, refused before the order is touched.
            return JsonResponse({"success": False, "error": str(exc)}, status=400)
        except IntakeError as exc:
            return JsonResponse(exc.payload, status=exc.status)
        # Saved from a page that stays open (the order's edit form, through
        # its purchase panel): it shows these itself. Otherwise they wait
        # for the next page, as messages.
        notices = [n for n in (order_warning, price_note) if n]
        if not data.get("in_place"):
            if order_warning:
                messages.warning(request, order_warning)
            if price_note:
                messages.info(request, price_note)
            notices = []

        return JsonResponse({
            "success": True,
            "notices": notices,
            "invoice_id": invoice.pk,
            "number": invoice.display_number,
            "detail_url": reverse("accounts:purchase_order_detail", args=[invoice.pk]),
        })


@method_decorator(login_required, name="dispatch")
class PurchaseOrderConfirm(View):
    """Confirm an order: receive it into the warehouse.

    This is the moment the document stops being a plan — the products,
    variants and physical stock items it describes are created, and the order is
    received, so the supplier is owed for them. All of it in ONE transaction,
    so a failure leaves the order exactly as it was, still a draft, still
    confirmable.
    """

    def post(self, request, pk):
        from operating.views_warehouse import (
            IntakeError, announce_order_hold, perform_intake,
        )

        if not can_confirm_purchase(request.user):
            return JsonResponse(
                {"success": False,
                 "error": _gettext("You don't have permission to confirm purchases — ask your manager.")}, status=403)

        invoice = get_object_or_404(Invoice, pk=pk, type="purchase")
        if invoice.status == "cancelled":
            return JsonResponse({"success": False, "error": _gettext("A cancelled purchase can't be confirmed.")}, status=400)
        if invoice.status != "ordered":
            return JsonResponse(
                {"success": False, "error": _gettext("This purchase is already confirmed.")}, status=400)
        plan = invoice.intake_plan or {}
        warehouse = invoice.intake_warehouse
        from .processing import plan_rows
        if not (plan.get("products") or plan_rows(plan)) or warehouse is None:
            return JsonResponse(
                {"success": False,
                 "error": _gettext("This order has no goods-receipt details — edit it and save again.")}, status=400)

        from .purchase_charges import ChargeError, post_charges
        try:
            with transaction.atomic():
                result = perform_intake(
                    warehouse, plan,
                    user=request.user if request.user.is_authenticated else None,
                    member=getattr(request.user, "member", None),
                    invoice=invoice,
                )
                # Owed to the carrier, and part of what the goods cost.
                invoice.refresh_from_db()
                post_charges(invoice, user=request.user)
        except IntakeError as exc:
            return JsonResponse(exc.payload, status=exc.status)
        except ChargeError as exc:
            return JsonResponse({"success": False, "error": str(exc)}, status=400)
        announce_order_hold(request, result)

        return JsonResponse({
            "success": True,
            "invoice_id": invoice.pk,
            "created": result["created"],
            "warnings": result["warnings"],
            "detail_url": reverse("accounts:purchase_order_detail", args=[invoice.pk]),
        })


@method_decorator(login_required, name="dispatch")
class PurchaseOrderPrint(View):
    """The order as a document the supplier can be sent.

    A PDF, rendered from the print template the same way the sales order
    is — see erp.pdf_render. The template's own @media print rules hide
    its toolbar, so the supplier's copy carries no Print button.
    """
    template_name = "accounts/purchase_order_print.html"

    def get(self, request, pk):
        from .services_accounts import brand_name_for, house_address_lines
        from erp.download_names import client_filename
        from erp.pdf_render import document_response

        invoice = get_object_or_404(
            Invoice.objects.select_related("current_account", "currency", "book"),
            pk=pk, type="purchase",
        )
        items = list(invoice.items.order_by("line_no"))
        plan = invoice.intake_plan or {}
        # Roll counts come from the plan while the order is still an order,
        # and from the real stock items once it has been received — the document
        # says the same thing either side of confirmation.
        rolls_by_line = {}
        # Their own code for each line, which is the one they can look up —
        # ours means nothing to them. From the plan while it is an order,
        # from what the receipt recorded once it is in.
        supplier_sku_by_line = {}
        if invoice.status == "ordered":
            # Line order matches plan_lines(), which is what built the items.
            line_no = 0
            for p_in in (plan.get("products") or []):
                for v_in in (p_in.get("variants") or []):
                    stock_items = [t for t in (v_in.get("tops") or [])
                            if str(t.get("qty") or "0").strip() not in ("", "0")]
                    if not stock_items:
                        continue
                    line_no += 1
                    rolls_by_line[line_no] = len(stock_items)
                    supplier_sku_by_line[line_no] = str(v_in.get("supplier_sku") or "").strip()
        else:
            from marketing.models import SupplierItem
            theirs = dict(
                SupplierItem.objects.filter(current_account_id=invoice.current_account_id)
                .values_list("variant_id", "supplier_sku"))
            for it in items:
                rolls_by_line[it.line_no] = it.warehouse_stock_items.count()
                supplier_sku_by_line[it.line_no] = theirs.get(it.variant_id, "")
        for it in items:
            it.roll_count = rolls_by_line.get(it.line_no, 0)
            it.supplier_sku = supplier_sku_by_line.get(it.line_no, "")

        return document_response(request, self.template_name, {
            "invoice": invoice,
            "items": items,
            "warehouse": invoice.intake_warehouse,
            "brand_line": brand_name_for(invoice.book),
            "house_address": house_address_lines(invoice.book),
            "is_order": invoice.status == "ordered",
            "show_supplier_sku": any(it.supplier_sku for it in items),
        }, client_filename(getattr(invoice.current_account, "name", ""),
                           f"purchase_{invoice.display_number}.pdf"))


class PurchaseCancelBlocked(Exception):
    """Raised by cancel_purchase_invoice() when the cancel can't proceed
    because one or more stock items are already reserved into a customer order.
    Carries `.blockers` — [{"barcode": ..., "order_ids": [...]}, ...]."""
    def __init__(self, message, blockers=None):
        super().__init__(message)
        self.blockers = blockers or []


def cancel_purchase_invoice(invoice_pk, user, *, reason, origin="purchase", mirror_order=True):
    """Cancel a purchase invoice: hard-deletes every physical stock item it
    brought in (after confirming NONE has ever been reserved into a
    customer order — checked and acted on under a row lock in the SAME
    transaction, so a concurrent scan can't slip past the check), then
    cancels the invoice/current account via Invoice.cancel() (which deletes the
    posted supplier-debt movement and recomputes the balance).

    `reason` — why, kept on the purchase and in its history. A cancel
    without one is refused (ValueError), whoever starts it.

    Raises PurchaseCancelBlocked (nothing mutated) if any stock item is reserved,
    or Invoice.DoesNotExist / ValueError if the invoice can't be cancelled.
    Returns the now-cancelled Invoice.

    The ONE place this irreversible operation is implemented — shared by
    PurchaseCancel (the dedicated purchase-page endpoint) and InvoiceCancel
    (the generic invoice page, when reached for a type="purchase" invoice).
    """
    reason = (reason or "").strip()
    if not reason:
        raise ValueError(_gettext("Say why this purchase is cancelled."))
    with transaction.atomic():
        invoice = (Invoice.objects.select_for_update()
                   .select_related("current_account").get(pk=invoice_pk, type="purchase"))
        if invoice.status == "cancelled":
            raise ValueError(_gettext("This purchase is already cancelled."))
        # Cancelling deletes the rolls, and these are another book's goods:
        # they go back to its shelves, not out of existence.
        from .services_stock_transfer import live_transfer_of
        transfer = live_transfer_of(invoice)
        if transfer is not None:
            raise ValueError(
                _gettext("This purchase is stock transfer %(number)s from %(book)s — undo the "
                         "transfer instead.")
                % {"number": transfer.number, "book": transfer.from_book.name})

        rolls = list(
            WarehouseProductItem.objects
            .filter(purchase_invoice_item__invoice=invoice)
            .select_for_update()
            .select_related("product")
        )

        blockers = []
        for roll in rolls:
            if roll.reservations.exists():
                order_ids = list(roll.reservations.values_list("order_id", flat=True).distinct())
                blockers.append({"barcode": roll.barcode, "order_ids": order_ids})
        if blockers:
            from operating.order_purchases import rolls_on_orders
            raise PurchaseCancelBlocked(
                _gettext("Rolls from this purchase are on an order — %(rolls)s. Take them "
                         "off the order first, then cancel.")
                % {"rolls": rolls_on_orders(rolls)},
                blockers,
            )
        # Our own rolls it sent to be worked on come home as they were:
        # a draft's simply stop being away, a received one's go back to
        # the variant and cost they had — refused if one has been used.
        from .processing import release_lines, unreceive_lines, unreceive_problems
        problems = unreceive_problems(invoice)
        if problems:
            raise PurchaseCancelBlocked(
                _gettext("Rolls this purchase had worked on have been used since, so they "
                         "can't go back to what they were: %(rolls)s")
                % {"rolls": "; ".join(problems)},
                [{"barcode": p.split(":")[0], "order_ids": []} for p in problems],
            )
        unreceive_lines(invoice, user=user, keep_away=False)
        release_lines(invoice, user=user)

        _remove_purchase_rolls(rolls, reason="Purchase cancelled", user=user)
        # Nothing was brought, so nothing is owed for bringing it.
        from .purchase_charges import unpost_charges
        unpost_charges(invoice)

        was = invoice.status
        invoice.cancel(user=user)
        invoice.cancel_reason = reason
        invoice.save(update_fields=["cancel_reason", "updated_at"])
        log_purchase(invoice, "status", field="status", old=was, new="cancelled",
                     origin=origin, user=user)
        log_purchase(invoice, "field", field="cancel_reason", new=reason,
                     origin=origin, user=user)
        invoice.order_note = None
        if invoice.for_order_id:
            # The order was raised for these goods: with the purchase
            # gone, the lines it put there go too, and an order left with
            # nothing on it is cancelled along with it. `mirror_order` is
            # False when the ORDER side started this (its lines are
            # already gone, or the order itself is being cancelled).
            if mirror_order:
                from operating.order_purchases import drop_purchase_lines_from_order
                invoice.order_note = drop_purchase_lines_from_order(invoice, user=user)
            # With this purchase gone nothing is on its way for the order,
            # so the bill post_order_movement held back is due like any
            # other open order's — or stays away, if a sibling purchase
            # is still to come.
            from accounting.services_accounts import post_order_movement
            post_order_movement(invoice.for_order,
                                member=getattr(user, "member", None))
        return invoice


def _remove_purchase_rolls(rolls, *, reason, user=None):
    """Take a purchase's rolls off the shelf: an adjustment for what each
    still holds, the roll deleted (its holds with it), and every warehouse
    row they were on recounted and mirrored onto the catalog."""
    from operating.views_warehouse import _resync_wp_catalog

    touched_wp_ids = set()
    for roll in rolls:
        wp = roll.product
        touched_wp_ids.add(wp.pk)
        StockMovement.objects.create(
            product=wp, stock_item=None, movement_type="adjustment",
            quantity=-(roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity),
            reason=reason,
            reference=roll.barcode, created_by=user,
        )
        roll.delete()

    for wp_id in touched_wp_ids:
        wp = WarehouseProduct.objects.filter(pk=wp_id).first()
        if wp is None:
            continue
        total = Decimal("0")
        for r in wp.stock_items.all():
            rem = r.quantity_remaining if r.quantity_remaining is not None else (r.quantity or Decimal("0"))
            total += rem or Decimal("0")
        wp.quantity = total
        wp.save(update_fields=["quantity", "updated_at"])
        _resync_wp_catalog(wp)


class PurchaseUndoBlocked(Exception):
    """Raised by undo_purchase_receipt when some of the purchase's stock has
    been used since it came in. Carries `.blockers` — one line per roll,
    saying what became of it."""
    def __init__(self, message, blockers=None):
        super().__init__(message)
        self.blockers = blockers or []


def _roll_in_use(roll, own_order_id):
    """Why `roll` can't be taken back off the shelf, or None. Free to go:
    whole, and held by nothing but an unpacked hold of the order the
    purchase was bought for — that hold goes with it."""
    from operating.views_warehouse import _roll_meters_out

    out = _roll_meters_out(roll)
    if out > 0 or roll.status == "consumed":
        return _gettext("%(qty)s has come off it.") % {"qty": _plain(out)}
    for hold in roll.reservations.select_related("order"):
        if hold.consumed:
            return _gettext("it went out on order %(order)s.") % {"order": hold.order}
        if hold.pack_id:
            return _gettext("it is packed for order %(order)s.") % {"order": hold.order}
        if hold.order_id != own_order_id:
            return _gettext("it is held for order %(order)s.") % {"order": hold.order}
    if roll.quote_links.exists():
        return _gettext("it is on a quote.")
    if roll.transfer_lines.exists():
        return _gettext("it was moved to another book.")
    return None


def _plain(value):
    return format(value.normalize(), "f") if isinstance(value, Decimal) else str(value)


def undo_purchase_receipt(invoice_pk, user, *, origin="purchase"):
    """Received → ordered: undo a purchase received by mistake, or too soon.

    The goods are taken back off the shelf (each roll deleted, with an
    adjustment saying so), the supplier debt the receipt posted is deleted,
    and the purchase is an order again — its plan rebuilt from what was
    received, the same products, values, prices and rolls, barcodes
    included so labels already stuck on keep working when it is received
    again. A purchase bought for a customer keeps its order: the order's
    holds on these rolls go with them, and its bill waits for the goods
    again.

    Refused, nothing changed, when any roll has been used since — cut,
    shipped, packed, held for another order, quoted or moved to another
    book (PurchaseUndoBlocked) — or when the purchase is not a received
    one, or is a stock transfer (ValueError). Returns the Invoice.
    """
    from operating.views_warehouse import received_purchase_products

    with transaction.atomic():
        invoice = (Invoice.objects.select_for_update(of=("self",))
                   .select_related("current_account", "currency", "for_order")
                   .get(pk=invoice_pk, type="purchase"))
        if invoice.status != "received":
            raise ValueError(_gettext("Only a received purchase can have its receipt undone."))
        from .services_stock_transfer import live_transfer_of
        transfer = live_transfer_of(invoice)
        if transfer is not None:
            raise ValueError(
                _gettext("This purchase is stock transfer %(number)s from %(book)s — undo the "
                         "transfer instead.")
                % {"number": transfer.number, "book": transfer.from_book.name})
        rolls = list(
            WarehouseProductItem.objects
            .filter(purchase_invoice_item__invoice=invoice)
            .select_for_update(of=("self",))
            .select_related("product", "product__warehouse")
        )
        from .processing import unreceive_lines, unreceive_problems
        worked = invoice.processing_lines.exists()
        if not rolls and not worked:
            raise ValueError(_gettext("This purchase's stock links are missing, so its receipt "
                                      "can't be undone — cancel it instead."))
        blockers = []
        for roll in rolls:
            why = _roll_in_use(roll, invoice.for_order_id)
            if why:
                blockers.append(f"{roll.barcode}: {why}")
        # Our rolls it had worked on go back to what they were.
        blockers.extend(unreceive_problems(invoice))
        if blockers:
            raise PurchaseUndoBlocked(
                _gettext("Some of this purchase's stock has been used since it came in, so "
                         "its receipt can't be undone:"), blockers)

        # What was received, read before it goes: the order's plan. One
        # that sent our rolls out keeps the plan it was received from: its
        # rolls that came back are not this purchase's to list, and it can't
        # have been edited since (perform_purchase_edit refuses).
        warehouse = invoice.intake_warehouse or (rolls[0].product.warehouse if rolls else None)
        plan = dict(invoice.intake_plan or {})
        plan.update({
            "warehouse_id": str(warehouse.pk),
            "current_account_id": str(invoice.current_account_id),
            "date": invoice.date.isoformat(),
            "delivery_date": invoice.delivery_date.isoformat() if invoice.delivery_date else "",
            "notes": invoice.notes or "",
        })
        if not worked:
            products, unit = received_purchase_products(invoice)
            plan.update({"unit": unit, "products": [_plan_product(p) for p in products]})

        _remove_purchase_rolls(rolls, reason="Purchase receipt undone", user=user)
        # Its costs stay on the order and are owed again when it comes in.
        from .purchase_charges import unpost_charges
        unpost_charges(invoice)
        # Away again: the purchase is an order for that work once more.
        unreceive_lines(invoice, user=user, keep_away=True)
        invoice.unreceive(user=user)
        invoice.intake_warehouse = warehouse
        invoice.save(update_fields=["intake_warehouse", "updated_at"])
        rewrite_draft_plan(invoice, plan)
        log_purchase(invoice, "status", field="status", old="received", new="ordered",
                     origin=origin, user=user)
        if invoice.for_order_id:
            from .services_accounts import post_order_movement
            post_order_movement(invoice.for_order, member=getattr(user, "member", None))
    return invoice


def _plan_product(card):
    """One card of the edit form's payload as a draft plan carries it: no
    line or roll ids, holds or meters out — an order has none of those."""
    main = dict(card["main_product"])
    main.setdefault("name", main.get("title") or "")
    return {
        "main_product": main,
        "category_id": card.get("category_id"),
        "unit": card.get("unit"),
        "pack_type": card.get("pack_type"),
        "tracking": card.get("tracking"),
        "has_variants": card.get("has_variants", True),
        "variants": [{
            "sku": v.get("sku") or "",
            "name": v.get("name") or "",
            "attributes": v.get("attributes") or [],
            "supplier_sku": v.get("supplier_sku") or "",
            "barcode": v.get("barcode") or "",
            "price": v.get("price") or "",
            "sale_price": v.get("sale_price") or "",
            "currency": v.get("currency") or "",
            "sku_choice": "", "rename_from": "",
            "tops": [{"qty": t.get("qty"), "barcode": t.get("barcode") or "",
                      "weight_kg": t.get("weight_kg")} for t in (v.get("tops") or [])],
        } for v in card.get("variants") or []],
    }


@method_decorator(login_required, name="dispatch")
class PurchaseUndoReceipt(View):
    """Undo a purchase's receipt (undo_purchase_receipt) — the same
    permission as receiving one, since it is the receipt taken back."""

    def post(self, request, pk):
        if not can_confirm_purchase(request.user):
            return JsonResponse(
                {"success": False,
                 "error": _gettext("You don't have permission to confirm purchases — ask your manager.")},
                status=403)
        try:
            invoice = undo_purchase_receipt(pk, request.user)
        except Invoice.DoesNotExist:
            return JsonResponse({"success": False, "error": _gettext("Purchase not found.")}, status=404)
        except ValueError as exc:
            return JsonResponse({"success": False, "error": str(exc)}, status=400)
        except PurchaseUndoBlocked as exc:
            return JsonResponse({"success": False, "error": str(exc), "blocked": exc.blockers},
                                status=422)
        return JsonResponse({"success": True, "invoice_id": invoice.pk})


@method_decorator(login_required, name="dispatch")
class PurchaseCancel(View):
    """Cancel a purchase — irreversible: hard-deletes every physical stock item
    it brought in, then cancels the invoice/current account. Blocked entirely (no
    partial cancel) if ANY of its stock items has ever been reserved into a
    customer order.

    Admin-gated like other destructive warehouse actions — the stock is
    gone for good, and invoice cancellation is terminal (no restore path
    exists for any cancelled invoice).
    """

    def post(self, request, pk):
        from operating.views_warehouse import _is_admin

        if not _is_admin(request.user):
            return JsonResponse({"success": False, "error": _gettext("This action needs manager permission.")}, status=403)

        try:
            invoice = cancel_purchase_invoice(pk, request.user,
                                              reason=request.POST.get("reason"))
        except Invoice.DoesNotExist:
            return JsonResponse({"success": False, "error": _gettext("Purchase not found.")}, status=404)
        except ValueError as exc:
            return JsonResponse({"success": False, "error": str(exc)}, status=400)
        except PurchaseCancelBlocked as exc:
            return JsonResponse({"success": False, "error": str(exc), "blocked": exc.blockers}, status=422)

        # What became of the customer's order — its lines removed, the
        # order cancelled with the purchase, or left alone because it is
        # being packed (drop_purchase_lines_from_order).
        if getattr(invoice, "order_note", None):
            messages.warning(request, invoice.order_note)
        return JsonResponse({"success": True, "invoice_id": invoice.pk})


@method_decorator(login_required, name="dispatch")
class PurchaseDetach(View):
    """Take a purchase off the customer order it was bought for
    (order_purchases.detach_purchase). The purchase and its stock stay; the
    order lets go of its lines and rolls. For whoever sees the order's
    purchases card: not sales reps, who are not shown purchases yet."""

    def post(self, request, pk):
        from erp.roles import is_sales_rep
        from operating.order_purchases import CustomerOrderError, detach_purchase

        if is_sales_rep(request.user):
            return JsonResponse({"success": False, "error": _gettext("Not allowed.")}, status=403)
        with transaction.atomic():
            invoice = get_object_or_404(
                Invoice.objects.select_for_update(of=("self",)).select_related("for_order"),
                pk=pk, type="purchase")
            try:
                said = detach_purchase(invoice, user=request.user)
            except CustomerOrderError as exc:
                return JsonResponse({"success": False, "error": str(exc)}, status=400)
        messages.success(request, said)
        return JsonResponse({"success": True})


@method_decorator(login_required, name="dispatch")
class ProcessingRoll(View):
    """GET ?code=&purchase= — one of our rolls as the purchase form shows it
    before sending it to this account to be worked on (processing.lookup):
    what it is, what it can become, and why it can't go, if it can't. The
    account's book is the one the roll must be in."""

    def get(self, request, pk):
        from .processing import lookup
        account = get_object_or_404(CurrentAccount, pk=pk)
        code = (request.GET.get("code") or "").strip()
        if not code:
            return JsonResponse({"ok": False, "error": _gettext("Scan or type a roll barcode.")},
                                status=400)
        purchase = (request.GET.get("purchase") or "").strip()
        invoice = (Invoice.objects.filter(pk=int(purchase), type="purchase").first()
                   if purchase.isdigit() else None)
        # Boxes already on the list, so a printed barcode scanned again
        # finds the next one ("#12,#15").
        skip = {int(k.lstrip("#")) for k in (request.GET.get("skip") or "").split(",")
                if k.strip().lstrip("#").isdigit()}
        found = lookup(code, book=account.book, invoice=invoice, skip=skip)
        if found is None:
            return JsonResponse({"ok": False,
                                 "error": _gettext("Nothing in stock has this barcode.")},
                                status=404)
        return JsonResponse({"ok": True, "roll": found})
