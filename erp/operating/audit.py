# -*- coding: utf-8 -*-
"""Order audit trail — records every meaningful order change as an
OrderChange row so the order's original state and all later edits stay
visible on the detail page and the filterable changes page.

Capture is SIGNAL-based (Order + OrderItem pre/post save/delete), so it
covers every write path — create screen, edit screen, inline detail
edits, status transitions, packing completion, JSON APIs — without any
view having to remember to log. The acting user is picked up from a
request-scoped thread-local set by CurrentUserMiddleware.

Every receiver is exception-safe: auditing must never break a save.
"""
import threading

from django.db.models.signals import pre_save, post_save, pre_delete, post_delete
from django.dispatch import receiver

from .models import Order, OrderItem, OrderChange

_state = threading.local()


def _orders_being_deleted():
    s = getattr(_state, "deleting_orders", None)
    if s is None:
        s = _state.deleting_orders = set()
    return s


class CurrentUserMiddleware:
    """Stores request.user in a thread-local for the duration of the
    request so model signals can attribute changes to the acting user."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        _state.user = getattr(request, "user", None)
        try:
            return self.get_response(request)
        finally:
            _state.user = None


def get_current_user():
    u = getattr(_state, "user", None)
    return u if (u is not None and getattr(u, "is_authenticated", False)) else None


def _log(order, action, field=None, item_label=None, old=None, new=None):
    """`order` may be an Order instance or a raw order id."""
    try:
        OrderChange.objects.create(
            order_id=(order.pk if isinstance(order, Order) else order),
            action=action,
            field=field,
            item_label=(item_label or "")[:255] or None,
            old_value=(str(old) if old not in (None, "") else None),
            new_value=(str(new) if new not in (None, "") else None),
            created_by=get_current_user(),
        )
    except Exception:
        pass  # never let auditing break the save


# For code that has something to say the receivers can't see — e.g. that
# a batch of item rows came from the order's purchase (order_purchases).
log_change = _log


# ────────────────────────────────────────────────────────────────────
#  Order field changes
# ────────────────────────────────────────────────────────────────────
# Simple scalar fields: compared verbatim, logged one row per field.
_TRACKED_FIELDS = (
    "status", "carrier", "tracking_number", "notes", "internal_notes",
    "ettn",
    "guest_first_name", "guest_last_name", "guest_email", "guest_phone",
)
# Customer FKs: collapsed into ONE 'customer' change with resolved names.
_CUSTOMER_FIELDS = ("contact_id", "company_id", "web_client_id")


def _customer_label(order):
    return _customer_label_of(order.contact_id, order.company_id, order.web_client_id,
                              order.guest_first_name, order.guest_last_name)


def _customer_label_of(contact_id, company_id, web_client_id, first=None, last=None):
    """Who an order's customer is, from its ids — so the customer it had
    before a save can be named in the history beside the one it has now."""
    from crm.models import Company, Contact
    try:
        if contact_id:
            name = Contact.objects.filter(pk=contact_id).values_list("name", flat=True).first()
            if name:
                return f"{name} (Contact)"
        if company_id:
            name = Company.objects.filter(pk=company_id).values_list("name", flat=True).first()
            if name:
                return f"{name} (Company)"
        if web_client_id:
            from authentication.models import WebClient
            wc = WebClient.objects.filter(pk=web_client_id).first()
            if wc:
                return f"{getattr(wc, 'name', None) or wc.username} (Web)"
    except Exception:
        pass
    g = " ".join(x for x in [first, last] if x)
    return f"{g} (Guest)" if g else None


@receiver(pre_save, sender=Order)
def _audit_capture_order(sender, instance, **kwargs):
    try:
        if not instance.pk:
            instance._audit_old = None
            return
        instance._audit_old = (
            Order.objects.filter(pk=instance.pk)
            .values(*(_TRACKED_FIELDS + _CUSTOMER_FIELDS))
            .first()
        )
    except Exception:
        instance._audit_old = None


@receiver(post_save, sender=Order)
def _audit_order_saved(sender, instance, created, **kwargs):
    try:
        if created:
            _log(instance, "created",
                 new=_customer_label(instance) or "—")
            return
        old = getattr(instance, "_audit_old", None)
        if not old:
            return
        for f in _TRACKED_FIELDS:
            ov = old.get(f)
            nv = getattr(instance, f, None)
            if (ov or "") != (nv or ""):
                if f == "status":
                    _log(instance, "status", field=f, old=ov, new=nv)
                else:
                    _log(instance, "field", field=f, old=ov, new=nv)
        if any(old.get(f) != getattr(instance, f, None) for f in _CUSTOMER_FIELDS):
            before = _customer_label_of(old.get("contact_id"), old.get("company_id"),
                                        old.get("web_client_id"),
                                        old.get("guest_first_name"), old.get("guest_last_name"))
            _log(instance, "field", field="customer",
                 old=before or "—", new=_customer_label(instance) or "—")
    except Exception:
        pass


# ────────────────────────────────────────────────────────────────────
#  Order item changes (added / removed / qty & price edits)
# ────────────────────────────────────────────────────────────────────
def _item_label(item):
    try:
        return item.display_name()
    except Exception:
        return f"item #{item.pk}"


def _item_code(product_id, variant_id):
    """What a line was of, for its history: the variant's SKU, else the
    product's."""
    from marketing.models import Product, ProductVariant
    if variant_id:
        sku = ProductVariant.objects.filter(pk=variant_id).values_list("variant_sku", flat=True).first()
        if sku:
            return sku
    if product_id:
        row = Product.objects.filter(pk=product_id).values_list("sku", "title").first()
        if row:
            return row[0] or row[1]
    return None


def _fmt_qty_price(qty, price):
    """"200.00 × 2.00" — bare figures. An order's lines are saved before
    its currency is stamped, so the money is named where the history is
    shown, in the order's currency (_decorate_order_changes)."""
    q = f"{qty}" if qty is not None else "?"
    p = f"{price}" if price is not None else "?"
    return f"{q} × {p}"


def log_adjustments(order, old, new):
    """The order's charges and discounts (delivery, packing, a discount),
    before and after a save — one entry when they differ, since the form
    replaces them all at once. `old` and `new` are (label, amount) pairs,
    written as bare figures like the lines (see _fmt_qty_price)."""
    if old == new:
        return

    def said(rows):
        return " · ".join(f"{label} {amount}" for label, amount in rows) or None

    _log(order, "field", field="charges_and_discounts", old=said(old), new=said(new))


@receiver(pre_save, sender=OrderItem)
def _audit_capture_item(sender, instance, **kwargs):
    try:
        if not instance.pk:
            instance._audit_old_item = None
            return
        instance._audit_old_item = (
            OrderItem.objects.filter(pk=instance.pk)
            .values("quantity", "price", "product_id", "product_variant_id")
            .first()
        )
    except Exception:
        instance._audit_old_item = None


@receiver(post_save, sender=OrderItem)
def _audit_item_saved(sender, instance, created, **kwargs):
    try:
        if created:
            _log(instance.order_id, "item_added",
                 item_label=_item_label(instance),
                 new=_fmt_qty_price(instance.quantity, instance.price))
            return
        old = getattr(instance, "_audit_old_item", None)
        if not old:
            return
        if (old.get("product_id") != instance.product_id
                or old.get("product_variant_id") != instance.product_variant_id):
            _log(instance.order_id, "item_updated", field="product",
                 item_label=_item_label(instance),
                 old=_item_code(old.get("product_id"), old.get("product_variant_id")),
                 new=_item_code(instance.product_id, instance.product_variant_id))
            return
        if (old.get("quantity") or 0) != (instance.quantity or 0):
            _log(instance.order_id, "item_updated", field="quantity",
                 item_label=_item_label(instance),
                 old=old.get("quantity"), new=instance.quantity)
        if (old.get("price") or 0) != (instance.price or 0):
            _log(instance.order_id, "item_updated", field="price",
                 item_label=_item_label(instance),
                 old=old.get("price"), new=instance.price)
    except Exception:
        pass


@receiver(pre_delete, sender=Order)
def _audit_order_deleting(sender, instance, **kwargs):
    # Django's delete collector fires EVERY pre_delete before deleting
    # any row, so this flag is set before the cascaded OrderItem
    # post_delete receivers run.
    try:
        if instance.pk:
            _orders_being_deleted().add(instance.pk)
    except Exception:
        pass


@receiver(post_delete, sender=Order)
def _audit_order_deleted(sender, instance, **kwargs):
    try:
        _orders_being_deleted().discard(instance.pk)
    except Exception:
        pass


@receiver(post_delete, sender=OrderItem)
def _audit_item_deleted(sender, instance, **kwargs):
    try:
        # Skip when the whole ORDER is being deleted: its items cascade
        # first, and an "item removed" row written then would reference
        # a row that's gone by commit time — the FK is deferred, so the
        # insert "succeeds" and the whole delete blows up at COMMIT.
        # (An exists() check can't catch this: the Order row is still
        # present while its items cascade.)
        if instance.order_id in _orders_being_deleted():
            return
        if not Order.objects.filter(pk=instance.order_id).exists():
            return
        _log(instance.order_id, "item_removed",
             item_label=_item_label(instance),
             old=_fmt_qty_price(instance.quantity, instance.price))
    except Exception:
        pass
