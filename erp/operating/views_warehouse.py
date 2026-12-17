"""Warehouse views — list, detail, create, import products from Excel."""
import json
from decimal import Decimal, InvalidOperation
from django.conf import settings as _dj_settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Sum, F, DecimalField, ExpressionWrapper, Q
from django.db.models.functions import Coalesce
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _gettext, gettext_lazy, pgettext_lazy
from django.views import View

from .models import Warehouse, WarehouseProduct, WarehouseProductItem, StockMovement
from crm.models import record_in_reach
from marketing import units
from marketing.models import SKU_MAX_LENGTH


def _env(key, default=None):
    """Read an env var that may live in either os.environ OR the
    project's .env file (loaded by python-decouple in settings.py)."""
    import os
    val = os.environ.get(key)
    if val:
        return val
    try:
        from decouple import config as _cfg
        return _cfg(key, default=default)
    except Exception:
        return default


def _tr_upper(s):
    """Turkish-aware uppercase: i→İ and ı→I (Python's str.upper() turns
    i→I, dropping the dot). Used for SKUs like 'K48083İ.G93' so the dotted
    İ survives instead of becoming a dotless I."""
    if not s:
        return s
    return s.replace("ı", "I").replace("i", "İ").upper()


def _is_admin(user):
    """Only admins may CREATE or DELETE warehouses / delete products —
    editing an existing warehouse stays open to everyone. Admin = Django
    superuser/staff, or a Member carrying the 'admin' permission
    (authentication.Permission name='admin')."""
    if not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser or user.is_staff:
        return True
    try:
        return user.member.permissions.filter(name="admin").exists()
    except Exception:
        return False


def _warehouse_admin_only():
    """The words a non-admin is told when they try to open a warehouse.

    A warehouse is the shape of the business — which books hold stock,
    which depots an order may draw on, which of them are browsed
    together. Anyone may correct one that exists; adding another is a
    decision about the company, so it is an admin's. One sentence, in
    one place, for the page, the sidebar and the JSON alike."""
    from django.utils.translation import gettext as _t
    return _t("Only an administrator can create a warehouse.")


def _safe_decimal(value, default=None):
    """Convert any cell value to Decimal, returning default on failure."""
    if value is None or value == '':
        return default
    try:
        if isinstance(value, str):
            cleaned = value.strip().replace(',', '.').replace(' ', '')
            return Decimal(cleaned)
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default


def _label_kg(value):
    """A stock item's weight as typed off its label: kg to the hundredth,
    or None for blank, nonsense, or nothing above zero."""
    kg = _safe_decimal(value)
    if kg is None or not kg.is_finite() or kg <= 0 or kg >= Decimal("1000000"):
        return None
    return kg.quantize(Decimal("0.01"))


# Last resort for an auto-minted code, when there is no supplier name to
# abbreviate. Read from the brand profile rather than written here five
# times over: it is the house's own code, and a second brand minting
# DMF001 would be signing another company's goods.
def _fallback_prefix():
    from erp.branding import brand
    return (brand("BRAND_CODE_PREFIX") or "DMF").upper()[:6]


def _consonant_prefix(name):
    """Barcode prefix = the first 3 CONSONANTS of a supplier name, upper-cased
    and ASCII-folded (Turkish-aware). "Kızılırmak" -> "KZL", "Acme" -> "CM".
    Falls back to the brand's own code when a name has no usable consonants."""
    from .catalog_sync import _fold
    folded = _fold(name or "")               # Turkish-aware UPPER + ASCII fold
    vowels = set("AEIOU")
    cons = [c for c in folded if c.isalpha() and c not in vowels]
    return ("".join(cons[:3]) or _fallback_prefix())[:6]


def _roll_away_info(roll):
    """The purchase a stock item is away on being worked on
    (accounting.processing), for the barcode lookup to say so — scanned
    at the counter, an item at the supplier's must not read as plainly on
    the shelf. None when it is here."""
    if roll.processing_line_id is None:
        return None
    invoice = roll.processing_line.invoice
    return {"number": invoice.display_number,
            "url": reverse("accounts:purchase_order_detail", args=[invoice.pk])}


def _roll_reservation_info(roll):
    """Orders this roll is already spoken for, with nothing deducted yet.

    A hold exists from the moment the roll is picked for an order — a
    barcode scanned into a line on the order form, the packing scan, or the
    retail flow — and holds nothing back physically: quantity_remaining and
    the product quantity are untouched until the order ships. So a reserved
    roll scans as ordinary free stock unless we say otherwise, and someone
    can walk off with meters another order is counting on.

    Returns None when the roll is free."""
    from django.utils.timezone import localtime
    from .models import OrderStockReservation

    held = []
    total = Decimal("0")
    for res in (OrderStockReservation.objects
                .filter(stock_item=roll, consumed=False)
                .select_related("order", "order_item__product",
                                "order_item__product_variant")
                .order_by("-created_at", "-id")):
        if not res.order_id:
            continue
        order = res.order
        line = None
        item = res.order_item
        if item is not None:
            title = (item.product.title if item.product_id else "") or ""
            sku = (item.product_variant.variant_sku
                   if item.product_variant_id else "") or ""
            line = f"{title} [{sku}]".strip() if sku else (title.strip() or None)
        total += res.quantity or Decimal("0")
        held.append({
            "label": str(order),
            "line": line,
            "quantity": float(res.quantity or 0),
            "date": (localtime(res.created_at).strftime("%d.%m.%Y")
                     if res.created_at else None),
            "url": reverse("operating:order_detail", args=[order.pk]),
            "packing_url": reverse("operating:order_packing_list", args=[order.pk]),
        })

    if not held:
        return None
    return {"quantity": float(total), "entries": held}


def _clamp_reservations_to_roll(roll, *, user=None):
    """Shrink live holds on a roll that no longer fit on it, and say which
    orders were touched.

    A reservation stores its own snapshot of the meters held — it is not
    derived from the roll — so shortening a roll (a re-measure, a manual
    stock-out) used to leave holds claiming meters that are no longer
    there. The order kept showing the old figure, and the warehouse
    "Rezerv" roll-up kept those meters away from every other order,
    until the discrepancy finally surfaced at ship time as a shortage
    adjustment. The physical roll is the truth: a hold cannot exceed it.

    Oldest hold first — whoever reserved it first keeps their claim, and
    the shortfall lands on the most recent picker. A hold with nothing
    left to it is deleted rather than kept at zero: an empty reservation
    is a roll sitting on a packing list contributing nothing.

    Only shrinks. A roll corrected UPWARDS does not grow a hold for part
    of it: the order asked for a quantity, not for whatever the roll
    happens to carry. The one hold that does grow is the one that was the
    whole roll — see _grow_whole_roll_hold.

    The order LINE follows the hold down when — and only when — its
    quantity is still exactly the meters picked for it (see
    _line_tracks_its_rolls). On the order form there is no quantity box:
    the figure is the rolls plus whatever was typed as outsourced, so a
    shortened roll leaves it stating a length nobody picked. A line whose
    quantity was typed by hand is never moved.

    Only the trim's own difference is applied, never a recompute from
    scratch. That distinction matters: billing reads the ORDERED quantity
    precisely so an order shipped without scanning still bills (see
    Order.get_billable_line_quantities, and order #145, which billed
    nothing under the old scanned-meters rule). A line with no holds has
    nothing to trim and so is never reached from here.

    Returns a list of {order, label, was, now} for the callers to report;
    empty when everything still fits."""
    from .models import OrderStockReservation

    remaining = roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity
    remaining = remaining or Decimal("0")

    holds = list(OrderStockReservation.objects
                 .filter(stock_item=roll, consumed=False)
                 .select_related("order", "warehouse_product")
                 .order_by("created_at", "id"))
    if not holds:
        return []

    adjusted = []
    left = remaining
    for res in holds:
        was = res.quantity or Decimal("0")
        fits = was if was <= left else (left if left > 0 else Decimal("0"))
        left = left - fits
        if fits == was:
            continue
        entry = {
            "order": res.order_id,
            "label": str(res.order) if res.order_id else f"#{res.order_id}",
            "was": float(was),
            "now": float(fits),
        }
        # The meters did not go anywhere — the roll was never that long.
        # Logged as an adjustment so the order's reserved figure changing
        # on its own has a visible cause on the roll's timeline.
        StockMovement.objects.create(
            product=res.warehouse_product, stock_item=roll,
            movement_type="adjustment", quantity=(was - fits),
            reason=(f"Reservation trimmed to fit the roll "
                    f"({was:.2f}m → {fits:.2f}m) · {entry['label']}"),
            reference=roll.barcode or f"Roll #{roll.pk}",
            created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
        )
        # Decided BEFORE the write, while the reservations still hold the
        # figures the line was built from.
        line = res.order_item if _line_tracks_its_rolls(res.order_item) else None

        if fits > 0:
            res.quantity = fits
            res.save(update_fields=["quantity"])
        else:
            res.delete()

        if line is not None:
            entry["line_was"] = float(line.quantity or 0)
            line.quantity = max(Decimal("0"), (line.quantity or Decimal("0")) - (was - fits))
            line.save(update_fields=["quantity"])
            entry["line_now"] = float(line.quantity)

        _note_trim_on_order(res.order, roll, was, fits, line=line)
        adjusted.append(entry)

    return adjusted


def _grow_whole_roll_hold(roll, old_remaining, *, user=None):
    """Lengthen the hold on a roll that was sold whole, when the roll
    itself turns out longer, and say which order was touched.

    The other half of _clamp_reservations_to_roll. A hold for PART of a
    roll is a quantity somebody asked for, and a longer roll changes
    nothing about it. But a single hold for everything the roll carried
    is "this roll", not "31 meters": the roll goes out the door whole, so
    re-measuring it at 32 means 32 is shipped — and the order, left at
    31, would bill a meter short of what the customer receives (order
    #330, roll ADM10525600001618).

    So it grows only when exactly one live hold is on the roll and it
    held all of what was left before the correction. Two orders sharing a
    roll, or one holding less than all of it, are left alone.

    The order LINE follows the hold up under the same rule it follows it
    down: only while its quantity is still exactly the meters picked for
    it (_line_tracks_its_rolls).

    Returns a list of {order, label, was, now}, like the clamp; empty
    when nothing grew."""
    from .models import OrderStockReservation

    remaining = roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity
    remaining = remaining or Decimal("0")
    old_remaining = old_remaining or Decimal("0")
    if remaining <= old_remaining:
        return []

    holds = list(OrderStockReservation.objects
                 .filter(stock_item=roll, consumed=False)
                 .select_related("order", "warehouse_product")[:2])
    if len(holds) != 1:
        return []
    res = holds[0]
    was = res.quantity or Decimal("0")
    if was != old_remaining:
        return []

    entry = {
        "order": res.order_id,
        "label": str(res.order) if res.order_id else f"#{res.order_id}",
        "was": float(was),
        "now": float(remaining),
    }
    StockMovement.objects.create(
        product=res.warehouse_product, stock_item=roll,
        movement_type="adjustment", quantity=(remaining - was),
        reason=(f"Reservation grown with the roll "
                f"({was:.2f}m → {remaining:.2f}m) · {entry['label']}"),
        reference=roll.barcode or f"Roll #{roll.pk}",
        created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
    )
    # Decided BEFORE the write, while the reservations still hold the
    # figures the line was built from.
    line = res.order_item if _line_tracks_its_rolls(res.order_item) else None

    res.quantity = remaining
    res.save(update_fields=["quantity"])

    if line is not None:
        entry["line_was"] = float(line.quantity or 0)
        line.quantity = (line.quantity or Decimal("0")) + (remaining - was)
        line.save(update_fields=["quantity"])
        entry["line_now"] = float(line.quantity)

    _note_growth_on_order(res.order, roll, was, remaining, line=line)
    return [entry]


def _line_tracks_its_rolls(item):
    """Whether this order line's quantity is still simply what its rolls
    plus its outsourced meters come to.

    On the order form there is no quantity box at all: a line's quantity
    IS the meters picked for it plus the "outsourced" figure typed for
    stock coming from elsewhere (see OrderItem.outsourced_quantity, and
    syncQtyFromRolls on the create/edit form, which the server re-derives
    on save). For such a line a shortened roll is not a decision anybody
    needs to take — the quantity was never independent of the rolls, so
    leaving it behind just states a length that was never picked.

    But quantity CAN be typed: an untracked line with no warehouse stock
    behind it, the order detail page's inline quantity edit, and orders
    arriving through the web API all set it by hand. Those must be left
    exactly alone — the figure means something a roll cannot tell us.

    So the test is the invariant itself rather than the kind of line:
    only a quantity that still equals its own rolls is one we may move,
    which also means a line that has already drifted is never dragged
    further from wherever it should be.

    "Its own rolls" is either the rolls plus the outsourced meters, or the
    rolls alone: the outsourced meters are often brought in after all — a
    purchase made for the line lands rolls that are held for it — and then
    the rolls cover the whole line while the outsourced figure stays
    behind. The scanned picture reads such a line the same way (the scan
    supersedes the outsourced part, Order.compute_billable_line_quantities); reading it as
    typed by hand left order 503 billing 155.70 m for 156.00 m of rolls."""
    from django.db.models import Sum
    from .models import OrderStockReservation

    if item is None or item.quantity is None:
        return False
    scanned = (OrderStockReservation.objects
               .filter(order_item=item)
               .aggregate(s=Sum("quantity"))["s"]) or Decimal("0")
    return item.quantity in (scanned, scanned + (item.outsourced_quantity or Decimal("0")))


def _note_trim_on_order(order, roll, was, now, *, line=None):
    """Write the trim onto the order's internal notes — the team's, not
    the customer's: the printed notes go out on the order PDF and invoice.

    The warehouse page is where this happens, and the person who owns the
    order is not standing at it. Without a line here the order's reserved
    figure simply drops one day, correct but unexplained, and the packing
    screen's shortfall banner names an amount with no story behind it.

    `line` is the order line whose quantity followed the rolls down, when
    there was one — money moved, so the note says so rather than leaving
    it to be noticed on the invoice.

    Internal notes are in audit's tracked fields, so saving them also lands a row in
    the order's change history — one write, both places."""
    from django.utils.timezone import localtime, now as _now

    if order is None:
        return
    stamp = localtime(_now()).strftime("%d.%m.%Y %H:%M")
    label = roll.barcode or f"#{roll.pk}"
    text = (f"[{stamp}] Stock correction: roll {label} re-measured, so the "
            f"amount held for this order fell {was:.2f} → {now:.2f} "
            f"({was - now:.2f} less).")
    if line is not None:
        text += (f" Line quantity followed it down to {line.quantity:.2f}, "
                 f"since it is the meters picked for this order and nothing "
                 f"was picked for the difference.")
    else:
        text += (" The line quantity was entered by hand rather than picked "
                 "from rolls, so it has been left alone — reduce it, cover "
                 "the shortfall from other stock, or ship it short.")
    existing = (order.internal_notes or "").rstrip()
    order.internal_notes = f"{existing}\n{text}" if existing else text
    order.save(update_fields=["internal_notes"])


def _note_growth_on_order(order, roll, was, now, *, line=None):
    """_note_trim_on_order for a hold that grew — same place, same reason:
    the order's figure moved because of an edit made on another page."""
    from django.utils.timezone import localtime, now as _now

    if order is None:
        return
    stamp = localtime(_now()).strftime("%d.%m.%Y %H:%M")
    label = roll.barcode or f"#{roll.pk}"
    text = (f"[{stamp}] Stock correction: roll {label} re-measured, and this "
            f"order holds the whole roll, so the amount held rose "
            f"{was:.2f} → {now:.2f} ({now - was:.2f} more).")
    if line is not None:
        text += f" Line quantity followed it up to {line.quantity:.2f}."
    else:
        text += (" The line quantity was entered by hand rather than picked "
                 "from rolls, so it has been left alone.")
    existing = (order.internal_notes or "").rstrip()
    order.internal_notes = f"{existing}\n{text}" if existing else text
    order.save(update_fields=["internal_notes"])


class RollLengthError(ValueError):
    """A roll length that cannot be true — see _set_roll_length."""


def _roll_meters_out(roll):
    """Meters that have left this roll, shipped or taken off by hand."""
    if roll.quantity_remaining is None or not roll.quantity:
        return Decimal("0")
    return max(Decimal("0"), roll.quantity - roll.quantity_remaining)


def _set_roll_length(roll, new_full):
    """Correct a roll's full length in memory, keeping what has already come
    off it. Returns True when the length actually changed; the caller saves
    quantity, quantity_remaining and status, then trims the holds with
    _clamp_reservations_to_roll.

    Shared by the roll edit on the warehouse page and the purchase edit, so a
    length corrected from either place obeys the same two rules."""
    if new_full is None or new_full <= 0:
        raise RollLengthError(_gettext("Meters must be positive."))
    old_full = roll.quantity or Decimal("0")
    consumed = _roll_meters_out(roll)

    # A roll cannot have had more taken off it than it was ever
    # long. Shortening it below what has already gone out used to be
    # accepted: the remainder clamped to zero so stock stayed right,
    # while the roll's own history claimed more meters shipped than
    # ever existed — a contradiction no report can resolve later.
    #
    # If those two numbers disagree it is the OUTGOING record that is
    # wrong, not the length, so the fix belongs on the shipment or
    # stock-out. Refuse and name the figure to correct against.
    # Equal is fine: that is a roll used up exactly.
    if new_full < consumed:
        raise RollLengthError(
            _gettext("%(meters)s m has already gone out of this roll — its length "
                     "can't be shorter than that. Correct the shipment or the "
                     "stock-out first.") % {"meters": f"{consumed:.2f}"})

    if new_full == old_full:
        return False
    roll.quantity = new_full
    roll.quantity_remaining = max(Decimal("0"), new_full - consumed)

    # Status follows the meters. Correcting a length can drive
    # remaining to zero — or lift it back off zero — and leaving
    # the old status behind is what left roll #3195 flagged
    # "partial" with nothing on it: counted as live stock, listed
    # on the product page, and pickable for packing. Same rule
    # the stock-out and shipping paths apply.
    rem = roll.quantity_remaining or Decimal("0")
    if rem <= 0:
        roll.status = "consumed"
    elif rem < new_full:
        roll.status = "partial"
    else:
        roll.status = "in_stock"
    return True


def _recount_wp(wp):
    """wp.quantity = what is left on its rolls, falling back to full length
    for a roll that never had a remainder recorded."""
    total = Decimal("0")
    for r in wp.stock_items.all():
        rem = r.quantity_remaining if r.quantity_remaining is not None else (r.quantity or Decimal("0"))
        total += rem or Decimal("0")
    wp.quantity = total
    wp.save(update_fields=["quantity", "updated_at"])


def _move_roll(roll, target_wp, *, user=None, reason_out, reason_in):
    """Re-point ONE roll at another WarehouseProduct, with a paired
    StockMovement(adjustment) on each side so the move shows in both
    histories. Does not recount or re-sync either product — the caller does
    that once it has moved everything it is going to.

    Any live hold on the roll travels WITH it. OrderStockReservation
    denormalises the warehouse product purely so the list/detail pages
    can roll up reserved meters, so leaving it pointed at the source
    would strand the reservation in the warehouse the stock item just left —
    and would later cut the meters out of that warehouse's quantity
    when the order ships. Consumed rows stay put: they record where the
    stock actually went out from, which is history and did not move."""
    from .models import OrderStockReservation

    source_wp = roll.product
    meters = roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity
    meters = meters or Decimal("0")
    StockMovement.objects.create(
        product=source_wp, stock_item=None, movement_type="adjustment",
        quantity=-meters, reason=reason_out,
        reference=roll.barcode, created_by=user,
    )
    roll.product = target_wp
    roll.save(update_fields=["product"])
    OrderStockReservation.objects.filter(stock_item=roll, consumed=False).update(
        warehouse_product=target_wp)
    StockMovement.objects.create(
        product=target_wp, stock_item=roll, movement_type="adjustment",
        quantity=meters, reason=reason_in,
        reference=roll.barcode, created_by=user,
    )
    return meters


def _roll_usage_info(roll):
    """What has come off this roll, and where each cut went.

    Covers a roll that is PART used as well as one used up: both answer to
    their barcode on purpose — scanning a label should say what happened to
    the roll rather than come back empty — and in both cases "found, N m"
    alone leaves the scanner to guess whether meters are missing by mistake
    or because they shipped.

    Returns None while nothing has been cut. Otherwise reports meters used
    against the roll's original length, plus one entry per withdrawal.

    The out-movements ARE the list: every cut writes exactly one, and each
    now records what caused it (StockMovement.reservation / .order), so the
    order, its line and its packing list are read from the row rather than
    inferred. Shipping also marks a reservation consumed for the same
    meters, but that is the same event and is reached THROUGH the movement,
    so it can no longer be counted twice. A cut with no order attached is
    meters taken by hand and reads from its own reason."""
    from django.utils.timezone import localtime

    total = roll.quantity or Decimal("0")
    remaining = roll.quantity_remaining if roll.quantity_remaining is not None else total
    used = total - (remaining or Decimal("0"))
    if used <= 0:
        return None

    entries = []
    for mv in (StockMovement.objects
               .filter(stock_item=roll, movement_type="out")
               .select_related("created_by", "order",
                               "reservation__order_item__product",
                               "reservation__order_item__product_variant")
               .order_by("-created_at", "-id")):
        day = localtime(mv.created_at).date() if mv.created_at else None
        date = day.strftime("%d.%m.%Y") if day else None
        order = mv.order or (mv.reservation.order if mv.reservation_id else None)

        if order is not None:
            # Which LINE of the order this roll was cut for. One order can
            # eat several rolls across different lines, so the order number
            # alone doesn't say what this particular roll became. Only the
            # packing-scan path knows it, and order_item is SET_NULL, hence
            # the None-safety.
            line = None
            item = mv.reservation.order_item if mv.reservation_id else None
            if item is not None:
                title = (item.product.title if item.product_id else "") or ""
                sku = (item.product_variant.variant_sku
                       if item.product_variant_id else "") or ""
                line = f"{title} [{sku}]".strip() if sku else (title.strip() or None)
            entries.append({
                "kind": "order",
                "label": str(order),
                "line": line,
                "quantity": float(mv.quantity or 0),
                "date": date,
                "url": reverse("operating:order_detail", args=[order.pk]),
                # Straight to the packing list — the screen showing which
                # roll went into which pack, the usual next question after
                # "which order did this go on".
                "packing_url": reverse("operating:order_packing_list", args=[order.pk]),
            })
        else:
            entries.append({
                "kind": "movement",
                # The reason of a sample names who it went to, and this
                # roll may be another business's.
                "label": ((mv.reason or mv.reference or "").strip() or None)
                         if record_in_reach(mv.contact, mv.company) else None,
                "line": None,
                "quantity": float(mv.quantity or 0),
                "date": date,
                "by": mv.created_by.get_username() if mv.created_by else None,
                "url": None,
                "packing_url": None,
            })

    return {
        "status": roll.status,
        "consumed": roll.status == "consumed" or (remaining or Decimal("0")) <= 0,
        "total": float(total),
        "remaining": float(remaining or 0),
        "used": float(used),
        # Meters are gone but nothing records where — the caller says so
        # rather than inventing a reason.
        "entries": entries,
    }


# Where roll label photos live in the Bunny zone. A top-level folder named
# for the Django app that owns them, alongside the zone's existing `media`,
# `reviews` and `website-videos`. The YYYY/MM below mirrors the old local
# `upload_to="roll_scans/%Y/%m/"`, so recovered legacy files would drop
# straight into the same shape.
ROLL_SCAN_CDN_FOLDER = "Operating/roll_scans"


def _roll_photo_filename(product, barcode, original_name):
    """Name a label photo `<product sku>_<variant sku>_<barcode>`, so someone
    browsing the CDN can tell which stock item a photo shows without the database.

    Each part may be missing, and an absent one is dropped rather than
    leaving an empty gap: only 1,232 of 2,072 warehouse products carry a
    catalog link at all (2 of 841 in Ergene), so the parent product SKU is
    often unknown, and stock items arrive from the factory with no barcode. A
    repeated part is dropped too — the warehouse SKU and the variant SKU are
    the same string on every row that has both.

    With a barcode the name ends there: `barcode` is UNIQUE across every
    warehouse, the scan view turns a re-scan away, and a Bunny PUT would
    otherwise overwrite in silence — so the constraint that keeps two rolls
    from sharing a code is exactly what keeps two photos from sharing a
    path. Nothing further is needed to make it safe.

    WITHOUT one, a short random suffix is added. Postgres lets NULLs repeat
    under a unique constraint and the scan form does not require a barcode,
    so two unlabelled stock items of the same product would otherwise land on one
    object and the first photo would be destroyed with nothing raised.
    """
    import os
    import re
    from django.utils.crypto import get_random_string

    variant = getattr(product, "catalog_variant", None)
    parent = getattr(variant, "product", None)
    parts = [getattr(parent, "sku", None),                       # e.g. 1016
             getattr(variant, "variant_sku", None) or getattr(product, "sku", None),
             barcode]                                            # e.g. 2000047424300

    # Hand-typed SKUs and barcodes hold spaces, slashes and Turkish letters;
    # anything outside this set would change the object's path or break its URL.
    clean, seen = [], set()
    for part in parts:
        safe = re.sub(r"[^A-Za-z0-9._-]", "-",
                      str(part or "").strip())[:40].strip("-._")
        if safe and safe.casefold() not in seen:
            seen.add(safe.casefold())
            clean.append(safe)

    _, ext = os.path.splitext(os.path.basename(original_name or "capture.jpg"))
    stem = "_".join(clean) or "unidentified"
    # The barcode after cleaning, not the raw one — a code of only punctuation
    # survives the `if barcode` test but contributes nothing to the name.
    identified = bool(barcode) and clean and clean[-1].casefold() == re.sub(
        r"[^A-Za-z0-9._-]", "-", str(barcode).strip())[:40].strip("-._").casefold()
    if identified:
        return f"{stem}{ext or '.jpg'}"
    return f"{stem}_{get_random_string(8)}{ext or '.jpg'}"


def _store_roll_label_image(image, product=None, barcode=None):
    """Put a scanned label photo somewhere it will survive, and say where.

    Returns `(cdn_url, local_file)`, at most one of which is set — they map
    straight onto WarehouseProductItem.image_url / .source_image.

    Bunny first, because MEDIA_ROOT is a container path with no volume
    mounted: photos written there vanish on the next deploy, which is how
    3,611 rolls ended up pointing at files that no longer exist.

    A failed upload falls back to the local disk rather than raising. A
    label photo is worth less than the stock count it accompanies, and
    losing the whole scan because the CDN blinked would be the wrong
    trade — a local copy at least survives until the next deploy, and the
    intake itself always completes.
    """
    from django.utils import timezone as _tz

    if not image:
        return None, None
    if not getattr(_dj_settings, "USE_BUNNY_CDN", False):
        return None, image
    try:
        from marketing.utils.bunny_storage import upload_to_bunny
        stamp = _tz.now()
        name = _roll_photo_filename(product, barcode, getattr(image, "name", ""))
        path = f"{ROLL_SCAN_CDN_FOLDER}/{stamp:%Y}/{stamp:%m}/{name}"
        url = upload_to_bunny(
            image, path, content_type=getattr(image, "content_type", None))
        return url, None
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "Bunny upload failed for a roll label photo; storing it locally")
        try:
            image.seek(0)   # the failed read left the file part-consumed
        except Exception:
            pass
        return None, image


def _barcode_taken(code, *, exclude_roll_ids=()):
    """True if `code` is already carried by a roll or a product, anywhere.

    Same uniqueness domain the minter avoids (rolls + products, globally),
    so a hand-typed barcode can never land on a code the minter would
    consider taken — or vice versa."""
    code = (code or "").strip()
    if not code:
        return False
    roll_q = WarehouseProductItem.objects.filter(barcode__iexact=code)
    if exclude_roll_ids:
        roll_q = roll_q.exclude(pk__in=list(exclude_roll_ids))
    from marketing.models import ProductVariant
    return (roll_q.exists()
            or WarehouseProduct.objects.filter(barcode__iexact=code).exists()
            or ProductVariant.everywhere.filter(variant_barcode__iexact=code).exists())


def _unlabelled():
    """The minter for goods sold by count: their stock items carry no
    barcode of their own (see Product.sold_by_count)."""
    return None


def _item_minter(product, mint):
    """`mint` for a product whose items are labelled one by one, else
    _unlabelled."""
    return _unlabelled if product.sold_by_count else mint


def _barcode_minter(prefix, reserved=()):
    """Return a closure that mints fresh, GLOBALLY-UNIQUE barcodes of the form
    PREFIX + 6 digits (e.g. KZL000123). Uniqueness is checked against every
    existing roll AND product barcode, plus the ones minted in this batch, so
    each stock item across the whole system gets a one-of-a-kind code.

    `reserved` blocks codes that aren't in the database yet — the barcodes
    typed by hand elsewhere in the SAME submit. Without it an auto-minted
    stock item could be handed a code a manual stock item in the same batch is about to
    claim, and the two would collide only at write time."""
    import re as _re
    from marketing.models import ProductVariant
    prefix = (prefix or "").upper()[:6] or _fallback_prefix()
    existing = set(str(r).strip() for r in (reserved or ()) if str(r).strip())
    for qs in (
        WarehouseProductItem.objects.filter(barcode__startswith=prefix)
        .values_list("barcode", flat=True),
        WarehouseProduct.objects.filter(barcode__startswith=prefix)
        .values_list("barcode", flat=True),
        ProductVariant.everywhere.filter(variant_barcode__startswith=prefix)
        .values_list("variant_barcode", flat=True),
    ):
        existing.update(b for b in qs if b)
    # Seed the counter only from OUR own clean "PREFIX######" sequence — never
    # from unrelated long codes that merely start with the same letters (e.g.
    # a supplier whose consonants match an existing SKU prefix). Uniqueness is
    # still enforced against EVERY existing barcode via the `existing` set.
    seq_pat = _re.compile(r"^" + _re.escape(prefix) + r"(\d{6,})$")
    maxn = 0
    for b in existing:
        m = seq_pat.match(b or "")
        if m and len(m.group(1)) == 6:
            try:
                maxn = max(maxn, int(m.group(1)))
            except ValueError:
                pass
    state = {"n": maxn}

    def mint():
        while True:
            state["n"] += 1
            code = f"{prefix}{state['n']:06d}"
            if code not in existing:
                existing.add(code)
                return code

    return mint


def _product_barcode_prefix(product):
    """The code family for a product's new barcodes: its supplier's, else
    the brand's."""
    supplier = getattr(product, "supplier_account", None)
    return _consonant_prefix(supplier.name) if supplier else _fallback_prefix()


def mint_variant_barcode(variant):
    """A code of our own for a variant of goods sold by count that came
    without one: printed on a label and stuck on the goods, it is what a
    scan finds."""
    return _barcode_minter(_product_barcode_prefix(variant.product))()


def label_unlabelled_items(product):
    """Give each stock item of `product` that has no barcode one of its own.

    A product switched to "each item" needs this. While it was tracked by
    variant, its boxes came in unlabelled. Used-up items are left alone,
    because there is nothing left to stick a label on. Codes continue the
    family a row's rolls already carry, else the supplier's.
    Returns [(warehouse product, how many)]."""
    from django.db.models import Q as _Q
    fallback = _product_barcode_prefix(product)
    minters, labelled = {}, []
    rows = (WarehouseProduct.objects.filter(catalog_variant__product=product)
            .select_related("warehouse").order_by("warehouse__name", "sku"))
    for wp in rows:
        items = list(wp.stock_items.filter(_Q(barcode__isnull=True) | _Q(barcode=""))
                     .exclude(status="consumed").order_by("id"))
        if not items:
            continue
        prefix = _barcode_prefix_from_existing(wp, fallback)
        if prefix not in minters:
            minters[prefix] = _barcode_minter(prefix)
        for item in items:
            item.barcode = minters[prefix]()
            item.save(update_fields=["barcode"])
        labelled.append((wp, len(items)))
    return labelled


def _slug_token(text):
    """Compact ASCII-upper alnum token for an auto variant-SKU suffix:
    'Açık Mavi' -> 'ACIKMAVI'."""
    from .catalog_sync import _fold
    folded = _fold(text or "")
    return "".join(ch for ch in folded if ch.isalnum())[:10]


def _account_choices(book=None, include=None, suppliers_only=False):
    """Current account accounts for the goods-receipt account picker, each with its derived
    barcode prefix so the UI can preview it instantly.

    Lists the accounts THEMSELVES rather than crm.Supplier rows. Intake
    used to pick a Supplier and resolve its current account through the supplier FK,
    but the accounts carrying the real balances were imported from KARVEN
    with no Supplier row at all — so picking "MARKISS" in this panel minted
    a brand-new supplier + current account and posted the purchase there, while the money
    staff actually track sat on the untouched imported account. Choosing
    the account directly removes that whole class of drift: what you pick
    is what gets credited.

    All types are listed (not just type="supplier") — a current account can trade both
    ways, and hiding the rest is what made the right account unpickable.

    `book` — the book the form is entering the purchase in; the member's
    default book only when the caller names none. The purchase posts in
    the account's book, so listing another book's accounts would let the
    debt and the stock land in two different ledgers.

    `suppliers_only` — for a role without Accounts and customers, which
    buys without the customer list: the accounts we have bought from.
    One we have not, a customer bought from for the first time, is still
    reached by typing its name: warehouse_account_create answers with the
    account of that name rather than making a second."""
    try:
        from accounting.models_accounts import CurrentAccount
        from accounting.services_accounts import get_default_book
        # Every account, uncapped: the picker's search only looks through
        # this list, so an account cut off here can't be picked at all —
        # and typing its name offers "New account", minting a duplicate.
        # `include` — the account a reopened document is already posted
        # to, listed even if it has been deactivated since.
        wanted = Q(book=book or get_default_book(), is_active=True)
        if suppliers_only:
            wanted &= Q(type__in=("supplier", "both"))
        if include:
            wanted |= Q(pk=include)
        rows = (CurrentAccount.objects
                .filter(wanted)
                .select_related("default_currency", "contact", "company")
                .order_by("name"))
        base = getattr(_dj_settings, "BASE_CURRENCY_CODE", "USD")
        from .countries import country_line
        return [{"id": c.id, "name": c.name,
                 "type": c.get_type_display(),
                 # Flag + country, shown under the name in the picker.
                 "country_line": country_line(c.country),
                 # What the alım is denominated in: what we actually owe
                 # THEM. A line priced in anything else is converted into
                 # it at intake, at a rate the receipt shows and lets the
                 # operator override.
                 "currency": ((c.default_currency.code if c.default_currency_id else "")
                              or base),
                 "prefix": _consonant_prefix(c.name)}
                for c in rows]
    except Exception:
        return []


@login_required
def warehouse_barcode_available(request):
    """Is this hand-typed top barcode free? Drives the inline check in the
    manual-add panel so a clash is caught while typing rather than at save,
    when the whole batch would bounce.

    Advisory only — the save path re-checks inside its own validation pass,
    which is what actually guarantees uniqueness. Two people typing the same
    code at once would both see "free" here; the second save is refused."""
    code = (request.GET.get("code") or "").strip()
    if not code:
        return JsonResponse({"available": False, "reason": "empty"})

    roll = (WarehouseProductItem.objects
            .select_related("product", "product__warehouse")
            .filter(barcode__iexact=code).first())
    if roll:
        return JsonResponse({
            "available": False, "reason": "roll",
            "used_by": f"{roll.product.name} · {roll.product.warehouse.name}",
        })
    wp = (WarehouseProduct.objects.select_related("warehouse")
          .filter(barcode__iexact=code).first())
    if wp:
        return JsonResponse({
            "available": False, "reason": "product",
            "used_by": f"{wp.name} · {wp.warehouse.name}",
        })
    return JsonResponse({"available": True})


@login_required
def warehouse_product_sku_available(request):
    """Is this SKU free for a NEW main product? The goods-receipt card asks
    while it is typed, so a clash shows at once instead of bouncing the
    batch at save — which re-checks the same way (_intake_resolve_products).
    A product's name may repeat; its SKU may not."""
    from marketing.models import Product
    sku = (request.GET.get("sku") or "").strip()
    if not sku:
        return JsonResponse({"available": False, "reason": "empty"})
    clash = Product.objects.filter(sku__iexact=sku).first()
    if clash is not None:
        return JsonResponse({"available": False, "used_by": clash.title or clash.sku})
    return JsonResponse({"available": True})


@login_required
def warehouse_account_create(request):
    """Create (or reuse) a current account account straight from the manual-add
    panel's account box, so a delivery from a new supplier doesn't force
    a detour through the accounting pages. Matching is by folded name —
    the same Turkish-aware fold the barcode prefix uses — so "Kızılırmak"
    and "KIZILIRMAK" resolve to the existing account instead of creating a
    near-duplicate that would split its balance.

    Creates the ACCOUNT only, deliberately not a crm.Supplier: a Supplier
    used to be the thing minted here, and its post_save auto-created a
    second current account alongside whatever account already held that vendor's
    balance. Suppliers remain a CRM/procurement concept; purchases post
    to accounts.

    `book_id` — the book the form is working in, so the new account sits
    beside the ones it listed; the member's default book when absent.

    Returns the account the caller should select, plus its derived
    barcode prefix, and `created` so the UI can say which happened."""
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST required"}, status=405)

    from accounting.models import CurrencyCategory
    from accounting.models_accounts import CurrentAccount
    from accounting.models import Book
    from accounting.services_accounts import get_default_book, member_can_use_book
    from .catalog_sync import _fold

    try:
        data = json.loads(request.body or "{}")
    except (json.JSONDecodeError, TypeError):
        data = {}
    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip()
    email = (data.get("email") or "").strip()
    currency_code = (data.get("currency") or "").strip().upper()

    if not name:
        return JsonResponse({"success": False, "error": _gettext("The account name is required.")}, status=400)

    book_id = str(data.get("book_id") or "").strip()
    if book_id:
        book = Book.objects.filter(pk=int(book_id)).first() if book_id.isdigit() else None
        if not member_can_use_book(getattr(request.user, "member", None), book):
            return JsonResponse({"success": False,
                                 "error": str(_lz("You don't have access to this book."))},
                                status=403)
    else:
        book = get_default_book()
    folded = _fold(name)
    existing = next(
        (c for c in CurrentAccount.objects.filter(book=book, is_active=True)
         if _fold(c.name) == folded), None
    )
    if existing is not None:
        return JsonResponse({
            "success": True, "created": False, "id": existing.id,
            "name": existing.name, "prefix": _consonant_prefix(existing.name),
            # What the page defaults its prices to.
            "currency": getattr(existing.default_currency, "code", "") or "",
        })

    # What we will owe them in — asked, never assumed: every purchase from
    # the account is billed in it, and its prices default to it.
    currency = CurrencyCategory.objects.filter(code=currency_code).first() if currency_code else None
    if currency is None:
        return JsonResponse({"success": False,
                             "error": str(_lz("Choose the currency this account is kept in."))},
                            status=400)
    current_account = CurrentAccount.objects.create(
        book=book, name=name, type="supplier",
        default_currency=currency,
        phone=phone[:30], email=email,
        created_by=getattr(request.user, "member", None),
    )
    return JsonResponse({
        "success": True, "created": True, "id": current_account.id,
        "name": current_account.name, "prefix": _consonant_prefix(current_account.name),
        "currency": getattr(current_account.default_currency, "code", "") or "",
    })


# DB category slugs → display labels for the manual-add "Product Group"
# select (unknown slugs fall back to the raw name). Translated per request,
# so the select follows the viewer's language like the rest of the page.
def _product_category_choices():
    """ProductCategories for the manual-add "Product Group" select, fabric first
    (it's the default for warehouse-minted products — this is a fabric mill)."""
    try:
        from django.db.models import Count
        from marketing.models import Product, ProductCategory
        rows = list(ProductCategory.objects.all().order_by("name"))
        rows.sort(key=lambda c: (c.name != "fabric", c.name))
        # A new product starts on the unit most of its group already uses
        # (its pack follows the unit); a group with none starts on piece.
        unit_of = {}
        for r in (Product.objects.filter(category__isnull=False)
                  .values("category_id", "unit").annotate(n=Count("id"))
                  .order_by("category_id", "-n", "unit")):
            unit_of.setdefault(r["category_id"], r["unit"])
        return [{"id": c.id, "name": c.name,
                 "label": c.label,
                 # What a new product of the group is asked per variant.
                 "attribute_names": c.variant_attribute_names(),
                 "unit": unit_of.get(c.id, "piece"),
                 "is_default": c.name == "fabric"} for c in rows]
    except Exception:
        return []


def _pack_type_choices():
    """What one stock item can be, for the intake form's "Packed as" select:
    the title-case label, the singular and plural nouns the form words its
    rows with, and which pack each unit starts on. Likewise the tracking a
    new product is asked for, and the one each unit starts on."""
    return {
        "choices": [
            {"value": value, "label": str(label),
             "one": str(WarehouseProduct.PACK_NOUN[value][0]),
             "many": str(WarehouseProduct.PACK_NOUN[value][1])}
            for value, label in WarehouseProduct.PACK_CHOICES
        ],
        "for_unit": WarehouseProduct.PACK_FOR_UNIT,
        "tracking": [{"value": value, "label": str(label)}
                     for value, label in units.TRACKING_CHOICES],
        "tracking_for_unit": units.TRACKING_FOR_UNIT,
    }


def product_attribute_names(product=None, category=None):
    """The attributes a product's variants are described by, in order: its
    group's preset first, then any other attribute its variants carry. A
    new product (no `product`) gets its group's preset."""
    from marketing.models import ProductVariant
    category = category or (product.category if product is not None and product.category_id else None)
    names = category.variant_attribute_names() if category is not None else []
    if product is not None:
        Through = ProductVariant.product_variant_attribute_values.through
        for name in (Through.objects.filter(productvariant__product=product)
                     .order_by("id")
                     .values_list("productvariantattributevalue__product_variant_attribute__name",
                                  flat=True)):
            if name not in names:
                names.append(name)
    return names


def _product_facts(product, invoice=None):
    """What the goods-receipt form states about an existing main product:
    its type, unit, pack and tracking, and whether this purchase may still
    change the last three (`unit_locked` — see _product_stock_elsewhere)."""
    category = product.category if product.category_id else None
    return {
        "category_label": category.label if category else "",
        "unit": product.unit,
        "unit_label": str(dict(units.UNIT_CHOICES).get(product.unit, product.unit)),
        "pack_type": product.pack_type,
        "pack_label": str(dict(units.PACK_CHOICES).get(product.pack_type, product.pack_type)),
        "tracking": product.tracking,
        "tracking_label": str(dict(units.TRACKING_CHOICES).get(product.tracking, product.tracking)),
        "unit_locked": _product_stock_elsewhere(product, invoice),
        "attribute_names": product_attribute_names(product),
    }


def _default_fabric_category():
    """The 'fabric' ProductCategory (or None) — default type for every product
    minted through the warehouse flows, so invoices never show a blank type."""
    try:
        from marketing.models import ProductCategory
        return ProductCategory.objects.filter(name="fabric").first()
    except Exception:
        return None


def _intake_unit(unit):
    """A unit code the form sent, if it is one the product can hold."""
    unit = (unit or "").strip()
    return unit if unit in dict(units.UNIT_CHOICES) else None


def _product_stock_elsewhere(product, invoice=None):
    """Whether `product` holds stock that did not come in on `invoice`.

    A product's unit and pack describe all of its stock, so a purchase may
    set them only while every item it has came in on that purchase — or it
    has none yet. Otherwise they are the product's to change, on its own
    page."""
    items = WarehouseProductItem.objects.filter(product__catalog_variant__product=product)
    if invoice is not None:
        items = items.exclude(purchase_invoice_item__invoice=invoice)
    return items.exists()


def _product_sku_minter(prefix):
    """Closure that mints GLOBALLY-UNIQUE marketing.Product SKUs of the form
    PREFIX + 3+ digits (e.g. KZL004) — same supplier prefix as the barcodes.
    Mirrors _barcode_minter but targets the DB-unique Product.sku column,
    case-insensitively (matching catalog_sync._safe_sku's sku__iexact). Seeds
    the counter from our own clean "PREFIX###" sequence so unrelated typed SKUs
    that merely share the prefix don't inflate it, while collision-checking
    against EVERY existing Product.sku so a minted code never equals one. The
    caller must STILL guard create() with an IntegrityError retry — the DB
    UNIQUE constraint is the final arbiter under concurrency."""
    import re as _re
    from marketing.models import Product as _Prod
    prefix = (prefix or "").upper()[:6] or _fallback_prefix()
    existing = set()
    for s in _Prod.objects.filter(sku__istartswith=prefix).values_list("sku", flat=True):
        if s:
            existing.add(s.upper())
    # Seed ONLY from OUR own clean "PREFIX" + 3..5-digit sequence (e.g. KZL004),
    # never from long real product codes that merely share the prefix (the
    # warehouse already has 8-digit "KZL36900959"-style SKUs). Uniqueness is
    # still enforced against EVERY existing sku via the `existing` set.
    seq_pat = _re.compile(r"^" + _re.escape(prefix) + r"(\d{3,5})$")
    maxn = 0
    for s in existing:
        m = seq_pat.match(s)
        if m:
            try:
                maxn = max(maxn, int(m.group(1)))
            except ValueError:
                pass
    state = {"n": maxn}

    def mint():
        while True:
            state["n"] += 1
            code = f"{prefix}{state['n']:03d}"[:SKU_MAX_LENGTH]
            if code.upper() not in existing:
                existing.add(code.upper())
                return code

    return mint


def _variant_sku_exists(sku):
    """True if a marketing ProductVariant already owns this (globally-unique)
    variant_sku — used to keep AUTO-generated variant SKUs collision-free."""
    try:
        from marketing.models import ProductVariant
        return ProductVariant.objects.filter(variant_sku__iexact=sku).exists()
    except Exception:
        return False


def _add_stock_to_variant(wp, stock_items, mint, user, *, notes_supplier=None,
                         unit_cost=None):
    """Create a WarehouseProductItem + StockMovement(in) for each stock item with a
    positive qty, recompute wp.quantity from ALL its rolls, and return
    (added_qty, new_roll_ids). Shared by WarehouseManualAdd (create) and
    WarehousePurchaseEdit (edit) so intake and edit never drift into two
    subtly different copies of the same "receive stock" logic. Does NOT sync
    the catalog — call _resync_wp_catalog(wp) separately once all of a
    request's stock items have been applied.

    Each item is stamped with what it cost, which is the whole reason
    the ledger can credit stock out at a price somebody actually paid.
    The default reads wp.cost_usd, which every caller has just set to the
    price on the batch being received; `unit_cost` overrides it for a
    caller that knows better. Stamped once here and never rewritten —
    wp.cost_usd moves on to the next batch, this does not."""
    first_barcode = None
    added_qty = Decimal("0")
    new_roll_ids = []
    for t in stock_items:
        qty = _safe_decimal(t.get("qty"))
        if qty is None or qty <= 0:
            continue
        # A stock item that arrived already labelled keeps ITS barcode — scanning
        # the supplier's own label is the whole point, and re-labelling it
        # would leave the physical roll and our record disagreeing. Callers
        # validate the code for uniqueness BEFORE any writing starts.
        # `mint` gives None for goods sold by count (_unlabelled): their
        # barcode names the variant, so a box gets no code of its own.
        code = (t.get("barcode") or "").strip() or mint()
        if first_barcode is None:
            first_barcode = code
        roll = WarehouseProductItem.objects.create(
            product=wp, quantity=qty, quantity_remaining=qty,
            barcode=code, weight_kg=_label_kg(t.get("weight_kg")),
            notes=(f"Supplier: {notes_supplier}" if notes_supplier else None),
            scanned_by=user,
            unit_cost_base=(unit_cost if unit_cost is not None else wp.cost_usd),
        )
        StockMovement.objects.create(
            product=wp, stock_item=roll, movement_type="in",
            quantity=qty, reason="Manual add",
            reference=roll.pick_key, created_by=user,
        )
        added_qty += qty
        new_roll_ids.append(roll.pk)

    # Quantity = sum of remaining meters across ALL rolls (covers reusing an
    # existing same-SKU product, not just the stock items just added here).
    total = Decimal("0")
    for rr in wp.stock_items.all():
        rem = rr.quantity_remaining if rr.quantity_remaining is not None else (rr.quantity or Decimal("0"))
        total += rem or Decimal("0")
    wp.quantity = total
    # WarehouseProduct.barcode is NOT set from a roll. A barcode identifies
    # one physical stock item; a product is many of them, so stamping the first
    # one's code onto the parent made it advertise a code that belonged to a
    # single roll — and kept that code reserved after the roll was gone, so
    # re-entering the same stock item was refused as a duplicate. The field stays
    # for a product's own article barcode, entered by hand.
    wp.save(update_fields=["quantity", "updated_at"])
    return added_qty, new_roll_ids


def _resync_wp_catalog(wp):
    """Re-mirror wp.quantity (+ cost) onto its linked catalog ProductVariant
    in place, WITHOUT touching its identity (sku/attributes/product).

    Deliberately calls sync_roll_to_catalog(variant_sku=wp.sku, ...) rather
    than resync_warehouse_product(wp) — the latter is for an edit of the
    product itself and may rename the variant or move it to another main
    product. sync_roll_to_catalog's existing-variant branch only updates
    variant_cost and the attributes in place."""
    if not wp.catalog_variant_id:
        return
    from .catalog_sync import sync_roll_to_catalog, CatalogSyncConflict
    cv = wp.catalog_variant
    av = (cv.product_variant_attribute_values
          .select_related("product_variant_attribute").first())
    attribute_name = av.product_variant_attribute.name if av else None
    attribute_value = av.product_variant_attribute_value if av else None
    try:
        sync_roll_to_catalog(
            base_name=cv.product.title,
            attribute_name=attribute_name,
            attribute_value=attribute_value,
            variant_sku=wp.sku,
            cost=wp.cost_usd,
            existing_base_product=cv.product,
        )
    except CatalogSyncConflict:
        pass


def _barcode_prefix_from_existing(wp, fallback_prefix):
    """Derive a new stock item's barcode prefix from an existing roll already on
    this WarehouseProduct, so adding stock to an EXISTING purchase line
    during an edit keeps the same barcode family even if the supplier's
    name has since changed (which would make _consonant_prefix(supplier.name)
    mint a different, mismatched prefix). Falls back to fallback_prefix
    (the normal supplier-derived prefix) when there's no existing barcode
    to read, e.g. a brand-new line."""
    import re as _re
    roll = (wp.stock_items.exclude(barcode__isnull=True).exclude(barcode="")
            .order_by("id").first())
    if roll and roll.barcode:
        m = _re.match(r"^([A-Za-z]+)\d+$", roll.barcode)
        if m:
            return m.group(1).upper()[:6]
    return fallback_prefix


def _merge_warehouse_dupes_by_sku(warehouse, sku, keep=None):
    """Consolidate every WarehouseProduct in `warehouse` that shares `sku`
    (case-insensitive) into ONE record — the same SKU is the same variant and
    must never show as two rows. Moves the duplicates' rolls (stock_items) + stock
    movements onto the survivor, recomputes its quantity from all its rolls,
    keeps a single catalog variant (deleting any now-orphaned hidden ones +
    their emptied parent), and deletes the emptied duplicates. Survivor = `keep`
    when given, else the lowest-id match. Returns (survivor, merged_count)."""
    from django.db import transaction as _tx
    from .models import OrderStockReservation
    sku = (sku or "").strip()
    if not sku:
        return keep, 0
    dupes = list(WarehouseProduct.objects
                 .filter(warehouse=warehouse, sku__iexact=sku).order_by("id"))
    if len(dupes) <= 1:
        return (keep or (dupes[0] if dupes else None)), 0
    survivor = keep if (keep and any(d.pk == keep.pk for d in dupes)) else dupes[0]
    orphan_variant_ids = set()
    merged = 0
    with _tx.atomic():
        for dup in dupes:
            if dup.pk == survivor.pk:
                continue
            WarehouseProductItem.objects.filter(product=dup).update(product=survivor)
            StockMovement.objects.filter(product=dup).update(product=survivor)
            # Reservations cascade on warehouse_product, so they have to be
            # re-pointed BEFORE dup.delete() below — otherwise merging two
            # rows of the same SKU silently drops live holds while their
            # stock items survive on the survivor.
            OrderStockReservation.objects.filter(warehouse_product=dup).update(
                warehouse_product=survivor)
            if not survivor.catalog_variant_id and dup.catalog_variant_id:
                survivor.catalog_variant_id = dup.catalog_variant_id
            elif dup.catalog_variant_id and dup.catalog_variant_id != survivor.catalog_variant_id:
                orphan_variant_ids.add(dup.catalog_variant_id)
            dup.delete()
            merged += 1
        # Survivor quantity = sum of remaining meters across ALL its rolls.
        total = Decimal("0")
        for r in survivor.stock_items.all():
            rem = r.quantity_remaining if r.quantity_remaining is not None else (r.quantity or Decimal("0"))
            total += rem or Decimal("0")
        survivor.quantity = total
        survivor.save(update_fields=["quantity", "catalog_variant", "updated_at"])
        # Catalog cleanup: drop variants no warehouse product points at anymore,
        # then mirror the survivor's stock onto its variant + parent product.
        try:
            from marketing.models import ProductVariant, Product as _Prod
            from django.db.models import Sum as _Sum
            for vid in orphan_variant_ids:
                if WarehouseProduct.objects.filter(catalog_variant_id=vid).exists():
                    continue
                v = ProductVariant.objects.filter(pk=vid).first()
                if not v:
                    continue
                pid = v.product_id
                v.delete()
                if (_Prod.objects.filter(pk=pid, featured=False).exists()
                        and not ProductVariant.objects.filter(product_id=pid).exists()):
                    _Prod.objects.filter(pk=pid).delete()
            # The survivor's catalog variant needs no quantity write: it
            # reads whatever WarehouseProduct rows point at it, and the merge
            # has just made that this one row holding `total`.
        except Exception:
            import traceback
            traceback.print_exc()
    return survivor, merged


def _can_transfer_out(request, warehouse):
    """Whether to offer "transfer to another book" on this warehouse's page."""
    from .views_transfer import _may_transfer, _targets
    if warehouse.is_combined or not _may_transfer(request, warehouse.accounting_book):
        return False
    return bool(_targets(request, warehouse))


def warehouse_guarded(view):
    """404 a warehouse route for a member who may not read its shelves.

    `book_guarded` follows one FK to one book, which a combined warehouse
    does not have: its stock belongs to its members' books, and it is
    readable by anyone who works in one of them (Warehouse.visible_to).
    404 rather than 403, as book_guarded does."""
    from functools import wraps
    from django.http import Http404

    @wraps(view)
    def wrapper(request, *args, pk=None, **kwargs):
        warehouse = get_object_or_404(Warehouse, pk=pk)
        if not warehouse.visible_to(getattr(request.user, "member", None)):
            raise Http404("No such record.")
        return view(request, *args, pk=pk, **kwargs)
    return wrapper


def warehouse_in_reach(view):
    """warehouse_guarded for the stock pages UNDER a warehouse — its
    products, rolls, movements, lookups — which name it as `pk` or
    `warehouse_pk`.

    Looser than warehouse_guarded by one step: a combined warehouse's
    page links to its members' own product pages, so a member warehouse
    opens for whoever may read the combined one (Warehouse.in_reach_of).
    Anything else is 404 — a branch with its own book does not read
    another business's shelves, movements or the customer names written
    into them by typing a warehouse id."""
    from functools import wraps
    from django.contrib.auth.views import redirect_to_login
    from django.http import Http404

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        pk = kwargs.get("pk", kwargs.get("warehouse_pk"))
        warehouse = get_object_or_404(Warehouse, pk=pk)
        if not warehouse.in_reach_of(getattr(request.user, "member", None)):
            raise Http404("No such record.")
        return view(request, *args, **kwargs)
    return wrapper


def _listed_warehouses(user):
    # Only the books this member works in. A warehouse's stock is its
    # book's asset, so someone assigned to Ergene has no business
    # reading Laleli's shelves — and a warehouse with no book stated
    # is shown to nobody rather than to everybody.
    from accounting.services_accounts import member_books
    # A combined warehouse has no book of its own. Merging two books'
    # depots into one is a decision that they are browsed together,
    # so it is listed for anyone who works in ONE of its members'
    # books — and, like everything else, shown whole (Warehouse.visible_to).
    member = getattr(user, "member", None)
    allowed = set(member_books(member).values_list("pk", flat=True))
    return [
        w for w in Warehouse.objects.filter(
            Q(accounting_book__in=allowed) | Q(kind='combined'),
        ).annotate(
            n_products=Count('products'),
        ).prefetch_related('combined_sources').order_by('name')
        if not w.is_combined
        or {m.accounting_book_id for m in w.combined_sources.all()} & allowed
    ]


def _skips_warehouse_list(user, warehouses):
    """One warehouse in reach: the list is a click with no choice in it,
    so it opens that warehouse. Admins keep the list — the "new
    warehouse" button lives there."""
    return len(warehouses) == 1 and not _is_admin(user)


@method_decorator(login_required, name='dispatch')
class WarehouseList(View):
    template_name = "operating/warehouse_list.html"

    def get(self, request):
        warehouses = _listed_warehouses(request.user)
        if _skips_warehouse_list(request.user, warehouses):
            return redirect('operating:warehouse_detail', warehouses[0].pk)
        # Combined (ortak) warehouses own no products — their card shows
        # the MEMBERS' variant count and member names instead.
        for w in warehouses:
            if w.is_combined:
                w.member_list = sorted(w.combined_sources.all(),
                                       key=lambda m: (m.name or '').lower())
                w.n_products = WarehouseProduct.objects.filter(
                    warehouse_id__in=[m.pk for m in w.member_list]).count()
        # "Son Hareketler" preview — the latest activity across every
        # warehouse, linking to the full filterable feed.
        recent = _decorate_movements(list(
            StockMovement.objects
            .filter(product__warehouse__in=warehouses)
            .select_related("product", "product__warehouse", "created_by",
                            "product__catalog_variant__product")
            .order_by("-created_at")[:6]
        ))
        scope = {i for w in warehouses for i in w.scope_ids()}
        return render(request, self.template_name, {
            'warehouses': warehouses,
            'recent_movements': recent,
            # At suppliers being worked on, on these shelves (warehouse_away).
            'away_count': (WarehouseProductItem.objects
                           .filter(product__warehouse_id__in=scope,
                                   processing_line__isnull=False)
                           .exclude(status="consumed").count()),
        })


def _get_book_choices(request=None):
    """The books a warehouse may be created in, for the form dropdown.

    Scoped to the member's own assignments: a warehouse's book decides
    who may read its shelves and which orders may draw on them, so
    offering somebody a book they do not work in is offering them a way
    to put stock somewhere they cannot see it. Unscoped when no request
    is passed, for the callers that have none.
    """
    try:
        from accounting.models import Book
        from accounting.services_accounts import member_books
        if request is not None:
            member = getattr(request.user, "member", None)
            return member_books(member).order_by('name')
        return Book.objects.all().order_by('name')
    except Exception:
        return []


def _resolve_warehouse_book(request, kind='normal'):
    """The Book a warehouse is being saved in, or (None, error).

    Required for a normal warehouse — it states which book owns its
    stock — and checked against the member's assignments, because the id
    comes from a form the browser controls. A combined warehouse owns no
    stock and takes no book: (None, None).
    """
    if kind == 'combined':
        return None, None
    book_id = (request.POST.get('accounting_book') or '').strip()
    if not book_id.isdigit():
        return None, _gettext("Pick a book — a warehouse's stock is an asset of a book.")
    from accounting.services_accounts import member_books
    member = getattr(request.user, "member", None)
    book = member_books(member).filter(pk=int(book_id)).first()
    if book is None:
        return None, _gettext("You can't open a warehouse in this book.")
    return book, None


def _combined_form_ctx(warehouse=None, request=None):
    """Shared context for the warehouse form: books + the normal warehouses
    offered as members of a combined (ortak) warehouse."""
    choices = list(Warehouse.objects.filter(
        kind='normal',
        accounting_book__in=_get_book_choices(request),
    ).order_by('name'))
    ctx = {
        'warehouse': warehouse,
        'ships_to_choices': Warehouse.SHIPS_TO_CHOICES,
        'books': _get_book_choices(request),
        # Only warehouses from books this member works in: MERGING another
        # book's warehouse in is a decision to browse the two together,
        # and that is not one to make about a book you do not work in.
        # (Reading a merge someone else made is another matter — see
        # Warehouse.visible_to.)
        'member_choices': choices,
        'combined_selected': set(),
        # Members this editor was not offered, because they sit in a book
        # they do not work in. Shown, so the form does not appear to say
        # the warehouse merges fewer depots than it does, and kept on save
        # rather than dropped: a box that was never offered cannot have
        # been unticked.
        'locked_members': [],
    }
    if warehouse is not None and warehouse.is_combined:
        ctx['combined_selected'] = set(
            warehouse.combined_sources.values_list('id', flat=True))
        offered = {w.pk for w in choices}
        ctx['locked_members'] = [m for m in warehouse.combined_sources.order_by('name')
                                 if m.pk not in offered]
    return ctx


def _parse_combined_fields(request, *, warehouse=None):
    """Read kind + member selection from the warehouse form POST.
    Returns (kind, sources, error). Members must be NORMAL warehouses
    (no combined-of-combined) and a combined warehouse needs ≥ 2.

    `warehouse` is the one being edited, if any: its own row is never a
    member of itself, and members sitting in a book this editor does not
    work in are kept. Those were not on the form, so their absence from
    the POST is not somebody removing them — it is the form having
    nothing to say about them."""
    kind = (request.POST.get('kind') or 'normal').strip()
    if kind not in ('normal', 'combined'):
        kind = 'normal'
    if kind != 'combined':
        return 'normal', [], None
    ids = [int(x) for x in request.POST.getlist('combined_sources') if str(x).isdigit()]
    # Only the members the form offered: another book's warehouse would
    # be a way to read its shelves.
    qs = Warehouse.objects.filter(pk__in=ids, kind='normal',
                                  accounting_book__in=_get_book_choices(request))
    if warehouse is not None:
        qs = qs.exclude(pk=warehouse.pk)
    sources = list(qs)
    if warehouse is not None and warehouse.is_combined:
        offered = {b.pk for b in _get_book_choices(request)}
        picked = {w.pk for w in sources}
        sources += [m for m in warehouse.combined_sources.all()
                    if m.pk not in picked and m.accounting_book_id not in offered]
    if len(sources) < 2:
        return kind, sources, _gettext("Pick at least two regular warehouses for a combined warehouse.")
    return kind, sources, None


@method_decorator(login_required, name='dispatch')
class WarehouseCreate(View):
    template_name = "operating/warehouse_form.html"

    def dispatch(self, request, *args, **kwargs):
        # The form and the save both — an unreachable button is courtesy,
        # this is the rule. Back to the list with a reason rather than a
        # bare 403: they were offered the page by a link somewhere.
        if not _is_admin(request.user):
            messages.error(request, _warehouse_admin_only())
            return redirect('operating:warehouse_list')
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        return render(request, self.template_name, _combined_form_ctx(request=request))

    def post(self, request):
        name = (request.POST.get('name') or '').strip()
        location = (request.POST.get('location') or '').strip()
        city, country = _warehouse_place(request)
        on_storefront = request.POST.get('on_storefront') == 'on'
        description = (request.POST.get('description') or '').strip()

        if not name:
            messages.error(request, "Name is required")
            return render(request, self.template_name, _combined_form_ctx(request=request))
        if Warehouse.objects.filter(name__iexact=name).exists():
            messages.error(request, "A warehouse with this name already exists")
            return render(request, self.template_name, _combined_form_ctx(request=request))

        kind, sources, kind_err = _parse_combined_fields(request)
        if kind_err:
            messages.error(request, kind_err)
            return render(request, self.template_name, _combined_form_ctx(request=request))

        book, book_err = _resolve_warehouse_book(request, kind)
        if book_err:
            messages.error(request, book_err)
            return render(request, self.template_name, _combined_form_ctx(request=request))

        ships_to, ships_to_countries, ships_best_to = _warehouse_reach(request)
        wh = Warehouse.objects.create(
            name=name,
            location=location or None,
            city=city,
            country=country,
            on_storefront=on_storefront,
            ships_to=ships_to,
            ships_to_countries=ships_to_countries,
            ships_best_to=ships_best_to,
            description=description or None,
            accounting_book=book,
            kind=kind,
        )
        if sources:
            wh.combined_sources.set(sources)
        messages.success(request, f"Warehouse '{wh.name}' created")
        return redirect(reverse('operating:warehouse_detail', args=[wh.pk]))


def _warehouse_reach(request):
    """The shipping reach a warehouse form posted (operating.shipping):
    ships_to, its countries, and the countries it ships best to — codes
    from the list, each once; "every country" keeps no list."""
    from .countries import country_choices
    known = {code for code, _name in country_choices()}

    def codes(field):
        out = []
        for value in request.POST.getlist(field):
            value = (value or '').strip().upper()
            if value in known and value not in out:
                out.append(value)
        return out

    ships_to = request.POST.get('ships_to')
    countries = codes('ships_to_countries')
    if ships_to not in ('only', 'except') or not countries:
        ships_to, countries = 'everywhere', []
    return ships_to, countries, codes('ships_best_to')


def _warehouse_place(request):
    """The city and country a warehouse form posted. The country is a code
    from the list (operating/countries.py); anything else is dropped."""
    from .countries import country_choices
    city = (request.POST.get('city') or '').strip()
    country = (request.POST.get('country') or '').strip().upper()
    if country not in {code for code, _name in country_choices()}:
        country = ''
    return city, country


@method_decorator(login_required, name='dispatch')
class WarehouseCreatePartial(View):
    """Sidebar-mounted Add Warehouse form.

    GET  → returns just the inner form HTML (loaded via HTMX into the
           sidebar overlay in base.html).
    POST → expects X-Requested-With:XMLHttpRequest and returns JSON
           {success, warehouse_id, redirect_url} so the front-end can
           show a toast and either close the sidebar or redirect.
    """
    template_name = "operating/_warehouse_form_partial.html"

    def get(self, request):
        if not _is_admin(request.user):
            # HTMX swaps this into the sidebar, which it does not do for a
            # 4xx — so the refusal is the panel's content rather than its
            # status. The POST below is the one that has to say no.
            from django.utils.html import escape
            return HttpResponse(
                '<div style="padding:22px; color:#64748b; font-size:13.5px;">'
                f'{escape(_warehouse_admin_only())}</div>')
        return render(request, self.template_name, {
            'books': _get_book_choices(request),
        })

    def post(self, request):
        if not _is_admin(request.user):
            return JsonResponse({"success": False, "error": _warehouse_admin_only()},
                                status=403)
        name = (request.POST.get('name') or '').strip()
        location = (request.POST.get('location') or '').strip()
        city, country = _warehouse_place(request)
        on_storefront = request.POST.get('on_storefront') == 'on'
        description = (request.POST.get('description') or '').strip()

        if not name:
            return JsonResponse({"success": False, "errors": {"name": "Name is required"}}, status=400)
        if Warehouse.objects.filter(name__iexact=name).exists():
            return JsonResponse({
                "success": False,
                "errors": {"name": "A warehouse with this name already exists"},
            }, status=400)

        book, book_err = _resolve_warehouse_book(request)
        if book_err:
            return JsonResponse(
                {"success": False, "errors": {"accounting_book": book_err}},
                status=400)

        wh = Warehouse.objects.create(
            name=name,
            location=location or None,
            city=city,
            country=country,
            on_storefront=on_storefront,
            description=description or None,
            accounting_book=book,
        )
        return JsonResponse({
            "success": True,
            "warehouse_id": wh.pk,
            "name": wh.name,
            "redirect_url": reverse('operating:warehouse_detail', args=[wh.pk]),
        })


@method_decorator(login_required, name='dispatch')
class WarehouseEdit(View):
    template_name = "operating/warehouse_form.html"

    def get(self, request, pk):
        warehouse = get_object_or_404(Warehouse, pk=pk)
        return render(request, self.template_name, _combined_form_ctx(warehouse, request=request))

    def post(self, request, pk):
        warehouse = get_object_or_404(Warehouse, pk=pk)
        name = (request.POST.get('name') or '').strip()
        location = (request.POST.get('location') or '').strip()
        city, country = _warehouse_place(request)
        on_storefront = request.POST.get('on_storefront') == 'on'
        description = (request.POST.get('description') or '').strip()

        if not name:
            messages.error(request, "Name is required")
            return render(request, self.template_name, _combined_form_ctx(warehouse, request=request))

        # Allow same name as own, but block conflict with others
        if Warehouse.objects.filter(name__iexact=name).exclude(pk=warehouse.pk).exists():
            messages.error(request, "Another warehouse with this name already exists")
            return render(request, self.template_name, _combined_form_ctx(warehouse, request=request))

        kind, sources, kind_err = _parse_combined_fields(request, warehouse=warehouse)
        if kind_err:
            messages.error(request, kind_err)
            return render(request, self.template_name, _combined_form_ctx(warehouse, request=request))
        # A normal warehouse that already HOLDS stock can't become a
        # virtual one — its own products would silently disappear from view.
        if kind == 'combined' and warehouse.kind == 'normal' and warehouse.products.exists():
            messages.error(request, _gettext("A warehouse that holds products can't be turned into a combined warehouse."))
            return render(request, self.template_name, _combined_form_ctx(warehouse, request=request))

        warehouse.name = name
        warehouse.location = location or None
        warehouse.city = city
        warehouse.country = country
        switched = warehouse.on_storefront != on_storefront
        warehouse.on_storefront = on_storefront
        warehouse.ships_to, warehouse.ships_to_countries, warehouse.ships_best_to = \
            _warehouse_reach(request)
        warehouse.description = description or None
        warehouse.kind = kind

        book, book_err = _resolve_warehouse_book(request, kind)
        if book_err:
            messages.error(request, book_err)
            return render(request, self.template_name, _combined_form_ctx(warehouse, request=request))
        warehouse.accounting_book = book

        warehouse.save()
        warehouse.combined_sources.set(sources if kind == 'combined' else [])
        if switched:
            # Its stock now counts on the storefront, or stops counting:
            # groups that show what is in stock follow at once.
            from marketing import storefront_visibility
            storefront_visibility.apply_after_commit(
                warehouse.products.values_list("catalog_variant__product_id", flat=True))
        messages.success(request, f"Warehouse '{warehouse.name}' updated")
        return redirect(reverse('operating:warehouse_detail', args=[warehouse.pk]))


from django.utils.translation import gettext_lazy as _lz
# The sort options offered on the warehouse product list. Kept simple:
# stock value, alphabetical by name, by stock item (roll) quantity, and
# most-recently-updated. Stock value (quantity × unit cost) is the default:
# what the warehouse holds the most money in comes first.
DEFAULT_SORT = 'value_desc'
SORT_OPTIONS = {
    'value_desc': ('-stock_value', _lz('Most value')),
    'name_asc':   ('name', _lz('A → Z')),
    'name_desc':  ('-name', _lz('Z → A')),
    'qty_desc':   ('-quantity', _lz('Stock item quantity')),
    'price_desc': ('-avg_cost', _lz('Most expensive')),
    'price_asc':  ('avg_cost', _lz('Cheapest')),
    'recent':     ('-updated_at', _lz('Recently updated')),
}


PAGE_SIZE = 50


def _warehouse_base_expr():
    """Group key for the warehouse list = the MAIN product.

    Linked rows use the real catalog Product title. Unlinked rows fall
    back to the SAME rule the catalog uses (see ``derive_catalog``):

      * SKU has a dot  → the part BEFORE the first dot is the main product
        (``K24892İ.G157`` → ``K24892İ``, ``K24620.G33`` → ``K24620``).
        This is why GREK TUL / GREK TÜL / GREK TUL FIXE must NOT merge —
        their SKU bases (K24620 / K24892İ / K24892) differ.
      * SKU has no dot → the name's first word (``MT-3016 GÜMÜŞ`` → ``MT-3016``).

    The two branches agree with the catalog titles, so a linked roll and
    an unlinked sibling of the same product still land in one group.
    """
    from django.db.models import Func, Value, CharField, Case, When, Q, F
    from django.db.models.functions import Coalesce

    class _SplitPart(Func):
        function = "split_part"
        output_field = CharField()

    return Coalesce(
        F("catalog_variant__product__title"),
        Case(
            When(Q(sku__contains="."), then=_SplitPart("sku", Value("."), Value(1))),
            default=_SplitPart("name", Value(" "), Value(1)),
            output_field=CharField(),
        ),
        output_field=CharField(),
    )


def _tr_ci_variants(term):
    """Cased variants of a search term for case-insensitive matching that
    also covers Turkish dotted/dotless I (İ/ı), which ILIKE does NOT fold
    reliably across DB locales. Returns a de-duplicated list to OR
    together with __icontains. Standard letters (ü/Ü, ş/Ş, ç/Ç, ö/Ö, ğ/Ğ)
    already fold under Unicode ILIKE — only the I-family needs help."""
    term = (term or "").strip()
    if not term:
        return []

    def tr_upper(s):
        # Turkish upper: i→İ, ı→I (do these first, then upper the rest).
        return s.replace("ı", "I").replace("i", "İ").upper()

    def tr_lower(s):
        # Turkish lower: I→ı, İ→i (do these first, then lower the rest).
        return s.replace("I", "ı").replace("İ", "i").lower()

    seen, out = set(), []
    for v in (term, term.lower(), term.upper(), tr_lower(term), tr_upper(term)):
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


WAREHOUSE_SEARCH_MODES = ("text", "barcode")


def warehouse_search_mode(request):
    """The search box's mode, chosen in the UI. Anything unrecognised (or
    absent) falls back to the default text search."""
    mode = (request.GET.get("search_by") or "").strip().lower()
    return mode if mode in WAREHOUSE_SEARCH_MODES else "text"


def warehouse_search_q(search, scope_ids, search_by="text"):
    """Build the WarehouseProduct filter behind the warehouse list's search
    box, shared by the page and its Excel export so both narrow the same way.

    The DEFAULT mode matches what a person actually reads on the row: the
    product name, its SKU, and the linked catalog variant's SKU. Barcodes are
    long digit strings that a typed name or SKU fragment hits by accident, so
    they moved into their own mode the user picks in the UI.

    Roll (stock item) barcodes are matched with a SUBQUERY rather than a join — a
    join would multiply the grouped view's Sum() aggregates."""
    from functools import reduce
    import operator
    variants = _tr_ci_variants(search)
    if not variants:
        return Q()

    def _field_q(field):
        return reduce(operator.or_,
                      (Q(**{f"{field}__icontains": v}) for v in variants))

    if search_by == "barcode":
        roll_match = (WarehouseProductItem.objects
                      .filter(product__warehouse_id__in=scope_ids)
                      .filter(_field_q("barcode"))
                      .values("product_id"))
        return (_field_q("barcode")
                | _field_q("catalog_variant__variant_barcode")
                | Q(id__in=roll_match))

    return (_field_q("name") | _field_q("sku")
            | _field_q("catalog_variant__variant_sku"))


@method_decorator(login_required, name='dispatch')
class WarehouseDetail(View):
    template_name = "operating/warehouse_detail.html"

    def get(self, request, pk):
        warehouse = get_object_or_404(Warehouse, pk=pk)
        search = (request.GET.get('search') or '').strip()
        # Name/SKU by default; barcode matching is its own mode (see
        # warehouse_search_q) the user turns on from the toolbar.
        search_by = warehouse_search_mode(request)
        sort = (request.GET.get('sort') or DEFAULT_SORT).strip()
        page_num = request.GET.get('page', '1')
        # Hide zero-quantity WPs by default (empty variants clutter the list
        # after transfers/sales). Opt in via the "show empty" checkbox.
        show_empty = (request.GET.get('show_empty') or '').strip() in ('1', 'true', 'on')
        # "Only reserved" — narrow the list to stock held against an order.
        reserved_only = (request.GET.get('reserved_only') or '').strip() in ('1', 'true', 'on')

        from django.db.models import Q

        base_expr = _warehouse_base_expr()

        # A combined (ortak) warehouse browses its MEMBERS' stock — every
        # read below filters on scope_ids instead of warehouse=self.
        scope_ids = warehouse.scope_ids()

        base_qs = (WarehouseProduct.objects
                   .filter(warehouse_id__in=scope_ids)
                   .select_related('warehouse__accounting_book__base_currency'))
        if not show_empty:
            base_qs = base_qs.exclude(quantity=0)
        if search:
            base_qs = base_qs.filter(
                warehouse_search_q(search, scope_ids, search_by))

        # Keep only products holding at least one ACTIVE (packed-but-not-
        # shipped) reservation. Same consumed=False definition the reserved
        # meters column uses, so the filter and the number always agree.
        # Applied to base_qs — the flat and grouped modes both build on it.
        if reserved_only:
            from .models import OrderStockReservation
            base_qs = base_qs.filter(
                id__in=(OrderStockReservation.objects
                        .filter(consumed=False)
                        .values("warehouse_product_id"))
            )

        # Two list modes: 'variants' (FLAT — every variant/roll-carrier on
        # its own row, the DEFAULT) and 'grouped' (main products, expandable).
        view_mode = (request.GET.get('view') or 'variants').strip()
        if view_mode not in ('grouped', 'variants'):
            view_mode = 'variants'

        groups_render = []
        variants_render = []

        if view_mode == 'variants':
            # ── FLAT: list EVERY variant (WarehouseProduct) individually. ──
            # The variant's values print under each name, worded for the
            # reader (see the row template) — fetched with the page.
            flat = (WarehouseProduct.with_stock_costs(base_qs)
                    .select_related('catalog_variant__product__category')
                    .prefetch_related('catalog_variant__product_variant_attribute_values__product_variant_attribute',
                                      variant_photos_prefetch())
                    .annotate(base=base_expr,
                              roll_count=stock_item_count_subquery(),
                              line_usd=F('stock_value'),
                              reserved=reserved_meters_subquery(),
                              away=away_quantity_subquery()))
            # A → Z by product NAME, stock item quantity, unit price, or recent.
            _flat_sort = {
                "name_asc": "name", "name_desc": "-name",
                "qty_desc": "-quantity", "qty_asc": "quantity",
                "recent": "-updated_at",
            }
            # Price sorts use the normalized USD unit cost with NULLs last
            # so uncosted products never stock item the "most expensive" list.
            # A sold-out SKU sorts by its last cost, the figure its row shows.
            if sort in ("price_desc", "price_asc"):
                flat = flat.annotate(_price=Coalesce("avg_cost", "last_cost"))
            if sort == "value_desc":
                flat = flat.order_by(F("stock_value").desc(nulls_last=True), "name", "id")
            elif sort == "price_desc":
                flat = flat.order_by(F("_price").desc(nulls_last=True), "name", "id")
            elif sort == "price_asc":
                flat = flat.order_by(F("_price").asc(nulls_last=True), "name", "id")
            else:
                flat = flat.order_by(_flat_sort.get(sort, "name"), "sku", "id")
            # A combined (ortak) page lists one row per SKU, not one per
            # member holding it, so it paginates the SKUs and fetches the
            # members' rows for the page it shows.
            paginator = Paginator(
                _same_sku_keys(base_qs, sort, _to_base_rate(scope_ids))
                if warehouse.is_combined else flat,
                PAGE_SIZE)
            try:
                page = paginator.page(int(page_num))
            except (PageNotAnInteger, ValueError):
                page = paginator.page(1)
            except EmptyPage:
                page = paginator.page(paginator.num_pages or 1)
            if warehouse.is_combined:
                keys = [k["mkey"] for k in page.object_list]
                variants_render = _merge_same_sku(
                    flat.annotate(mkey=_same_sku_key()).filter(mkey__in=keys),
                    order=keys)
            else:
                variants_render = list(page.object_list)
        else:
            # ── Group in SQL by main product (base name). One row per group →
            #    cheap to paginate even with thousands of variants. Each group
            #    expands to its variants (stock / SKU / stock_items=stock items/coupons). ──
            from django.db.models import Avg, Case, Max, When
            _tv, _tm = WarehouseProduct._stock_cost_exprs()
            _dec = DecimalField(max_digits=20, decimal_places=4)
            # A combined page can hold one product in a lira member and a
            # dollar member. Its group is still one row, so its value and
            # unit cost are said in the base currency (approximate, at
            # today's rate, see _to_base_rate) rather than adding lira to
            # dollars; the money sorts compare those. Expanding the group
            # shows each variant in its own book's currency. A plain
            # warehouse has one currency and prints its figures exactly.
            codes = _scope_currency_codes(scope_ids)
            mixed = len(codes) > 1
            rate = _to_base_rate(scope_ids, codes)
            grouped = (base_qs.annotate(base=base_expr,
                                        stock_value=_tv, stock_quantity=_tm,
                                        last_cost=WarehouseProduct._last_cost_expr())
                       .values("base").annotate(
                variant_count=Count("id"),
                linked=Count("catalog_variant"),
                # The unit the group is counted in: its main product's.
                # Max() rather than a GROUP BY member only because the base
                # SKU, not the product, is what groups here; rows under one
                # base share a product and so a unit.
                unit=Max("catalog_variant__product__unit"),
                pack_type=Max("catalog_variant__product__pack_type"),
                total_qty=Coalesce(Sum("quantity"), Decimal("0"),
                                   output_field=DecimalField(max_digits=18, decimal_places=2)),
                total_usd=Coalesce(Sum("stock_value"), Decimal("0"),
                                   output_field=DecimalField(max_digits=20, decimal_places=4)),
                updated=Max("updated_at"),
                # Weighted across the group's quantity, not
                # Avg("cost_usd") — a plain mean let a 5 m remnant count
                # for as much as a 400 m bolt, and averaged a
                # last-purchase price at that.
                total_quantity=Sum("stock_quantity"),
                # A group with nothing on the floor shows its variants'
                # last costs instead. A plain mean — there is no quantity
                # left to weight them by.
                group_last_cost=Avg("last_cost"),
                _base_value=Sum(ExpressionWrapper(F("stock_value") * rate,
                                                 output_field=_dec)),
                _base_last=Avg(ExpressionWrapper(F("last_cost") * rate,
                                                output_field=_dec)),
            ).annotate(
                avg_cost=Case(
                    When(total_quantity__gt=0,
                         then=F("total_usd") / F("total_quantity")),
                    default=None,
                    output_field=DecimalField(max_digits=20, decimal_places=4)),
                _base_avg=Case(
                    When(total_quantity__gt=0,
                         then=F("_base_value") / F("total_quantity")),
                    default=None, output_field=_dec),
            ).annotate(_price=Coalesce("_base_avg", "_base_last")))
            _sort_map = {
                "value_desc": F("_base_value").desc(nulls_last=True),
                "name_asc": "base", "name_desc": "-base",
                "qty_desc": "-total_qty", "qty_asc": "total_qty",
                "recent": "-updated",
            }
            # Price sorts by the group's average USD unit cost, NULLs last.
            if sort == "price_desc":
                grouped = grouped.order_by(F("_price").desc(nulls_last=True), "base")
            elif sort == "price_asc":
                grouped = grouped.order_by(F("_price").asc(nulls_last=True), "base")
            else:
                grouped = grouped.order_by(_sort_map.get(sort, "base"), "base")

            # Paginate the GROUPS (main products), not the variant rows.
            paginator = Paginator(grouped, PAGE_SIZE)
            try:
                page = paginator.page(int(page_num))
            except (PageNotAnInteger, ValueError):
                page = paginator.page(1)
            except EmptyPage:
                page = paginator.page(paginator.num_pages or 1)

            # Total stock items (rolls) per group on THIS page — computed in a
            # SEPARATE query (Count only) so it doesn't multiply the Sum()s
            # above via the rolls join.
            _bases = [g["base"] for g in page.object_list]
            _roll_counts = {}
            _reserved_by_base = {}
            _locations_by_base = {}
            _product_by_base = {}
            if _bases:
                # The one catalog product each group is, for the list price
                # a sales rep sees in place of its cost (erp.roles.
                # sales_rep_price). A group whose rows name several products,
                # or none, has none, and shows no price.
                from marketing.models import Product as _CatalogProduct
                _ids_by_base = {}
                for _row in (base_qs.annotate(base=base_expr)
                             .filter(base__in=_bases, catalog_variant__isnull=False)
                             .values("base", "catalog_variant__product_id")
                             .distinct().order_by()):
                    _ids_by_base.setdefault(_row["base"], set()).add(
                        _row["catalog_variant__product_id"])
                _single = {b: next(iter(ids)) for b, ids in _ids_by_base.items() if len(ids) == 1}
                _catalog = (_CatalogProduct.objects.select_related("category")
                            .in_bulk(set(_single.values())))
                _product_by_base = {b: _catalog.get(pid) for b, pid in _single.items()}

                _rc = (base_qs.annotate(base=base_expr)
                       .filter(base__in=_bases).values("base")
                       .annotate(rc=Count("stock_items", filter=~Q(stock_items__status='consumed'))))
                _roll_counts = {r["base"]: r["rc"] for r in _rc}

                # Active reserved meters per group — computed separately
                # (product-id keyed) so it doesn't multiply the Sum()s.
                _prod_rows = (base_qs.annotate(base=base_expr)
                              .filter(base__in=_bases).values("id", "base"))
                _pid_to_base = {row["id"]: row["base"] for row in _prod_rows}
                _res_by_pid = reserved_meters_for_products(list(_pid_to_base.keys()))
                for _pid, _m in _res_by_pid.items():
                    _b = _pid_to_base.get(_pid)
                    _reserved_by_base[_b] = _reserved_by_base.get(_b, Decimal("0")) + _m

                # Which member warehouses hold this group — the Location
                # column on a combined (ortak) page. One group can straddle
                # several members, so it is a list, not a name. Its own
                # cheap DISTINCT query, for the same reason as the counts
                # above: joining it into the aggregate would multiply them.
                if warehouse.is_combined:
                    for _row in (base_qs.annotate(base=base_expr)
                                 .filter(base__in=_bases)
                                 .values("base", "warehouse__name")
                                 .distinct().order_by("warehouse__name")):
                        _locations_by_base.setdefault(
                            _row["base"], []).append(_row["warehouse__name"])

            # Only the group HEADERS render up-front — variants load lazily on
            # expand (a single base can hold thousands of variants, so rendering
            # them all would freeze the page).
            from .templatetags.operating_tags import currency_sign
            groups_render = [{
                "base": g["base"] or "",
                # The members' one currency — a combined warehouse has no
                # book of its own to take a sign from — or, across several,
                # the base currency the figures were converted to.
                "sign": currency_sign(_base_code() if mixed else next(iter(codes), "")),
                "approx": mixed,
                "title": g["base"] or "—",
                "variant_count": g["variant_count"],
                "roll_total": _roll_counts.get(g["base"], 0),
                "total_qty": g["total_qty"],
                "unit_short": units.unit_short(g.get("unit") or units.DEFAULT_UNIT),
                "item_noun": units.pack_nouns(g.get("pack_type") or units.DEFAULT_PACK)[0],
                "item_noun_plural": units.pack_nouns(g.get("pack_type") or units.DEFAULT_PACK)[1],
                "counts_packs": units.counts_packs(g.get("pack_type") or units.DEFAULT_PACK),
                "reserved_total": _reserved_by_base.get(g["base"], Decimal("0")),
                "total_usd": g["_base_value"] if mixed else g["total_usd"],
                "avg_cost_usd": g["_base_avg"] if mixed else g["avg_cost"],
                "last_cost_usd": g["_base_last"] if mixed else g["group_last_cost"],
                "product": _product_by_base.get(g["base"]),
                "locations": _locations_by_base.get(g["base"], []),
                "is_catalog": (g.get("linked") or 0) > 0,
            } for g in page.object_list]

        is_htmx = bool(request.headers.get('HX-Request'))

        ctx = {
            'warehouse': warehouse,
            # The list would bounce straight back here — no way "back".
            'list_skipped': _skips_warehouse_list(
                request.user, _listed_warehouses(request.user)),
            'groups': groups_render,      # main-product groups on this page
            'variants': variants_render,  # flat variant rows on this page (view=variants)
            'view_mode': view_mode,
            'page': page,
            'paginator': paginator,
            'search': search,
            'search_by': search_by,
            'sort': sort,
            'sort_options': [(k, v[1]) for k, v in SORT_OPTIONS.items()],
            'filtered_count': paginator.count,
            'show_empty': show_empty,
            'reserved_only': reserved_only,
            'cost_sign': _cost_sign(warehouse),
            # Full-width cells (pagination, empty states, expanded rolls)
            # span the table — which grows a Location column on a combined
            # (ortak) page, so the number cannot be hard-coded.
            'col_count': _warehouse_col_count(warehouse, request.user),
        }

        # HTMX partial refresh for search/sort/page — re-renders ONLY the
        # rows + pagination, so skip every header stat (net-worth rollups,
        # group/roll counts, suppliers, dup scan, recent movements): each
        # is its own round-trip to the DB and none of it appears in the
        # partial. This is what makes search-as-you-type feel instant.
        if is_htmx:
            if search:
                # The pagination footer shows "filtered from N total".
                ctx['product_count'] = WarehouseProduct.objects.filter(warehouse_id__in=scope_ids).count()
            return render(request, "operating/partials/warehouse_product_table_body.html", ctx)

        # Aggregate totals across the whole warehouse (independent of
        # filter) — full page load only. Net-worth mirrors the per-product
        # purchase_price fallback, computed as ONE SQL aggregate.
        all_products = WarehouseProduct.objects.filter(warehouse_id__in=scope_ids)
        counts = all_products.aggregate(
            n=Count('id'),
            qty=Coalesce(Sum('quantity'), Decimal('0'), output_field=DecimalField(max_digits=18, decimal_places=2)),
        )
        # Header counts: main products (packages), variants, and rolls (stock_items).
        group_count = (all_products.annotate(base=base_expr)
                       .values('base').distinct().count())
        roll_count = (WarehouseProductItem.objects
                      .filter(product__warehouse_id__in=scope_ids)
                      .exclude(status='consumed').count())
        total_value_usd = warehouse.total_value_usd()

        # "Son Hareketler" preview — the latest activity in THIS warehouse
        # (all products; members' products for a combined view), linking to
        # the full filterable ledger.
        recent_movements = _decorate_movements(list(
            StockMovement.objects
            .filter(product__warehouse_id__in=scope_ids)
            .select_related("product", "created_by",
                            "product__catalog_variant__product")
            .order_by("-created_at")[:6]
        ))

        ctx.update({
            'recent_movements': recent_movements,
            'total_value_usd': total_value_usd,
            'product_count': counts['n'],     # variants
            'variant_count': counts['n'],     # alias — variants
            'group_count': group_count,       # main products (packages)
            'roll_count': roll_count,         # rolls (stock_items)
            # Of those, how many are at a supplier being worked on — a
            # way to the list of them (warehouse_away).
            'away_count': (WarehouseProductItem.objects
                           .filter(product__warehouse_id__in=scope_ids,
                                   processing_line__isnull=False)
                           .exclude(status='consumed').count()),
            'is_admin': _is_admin(request.user),
            # Dup scan is a MERGE tool — merging across two real warehouses
            # from a virtual view would move stock; disabled there.
            'dup_count': 0 if warehouse.is_combined else _warehouse_dup_sku_count(warehouse),
            'total_quantity': counts['qty'],
            # The unit to print beside that total, or "" when the warehouse
            # holds more than one. Summing meters of fabric and boxes of
            # ready-made curtains into a single figure is meaningless, so a
            # mixed warehouse gets a bare number and the per-product rows
            # carry the units instead. Fabric-only warehouses, which is all
            # of them until Ready-made Shop, still read "12,345 m".
            'total_unit_short': _warehouse_unit_short(scope_ids),
            **_warehouse_item_words(scope_ids),
            'owning_book': warehouse.owning_book,
            'can_transfer_out': _can_transfer_out(request, warehouse),
            'combined_members': (list(warehouse.combined_sources.order_by('name'))
                                 if warehouse.is_combined else []),
        })
        return render(request, self.template_name, ctx)


def _same_sku_key():
    """What a combined (ortak) page merges rows on: the SKU, within one
    currency. Two members holding the same SKU show as one row; a row with
    no SKU stays its own, since a blank SKU says nothing about what it is.
    The currency is in the key because the row adds up its members' cost,
    and dollars and lira do not add.
    """
    from django.db.models import Case, CharField, Value, When
    from django.db.models.functions import Cast, Concat
    return Case(
        When(Q(sku__isnull=True) | Q(sku=""),
             then=Concat(Value("#"), Cast("id", CharField()))),
        default=Concat(
            "sku", Value("|"),
            Cast("warehouse__accounting_book__base_currency_id", CharField())),
        output_field=CharField())


def _scope_currency_codes(scope_ids):
    """The currencies the warehouses in scope cost their stock in: each
    owning book's base currency code. More than one only on a combined
    (ortak) page whose members sit in books of different currencies."""
    return {c.upper() for c in (Warehouse.objects.filter(id__in=scope_ids)
                                .values_list("accounting_book__base_currency__code",
                                             flat=True)) if c}


def _base_code():
    """The ERP's base currency code: what a figure spanning books of
    different currencies is said in."""
    return (getattr(_dj_settings, "BASE_CURRENCY_CODE", "USD") or "USD").upper()


def _to_base_rate(scope_ids, codes=None):
    """What one unit of each row's own currency is worth in the base
    currency, as a per-row expression — for a list whose rows are costed
    in different currencies.

    A combined (ortak) page can hold a lira member and a dollar member, and
    ₺10,000 is not more than $500. Sorting on the bare figures put it first,
    and a group adding the two printed a sum of neither.

    One currency across the scope (every plain warehouse) needs no rate and
    gets a plain 1. The rate is today's, or the newest the books hold when
    no source answers; a currency with neither is left unconverted rather
    than given a made-up rate.
    """
    from django.db.models import Case, Value, When
    from accounting.services import last_known_rate

    _rate = DecimalField(max_digits=20, decimal_places=8)
    one = Value(Decimal("1"), output_field=_rate)
    if len(scope_ids) < 2:
        return one
    if codes is None:
        codes = _scope_currency_codes(scope_ids)
    if len(codes) < 2:
        return one
    base = _base_code()
    whens = []
    for code in sorted(codes - {base}):
        rate = last_known_rate(code, base)
        if rate:
            whens.append(When(warehouse__accounting_book__base_currency__code__iexact=code,
                              then=Value(rate, output_field=_rate)))
    return Case(*whens, default=one, output_field=_rate)


def _same_sku_keys(base_qs, sort, rate):
    """One row per merge key, ordered the way the flat list is sorted —
    what the combined page paginates. The cost sums are only worked out
    for a price or value sort: over every product of every member they are
    the expensive part, and no other sort reads them. They are compared in
    the base currency (`rate`, from _to_base_rate), as members may cost in
    different currencies."""
    from django.db.models import Case, Max, Min, When
    _dec = DecimalField(max_digits=20, decimal_places=4)
    keys = base_qs.annotate(mkey=_same_sku_key()).values("mkey")
    if sort == "value_desc":
        value, _meters = WarehouseProduct._stock_cost_exprs()
        keys = (base_qs.annotate(mkey=_same_sku_key(),
                                 _v=ExpressionWrapper(value * rate, output_field=_dec))
                .values("mkey").annotate(_value=Sum("_v")))
        return keys.order_by(F("_value").desc(nulls_last=True), "mkey")
    if sort in ("price_desc", "price_asc"):
        value, meters = WarehouseProduct._stock_cost_exprs()
        keys = (base_qs.annotate(mkey=_same_sku_key(),
                                 _v=ExpressionWrapper(value * rate, output_field=_dec),
                                 _m=meters,
                                 _l=ExpressionWrapper(
                                     WarehouseProduct._last_cost_expr() * rate,
                                     output_field=_dec))
                .values("mkey")
                .annotate(_value=Sum("_v"), _meters=Sum("_m"), _last=Max("_l"))
                .annotate(_price=Coalesce(
                    Case(When(_meters__gt=0, then=F("_value") / F("_meters")),
                         default=None, output_field=_dec),
                    "_last")))
        price = F("_price").desc(nulls_last=True) if sort == "price_desc" \
            else F("_price").asc(nulls_last=True)
        return keys.order_by(price, "mkey")
    keys = keys.annotate(_name=Min("name"), _qty=Sum("quantity"),
                         _updated=Max("updated_at"))
    order = {"name_asc": "_name", "name_desc": "-_name", "qty_desc": "-_qty",
             "qty_asc": "_qty", "recent": "-_updated"}.get(sort, "_name")
    return keys.order_by(order, "mkey")


class _SameSku:
    """One SKU on a combined (ortak) page, however many members hold it.

    Reads like a WarehouseProduct to the row templates — anything it does
    not total is the lead row's, the member holding the most — so the
    templates only need to know `is_merged` for what differs: no single
    product page to link to, a location per member, and the other names
    the members give it.
    """

    def __init__(self, rows):
        self.members = sorted(rows, key=lambda r: (-(r.quantity or 0), r.warehouse.name))
        self._lead = self.members[0]
        zero = Decimal("0")
        self.quantity = sum((r.quantity or zero for r in self.members), zero)
        self.roll_count = sum(r.roll_count or 0 for r in self.members)
        self.reserved = sum((r.reserved or zero for r in self.members), zero)
        self.away = sum((getattr(r, "away", None) or zero for r in self.members), zero)
        value = sum((r.stock_value or zero for r in self.members), zero)
        meters = sum((r.stock_quantity or zero for r in self.members), zero)
        self.stock_value = self.line_usd = value or None
        self.stock_quantity = meters
        self.avg_cost = value / meters if meters else None
        lasts = [r.last_cost for r in self.members if r.last_cost is not None]
        self.last_cost = max(lasts) if lasts else None
        self.other_names = list(dict.fromkeys(
            r.name for r in self.members if r.name != self._lead.name))
        self.member_ids = ",".join(str(r.pk) for r in self.members)

    @property
    def is_merged(self):
        return len(self.members) > 1

    def __getattr__(self, name):
        if name.startswith("__") or name == "_lead":
            raise AttributeError(name)
        return getattr(self._lead, name)


def _merge_same_sku(rows, order=None):
    """Fold rows annotated with `mkey` into one _SameSku per key — in
    `order` when given (the page's keys), else in the order rows came."""
    by_key = {}
    for r in rows:
        by_key.setdefault(r.mkey, []).append(r)
    return [_SameSku(by_key[k]) for k in (order if order is not None else by_key)
            if k in by_key]


def _warehouse_sole_unit(scope_ids):
    """The one unit a warehouse counts in, or None when it holds several.

    Reads the DISTINCT units actually present rather than assuming, so a
    warehouse that starts as fabric and later takes a pallet of curtains
    stops calling itself meters the moment that happens.
    """
    # A row not yet linked to a product counts as the default unit, the
    # same answer WarehouseProduct.unit gives for it.
    found = {u or WarehouseProduct.UNIT_CHOICES[0][0] for u in
             WarehouseProduct.objects
             .filter(warehouse_id__in=scope_ids)
             .values_list("catalog_variant__product__unit", flat=True).distinct()}
    return found.pop() if len(found) == 1 else None


def _warehouse_unit_short(scope_ids):
    """Short unit for the header total, or "" if the warehouse is mixed."""
    unit = _warehouse_sole_unit(scope_ids)
    if unit is None:
        return ""
    return str(WarehouseProduct.UNIT_SHORT.get(unit, unit))


def _warehouse_sole_pack(scope_ids):
    """The one way a warehouse's stock is packed, or None if it varies."""
    packs = {p or WarehouseProduct.PACK_CHOICES[0][0] for p in
             WarehouseProduct.objects
             .filter(warehouse_id__in=scope_ids)
             .values_list("catalog_variant__product__pack_type", flat=True).distinct()}
    return packs.pop() if len(packs) == 1 else None


def _warehouse_item_words(scope_ids):
    """What to call ONE stock item on this warehouse's header, and which
    icon to draw beside it.

    A warehouse holding only fabric counts rolls; the Ready-made Shop
    counts boxes. A warehouse holding both cannot say either, so it falls
    back to the neutral word rather than calling a box a roll — which is
    what every warehouse page did before the shelves stopped being
    fabric-only.
    """
    from django.utils.translation import gettext as _t
    pack = _warehouse_sole_pack(scope_ids)
    singular, plural = WarehouseProduct.PACK_NOUN.get(
        pack, (_t("item"), _t("items")))
    return {
        "item_noun": str(singular),
        "item_noun_plural": str(plural),
        "item_icon": WarehouseProduct.PACK_ICON.get(pack, "fa-layer-group"),
        # A warehouse of loose stock only has no containers to total.
        "counts_packs": units.counts_packs(pack),
    }


@login_required
def warehouse_group_variants(request, pk):
    """Lazy-load the variant rows for ONE main-product group (base name).

    Returned as raw <tr> rows injected into the group's <tbody> when the
    user expands it — keeps the initial page light even when a base holds
    thousands of variants.
    """
    from django.db.models import Count, F
    warehouse = get_object_or_404(Warehouse, pk=pk)
    base = request.GET.get("base", "")

    base_expr = _warehouse_base_expr()
    CAP = 400
    qs = (WarehouseProduct.with_stock_costs(
              WarehouseProduct.objects.filter(warehouse_id__in=warehouse.scope_ids()))
          .select_related("catalog_variant__product__category",
                          "warehouse__accounting_book__base_currency")
          .prefetch_related("catalog_variant__product_variant_attribute_values__product_variant_attribute",
                            variant_photos_prefetch())
          .annotate(base=base_expr,
                    roll_count=stock_item_count_subquery(),
                    line_usd=F("stock_value"),
                    reserved=reserved_meters_subquery(),
                    away=away_quantity_subquery())
          .filter(base=base).order_by("name", "id"))
    total = qs.count()
    if warehouse.is_combined:
        # Same SKU in two members → one row, as on the flat list.
        variants = _merge_same_sku(qs.annotate(mkey=_same_sku_key())[:CAP])
    else:
        variants = list(qs[:CAP])
    return render(request, "operating/partials/warehouse_group_variant_rows.html", {
        "warehouse": warehouse,
        "variants": variants,
        "truncated": total > CAP,
        "shown": len(variants),
        "total": total,
        "base": base,
        "col_count": _warehouse_col_count(warehouse, request.user),
    })


@login_required
def warehouse_roll_photo(request, warehouse_pk, roll_pk):
    """Show the label photo taken when this roll was scanned.

    The photos were captured "for audit" from the start, but nothing ever
    displayed one, so nobody noticed when the container's disk stopped
    keeping them. This is the missing half.

    One address for both storage eras: a CDN-hosted photo redirects (Bunny
    serves it far better than we can), a locally-stored one streams from
    disk. A path whose file is gone answers 410 rather than 500 — the row
    genuinely did have a photo once, and saying so is more useful than a
    stack trace.
    """
    import os
    from django.http import FileResponse, Http404, HttpResponse

    warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
    roll = get_object_or_404(
        WarehouseProductItem,
        pk=roll_pk, product__warehouse_id__in=warehouse.scope_ids(),
    )
    if roll.image_url:
        return redirect(roll.image_url)
    if not roll.source_image:
        raise Http404("This roll has no label photo.")

    path = os.path.join(str(_dj_settings.MEDIA_ROOT),
                        roll.source_image.name.replace("/", os.sep))
    if not os.path.exists(path):
        return HttpResponse(
            "The label photo for this roll is no longer stored. It was "
            "written to the server's local disk, which does not survive a "
            "deploy; photos taken from now on go to the CDN instead.",
            status=410, content_type="text/plain; charset=utf-8",
        )
    return FileResponse(open(path, "rb"), content_type="image/jpeg")


def _warehouse_col_count(warehouse, user):
    """Columns in the warehouse product table — 6 (photo first), plus the Location
    column a combined (ortak) warehouse adds to say which member holds
    each row, less the cost Total column a sales rep is not shown.
    Full-width cells span this."""
    from erp.roles import is_sales_rep

    count = 7 if warehouse.is_combined else 6
    if is_sales_rep(user):
        count -= 1
    return count


def _cost_sign(warehouse):
    """The currency sign stock in this warehouse is costed in.

    unit_cost_base is held in the base currency of the book that owns
    the warehouse, so that book decides the sign. A book with no base
    currency set yields "" — the amount then prints bare rather than
    wearing somebody else's currency.
    """
    from .templatetags.operating_tags import book_sign

    return book_sign(warehouse)


@login_required
def warehouse_away(request):
    """Everything of ours away at a supplier being worked on
    (accounting.processing), on the shelves this person may read — one
    section per supplier, each item with the purchase it went on and how
    long it has been gone. `?warehouse=` narrows it to one warehouse (a
    combined one: its members)."""
    from django.utils import timezone
    from erp.roles import is_sales_rep

    warehouses = _listed_warehouses(request.user)
    scope = set()
    for w in warehouses:
        scope.update(w.scope_ids())
    chosen = None
    raw = (request.GET.get("warehouse") or "").strip()
    if raw.isdigit():
        chosen = next((w for w in warehouses if w.pk == int(raw)), None)
        if chosen is None:
            raise Http404("No such warehouse.")
        scope = set(chosen.scope_ids())

    items = list(WarehouseProductItem.objects
                 .filter(product__warehouse_id__in=scope, processing_line__isnull=False)
                 .exclude(status="consumed")
                 .select_related("product__warehouse", "product__catalog_variant__product",
                                 "processing_line__invoice__current_account")
                 .order_by("processing_line__invoice__current_account__name",
                           "processing_line__invoice_id", "id"))
    today = timezone.localdate()
    sections = {}
    for item in items:
        line = item.processing_line
        invoice = line.invoice
        account = invoice.current_account
        key = account.pk if account else 0
        sec = sections.setdefault(key, {"account": account, "purchases": {}, "count": 0,
                                        "totals": {}})
        sec["count"] += 1
        left = item.quantity_remaining if item.quantity_remaining is not None else item.quantity
        unit = item.product.unit_short
        sec["totals"][unit] = sec["totals"].get(unit, Decimal("0")) + (left or 0)
        item.left = left
        item.days_away = (today - timezone.localdate(line.created_at)).days
        sec["purchases"].setdefault(invoice.pk, {"invoice": invoice, "items": []})["items"].append(item)
    for sec in sections.values():
        sec["purchases"] = list(sec["purchases"].values())
        sec["totals"] = sorted(sec["totals"].items())
    return render(request, "operating/warehouse_away.html", {
        "sections": list(sections.values()),
        "total": len(items),
        "warehouses": [w for w in warehouses],
        "chosen": chosen,
        "is_sales_rep": is_sales_rep(request.user),
    })


@login_required
def warehouse_product_rolls(request, warehouse_pk, product_pk):
    """The rolls ("top" in Turkish) held by ONE product, as rows injected
    under its line when that line is expanded in the warehouse list.

    Lazy, like the grouped view's variant rows: a single product can hold
    hundreds of rolls and a page lists dozens of products, so rendering them
    all up front would make the list crawl.
    """
    warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
    # A combined (ortak) warehouse expands rows belonging to its MEMBERS.
    product = get_object_or_404(WarehouseProduct, pk=product_pk,
                                warehouse_id__in=warehouse.scope_ids())
    return _render_roll_rows(request, warehouse, [product])


@login_required
def warehouse_merged_rolls(request, warehouse_pk):
    """The rolls of one SKU that several members of a combined (ortak)
    warehouse hold, as the same injected row — split per member, each with
    its own way to that member's product page. `?ids=` names the rows the
    merged line stands for (_SameSku.member_ids)."""
    warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
    ids = [int(x) for x in (request.GET.get("ids") or "").split(",")
           if x.strip().isdigit()]
    products = sorted(
        WarehouseProduct.objects.filter(pk__in=ids, warehouse_id__in=warehouse.scope_ids())
        .select_related("warehouse__accounting_book__base_currency"),
        key=lambda p: (-(p.quantity or 0), p.warehouse.name))
    if not products:
        raise Http404("No such stock in this warehouse.")
    return _render_roll_rows(request, warehouse, products)


def _render_roll_rows(request, warehouse, products):
    return render(request, "operating/partials/warehouse_product_roll_rows.html", {
        "warehouse": warehouse,
        "sections": [_roll_section(p) for p in products],
        # A heading per member only when there is more than one to tell apart.
        "per_member": len(products) > 1,
        "col_count": _warehouse_col_count(warehouse, request.user),
    })


def _roll_section(product):
    """One product's rolls for the injected row: the newest CAP of them,
    each carrying the orders it is reserved for."""
    from decimal import Decimal as _Dec
    from .models import OrderStockReservation

    CAP = 200
    # Consumed rolls are gone from the floor — the row's roll count and the
    # product page's list both leave them out, so this agrees with both.
    qs = (product.stock_items.exclude(status="consumed")
          .select_related("scanned_by", "processing_line__invoice")
          .order_by("-scanned_at"))
    # One row past the cap tells us whether there are more WITHOUT a second
    # COUNT query — almost every product is well under it, and this endpoint
    # fires on every row a user opens.
    rolls = list(qs[:CAP + 1])
    truncated = len(rolls) > CAP
    if truncated:
        rolls = rolls[:CAP]
        total = qs.count()
    else:
        total = len(rolls)

    # Active (packed-but-not-shipped) reservations per roll, with the order
    # holding each — the same decoration the product detail page applies, so
    # "Reserved: 40 m" traces to an order here too instead of dead-ending.
    reserved_by_roll, reservations_by_roll = {}, {}
    if rolls:
        for resv in (OrderStockReservation.objects
                     .filter(stock_item_id__in=[r.id for r in rolls], consumed=False)
                     .select_related("order")
                     .order_by("-created_at")):
            reserved_by_roll[resv.stock_item_id] = (reserved_by_roll.get(resv.stock_item_id, _Dec("0"))
                                              + (resv.quantity or _Dec("0")))
            reservations_by_roll.setdefault(resv.stock_item_id, []).append(resv)
    for r in rolls:
        r.reserved_m = reserved_by_roll.get(r.id, _Dec("0"))
        r.reservation_list = reservations_by_roll.get(r.id, [])

    return {
        "product": product,
        "cost_sign": _cost_sign(product.warehouse),
        "rolls": rolls,
        "shown": len(rolls),
        "total": total,
        "truncated": truncated,
    }


@login_required
def warehouse_barcode_lookup(request, pk):
    """Barcode-only LOOKUP (separate from scanning to ADD). Given a scanned
    barcode, says whether that stock item/product is already in this warehouse.

    Match precedence — a ROLL barcode identifies one specific physical
    stock item, so roll matches (in ANY warehouse) always outrank the product-
    level barcode/SKU fallback. Previously the current warehouse's
    product fallback fired before the cross-warehouse roll check, so
    scanning a stock item that physically lives in warehouse B while standing
    in warehouse A wrongly reported "already in this warehouse" whenever
    the same PRODUCT also existed in A — hiding the "move it here" flow.
      1. roll with this barcode in THIS warehouse   → found (roll)
      2. roll with this barcode in ANOTHER warehouse → found_elsewhere + move
      3. product in THIS warehouse by product barcode / SKU → found
      4. nothing → not found"""
    warehouse = get_object_or_404(Warehouse, pk=pk)
    code = (request.GET.get("barcode") or "").strip()
    if not code:
        return JsonResponse({"found": False, "error": "No barcode"}, status=400)
    # A combined (ortak) warehouse counts a roll as "here" when it sits in
    # ANY of its member warehouses.
    return JsonResponse(_barcode_lookup_result(warehouse, warehouse.scope_ids(), code))


# The most codes one list lookup answers. A pasted list longer than this is
# refused whole rather than half-answered.
BARCODE_LIST_MAX = 300


@login_required
def warehouse_barcode_lookup_list(request, pk):
    """The same lookup for a list of codes at once — a pasted column of
    barcodes, or a shelf swept with the camera. POST {"barcodes": [...]};
    answers {"results": [...]}, one per distinct code in the order given,
    each exactly what the single lookup answers for that code."""
    if request.method != "POST":
        return JsonResponse({"error": "POST only"}, status=405)
    warehouse = get_object_or_404(Warehouse, pk=pk)
    try:
        raw = json.loads(request.body or b"{}").get("barcodes") or []
    except (ValueError, AttributeError):
        return JsonResponse({"error": "Bad request"}, status=400)
    if not isinstance(raw, list):
        return JsonResponse({"error": "Bad request"}, status=400)
    codes, seen = [], set()
    for c in raw:
        c = str(c or "").strip()
        if c and c.lower() not in seen:
            seen.add(c.lower())
            codes.append(c)
    if not codes:
        return JsonResponse({"error": _gettext("No barcode")}, status=400)
    if len(codes) > BARCODE_LIST_MAX:
        return JsonResponse({"error": _gettext("At most %(n)s barcodes at a time.")
                             % {"n": BARCODE_LIST_MAX}}, status=400)
    scope_ids = warehouse.scope_ids()
    return JsonResponse({"results": [_barcode_lookup_result(warehouse, scope_ids, c)
                                     for c in codes]})


def _barcode_lookup_result(warehouse, scope_ids, code):
    """What the lookup answers for one code, as a dict (see
    warehouse_barcode_lookup for the order matches are tried in)."""
    from django.db.models import Q
    matched = None
    product = None
    roll = (WarehouseProductItem.objects
            .select_related("product", "product__catalog_variant__product")
            .filter(product__warehouse_id__in=scope_ids, barcode__iexact=code)
            .first())
    if roll:
        product = roll.product
        matched = "roll"
    else:
        # The barcode may be a real stock item received into a DIFFERENT
        # warehouse — that wins over any same-product fallback here, and
        # offers a one-click move so staff don't re-add it as brand-new
        # stock (a silent duplicate). No move INTO a combined warehouse —
        # it's virtual; goods must land in one of its members.
        other_roll = (WarehouseProductItem.objects
                      .select_related("product", "product__warehouse")
                      .exclude(product__warehouse_id__in=scope_ids)
                      .filter(barcode__iexact=code)
                      .first())
        if other_roll and warehouse.is_combined:
            op = other_roll.product
            return {
                "found": False,
                "found_elsewhere": True,
                "barcode": code,
                "other_warehouse": {"id": op.warehouse_id, "name": op.warehouse.name},
                "product": {
                    "id": op.pk, "sku": op.sku, "name": op.name,
                    "quantity": float(op.quantity or 0),
                },
                "roll": {
                    "id": other_roll.pk, "barcode": other_roll.barcode,
                    "quantity": float(other_roll.quantity or 0),
                    "quantity_remaining": (float(other_roll.quantity_remaining)
                                          if other_roll.quantity_remaining is not None else None),
                    "lot_number": other_roll.lot_number,
                    "status": other_roll.status,
                    "consumed": other_roll.status == "consumed",
                    "usage": _roll_usage_info(other_roll),
                    "reserved": _roll_reservation_info(other_roll),
                    "away": _roll_away_info(other_roll),
                },
            }
        if other_roll:
            op = other_roll.product
            return {
                "found": False,
                "found_elsewhere": True,
                "barcode": code,
                "other_warehouse": {"id": op.warehouse_id, "name": op.warehouse.name},
                "product": {
                    "id": op.pk, "sku": op.sku, "name": op.name,
                    "quantity": float(op.quantity or 0),
                },
                "roll": {
                    "id": other_roll.pk, "barcode": other_roll.barcode,
                    "quantity": float(other_roll.quantity or 0),
                    "quantity_remaining": (float(other_roll.quantity_remaining)
                                          if other_roll.quantity_remaining is not None else None),
                    "lot_number": other_roll.lot_number,
                    "status": other_roll.status,
                    "consumed": other_roll.status == "consumed",
                    "usage": _roll_usage_info(other_roll),
                    "reserved": _roll_reservation_info(other_roll),
                    "away": _roll_away_info(other_roll),
                },
                # No move offer for a stock item that has already been used up —
                # there is nothing physical left to carry over, and the row
                # is history of where the stock went out from.
                #
                # Nor across BOOKS. The move view refuses those (stock
                # changing owner is a purchase, not a shelf change), so
                # offering the button here would only produce an error after
                # the click. The panel still shows where the stock item is, which is
                # what the scan was asking.
                "move_url": (None if (other_roll.status == "consumed"
                                      or op.warehouse.accounting_book_id
                                      != warehouse.accounting_book_id) else
                             reverse("operating:warehouse_roll_move_here",
                                     args=[warehouse.pk, other_roll.pk])),
                "cross_book": (op.warehouse.accounting_book_id
                               != warehouse.accounting_book_id),
            }
        # No roll anywhere — fall back to a product-level barcode/SKU
        # match within THIS warehouse (members, for a combined view).
        product = (WarehouseProduct.objects
                   .select_related("catalog_variant__product")
                   .filter(warehouse_id__in=scope_ids)
                   .filter(Q(barcode__iexact=code) | Q(sku__iexact=code))
                   .first())
        matched = ("sku" if (product and (product.sku or "").lower() == code.lower())
                   else "product") if product else None

    if not product:
        return {"found": False, "barcode": code}

    main = product.catalog_variant.product if product.catalog_variant_id else None
    return {
        "found": True,
        "matched": matched,
        "barcode": code,
        "product": {
            "id": product.pk,
            "sku": product.sku,
            "name": product.name,
            "quantity": float(product.quantity or 0),
            # Live stock_items, matching what the product page lists and what the
            # Excel export counts — a used-up roll is not stock on hand.
            "rolls_count": product.stock_items.exclude(status="consumed").count(),
            # What this product is counted in and what one stock item of it
            # is called, so the scan tile can say "3 boxes · 60 pack"
            # instead of the hardcoded "3 top · 60 m" it said when every
            # shelf held fabric.
            "unit_short": product.unit_short,
            "item_noun": product.item_noun,
            "item_noun_plural": product.item_noun_plural,
            "counts_packs": product.counts_packs,
            # Always the product's OWN warehouse — from a combined view the
            # match lives in a member, and the detail route 404s otherwise.
            "detail_url": reverse("operating:warehouse_product_detail",
                                  args=[product.warehouse_id, product.pk]),
            "main_product": (main.title if main else None),
            "main_product_url": (reverse("marketing:product_detail", args=[main.pk]) if main else None),
        },
        "roll": ({
            "id": roll.pk,
            "barcode": roll.barcode,
            "quantity": float(roll.quantity or 0),
            "quantity_remaining": (float(roll.quantity_remaining) if roll.quantity_remaining is not None else None),
            "lot_number": roll.lot_number,
            "status": roll.status,
            "consumed": roll.status == "consumed",
            "usage": _roll_usage_info(roll),
            "reserved": _roll_reservation_info(roll),
            "away": _roll_away_info(roll),
        } if roll else None),
    }


@login_required
def warehouse_product_search(request, pk):
    """The existing SKUs that match what was typed, for the add-an-item
    form: an item with no purchase behind it is nearly always one more of
    something already known, and picking it is what stops a mistyped SKU
    opening a second product beside the first.

    This warehouse's own products come first. After them, SKUs the
    catalogue knows that this warehouse does not hold yet — the same cloth
    kept in another warehouse, say — marked `in_warehouse: False`; saving
    one opens its row here, linked to that catalogue variant.

    Each row carries what the product costs, which is what the new item
    will be carried at unless a price is typed for it — the form shows the
    entry that makes before anything is saved. For a SKU not held here that
    is what it costs in another warehouse of the same book, when there is
    one. A sales rep is not shown costs anywhere, so theirs come back empty."""
    from functools import reduce
    import operator

    from erp.roles import is_sales_rep
    from marketing.models import ProductVariant

    warehouse = get_object_or_404(Warehouse, pk=pk)
    q = (request.GET.get("q") or "").strip()
    if not q:
        return JsonResponse({"results": []})
    show_cost = not is_sales_rep(request.user)
    limit = 8

    def _cost(wp):
        return float(wp.cost_usd) if (show_cost and wp is not None and wp.cost_usd is not None) else None

    here = list(WarehouseProduct.objects
                .filter(warehouse=warehouse)
                .filter(warehouse_search_q(q, [warehouse.pk]))
                .select_related("catalog_variant__product")
                .order_by("sku", "name")[:limit])
    results = [{
        "id": wp.pk,
        "sku": wp.sku or "",
        "name": wp.name or "",
        "quantity": float(wp.quantity or 0),
        "unit_short": wp.unit_short,
        "cost": _cost(wp),
        "in_warehouse": True,
    } for wp in here]

    if len(results) < limit:
        held_skus = {(r["sku"] or "").lower() for r in results}
        terms = _tr_ci_variants(q)
        match = reduce(operator.or_, (
            Q(variant_sku__icontains=t) | Q(product__title__icontains=t) for t in terms))
        variants = (ProductVariant.objects
                    .filter(match)
                    .exclude(warehouse_products__warehouse=warehouse)
                    .select_related("product")
                    .order_by("variant_sku")[:limit * 2])
        for variant in variants:
            if len(results) >= limit:
                break
            if variant.variant_sku.lower() in held_skus:
                continue
            # What the warehouse calls it elsewhere, which is the name staff
            # know it by; a row in this book first, since its cost is in
            # this book's currency.
            rows = list(variant.warehouse_products.select_related("warehouse"))
            same_book = [r for r in rows
                         if r.warehouse.accounting_book_id == warehouse.accounting_book_id]
            sibling = (same_book or rows or [None])[0]
            results.append({
                "id": None,
                "sku": variant.variant_sku,
                "name": (sibling.name if sibling is not None else "") or variant.product.title or "",
                "quantity": 0.0,
                "unit_short": units.unit_short(variant.product.unit),
                "cost": _cost(same_book[0]) if same_book else None,
                "in_warehouse": False,
            })
    return JsonResponse({"results": results})


class MoveRefused(Exception):
    """A stock item that may not be moved where it was asked to go; the
    message says why, in the reader's language."""
    def __init__(self, message, cross_book=False):
        super().__init__(message)
        self.cross_book = cross_book


def _move_roll_here(roll, target_warehouse, user):
    """Move ONE physical stock item (roll) that currently belongs to a
    DIFFERENT warehouse into `target_warehouse`. Only that roll moves; any
    other rolls of the same product stay put in the source warehouse.

    Finds-or-creates a same-SKU WarehouseProduct in the target warehouse
    (mirroring the source's price/cost/catalog link when creating), re-points
    the roll at it, and logs a paired StockMovement(adjustment) on each side
    so the transfer shows up in both warehouses' history. A hold on the roll
    goes with it (_move_roll).

    Raises MoveRefused, having changed nothing, when the move is not
    allowed. Returns (source_wp, target_wp, meters); the caller recounts
    both products and runs inside its own transaction.
    """
    source_wp = roll.product
    if target_warehouse.is_combined:
        # Virtual warehouse — physical goods must land in a member.
        raise MoveRefused(_gettext("A combined warehouse is virtual — a stock item can only be moved to one of its member warehouses."))

    if source_wp.warehouse_id == target_warehouse.pk:
        raise MoveRefused(_gettext("This stock item is already in this warehouse."))

    # A used-up stock item has no meters left to carry anywhere. Its row is the
    # record of where that stock went OUT from, so moving it would relocate
    # history and credit the receiving warehouse with a transfer of nothing.
    # The scanner already withholds the offer; this is the same rule where
    # it actually binds.
    if roll.status == "consumed":
        raise MoveRefused(_gettext("This stock item is used up — there are no meters to move."))

    # Stock may not cross between BOOKS on a warehouse move. A book is a
    # business: a stocked Warehouse.accounting_book is required and PROTECTed because
    # the shelves are that business's asset, and its net worth is the sum of
    # them. Carrying a stock item from one book's depot to another's hands over an
    # asset — 857m of K24593.G07 is about $2,058 — and this view records only
    # a pair of StockMovement rows, so both balance sheets would move with
    # nothing in either ledger to say why.
    #
    # Between depots of the SAME book it is what it looks like: goods
    # changing shelves, no change of owner, and it stays allowed.
    #
    # Handing goods between the two businesses is a real transaction and
    # belongs in a stock transfer (accounting.services_stock_transfer),
    # where it gets a price, a counterparty and an entry on both sides.
    if source_wp.warehouse.accounting_book_id != target_warehouse.accounting_book_id:
        raise MoveRefused(
            _gettext("This stock item is in another book's warehouse (%(source)s → "
                     "%(target)s). Goods pass between books through a stock "
                     "transfer, made from the warehouse they are in — a move only "
                     "works between warehouses of the same book.")
            % {"source": source_wp.warehouse.name, "target": target_warehouse.name},
            cross_book=True)

    target_wp = WarehouseProduct.in_warehouse(target_warehouse, source_wp)
    if target_wp is None:
        target_wp = WarehouseProduct.objects.create(
            warehouse=target_warehouse, name=source_wp.name, sku=source_wp.sku,
            barcode=source_wp.barcode, quantity=Decimal("0"),
            # Same variant, so the same product — and with it the same
            # unit and pack; nothing to carry across.
            purchase_price=source_wp.purchase_price,
            purchase_currency=source_wp.purchase_currency,
            cost_usd=source_wp.cost_usd, cost_try=source_wp.cost_try,
            catalog_variant=source_wp.catalog_variant,
        )

    meters = _move_roll(
        roll, target_wp, user=user,
        reason_out=f"Transferred to {target_warehouse.name}",
        reason_in=f"Transferred from {source_wp.warehouse.name}",
    )
    return source_wp, target_wp, meters


@login_required
def warehouse_roll_move_here(request, pk, roll_pk):
    """Move one roll into this warehouse — the barcode lookup's "found
    elsewhere" result. See _move_roll_here."""
    from django.db import transaction

    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST required."}, status=405)

    target_warehouse = get_object_or_404(Warehouse, pk=pk)
    roll = get_object_or_404(
        WarehouseProductItem.objects.select_related("product", "product__warehouse"),
        pk=roll_pk,
    )
    user = request.user if request.user.is_authenticated else None

    try:
        with transaction.atomic():
            source_wp, target_wp, meters = _move_roll_here(roll, target_warehouse, user)
            for wp in (source_wp, target_wp):
                _recount_wp(wp)
                _resync_wp_catalog(wp)
    except MoveRefused as refused:
        body = {"success": False, "error": str(refused)}
        if refused.cross_book:
            body["cross_book"] = True
        return JsonResponse(body, status=400)

    return JsonResponse({
        "success": True,
        "product": {
            "id": target_wp.pk,
            "name": target_wp.name,
            "sku": target_wp.sku,
            "quantity": float(target_wp.quantity or 0),
            "detail_url": reverse("operating:warehouse_product_detail",
                                  args=[target_warehouse.pk, target_wp.pk]),
        },
        "roll": {
            "id": roll.pk, "barcode": roll.barcode, "quantity": float(meters),
        },
    })


@login_required
def warehouse_rolls_move_here(request, pk):
    """Move every roll the barcode list found in other warehouses into this
    one: POST {"rolls": [ids]}. All or nothing — if any one may not move
    (used up meanwhile, another book's, gone), none moves, and the answer
    names that roll. Each roll moves as warehouse_roll_move_here moves it,
    its hold included."""
    from django.db import transaction

    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST required."}, status=405)
    target_warehouse = get_object_or_404(Warehouse, pk=pk)
    try:
        ids = json.loads(request.body or b"{}").get("rolls") or []
        ids = list(dict.fromkeys(int(i) for i in ids))
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({"success": False, "error": "Bad request"}, status=400)
    if not ids:
        return JsonResponse({"success": False, "error": _gettext("No stock items to move.")}, status=400)
    if len(ids) > BARCODE_LIST_MAX:
        return JsonResponse({"success": False, "error": _gettext("At most %(n)s barcodes at a time.")
                             % {"n": BARCODE_LIST_MAX}}, status=400)
    user = request.user if request.user.is_authenticated else None

    try:
        with transaction.atomic():
            rolls = {r.pk: r for r in (WarehouseProductItem.objects
                                       .select_for_update(of=("self",))
                                       .select_related("product", "product__warehouse")
                                       .filter(pk__in=ids))}
            missing = [i for i in ids if i not in rolls]
            if missing:
                raise MoveRefused(_gettext("A stock item on the list no longer exists. Nothing was moved."))
            touched = {}
            for i in ids:
                roll = rolls[i]
                try:
                    source_wp, target_wp, _ = _move_roll_here(roll, target_warehouse, user)
                except MoveRefused as refused:
                    raise MoveRefused(
                        _gettext("%(barcode)s: %(reason)s Nothing was moved.")
                        % {"barcode": roll.barcode or roll.pk, "reason": refused},
                        cross_book=refused.cross_book)
                touched[source_wp.pk] = source_wp
                touched[target_wp.pk] = target_wp
            for wp in touched.values():
                _recount_wp(wp)
                _resync_wp_catalog(wp)
    except MoveRefused as refused:
        return JsonResponse({"success": False, "error": str(refused)}, status=400)

    return JsonResponse({"success": True, "moved": len(ids)})


def _receivable_products():
    """Catalog products stock can be received against as an EXISTING main
    product: the warehouse's own (featured=False, stock or not yet — a
    purchase for a customer creates one before its goods arrive), plus any
    storefront product the warehouse holds. MT-5019 is featured and
    stocked, and used to be unfindable from a purchase because these
    pickers only offered featured=False."""
    from django.db.models import Q
    from marketing.models import Product, ProductVariant
    held = (ProductVariant.objects.filter(warehouse_products__isnull=False)
            .values("product_id"))
    return Product.objects.filter(Q(featured=False) | Q(pk__in=held))


@login_required
def catalog_base_search(request, pk):
    """Autocomplete for the scan screen's "Catalog — main product" field.
    Returns receivable catalog products (see _receivable_products) matching the
    query so staff can attach a scanned variant to an EXISTING main product.

    The catalog Product/ProductVariant are an auto-generated MIRROR of
    warehouse data (see catalog_sync.py) — staff recognize stock by its
    WarehouseProduct name, not the catalog's title (which can drift, e.g.
    after a manual rename on one side only). So search matches either
    side — but what a row is NAMED by is the product's own SKU, which is
    the one thing that identifies it. Warehouse names describe a single
    variant, so using one as the product's name mislabels every product
    with more than one colour."""
    from django.db.models import Q
    q = (request.GET.get("q") or "").strip()
    # The purchase's account: its own code for a variant finds the product
    # too, for the buyer who only has their paper to go by.
    account_id = (request.GET.get("account") or "").strip()
    theirs = (Q(variants__supplier_items__current_account_id=int(account_id),
                variants__supplier_items__supplier_sku__icontains=q)
              if account_id.isdigit() else Q(pk__in=[]))
    results = []
    if q:
        # NOTE: variant COUNT is fetched per-product below rather than via
        # .annotate(Count("variants")) here — annotating a Count alongside
        # a filter that itself joins through "variants" (the warehouse-name
        # match) makes Django fold the WHERE into the same join, so the
        # count would reflect only the MATCHING variant(s), not the
        # product's true total. One cheap count per row, capped at 12.
        qs = (_receivable_products()
              .filter(Q(title__icontains=q) | Q(sku__icontains=q) |
                      Q(variants__warehouse_products__name__icontains=q) |
                      Q(variants__warehouse_products__sku__icontains=q) | theirs)
              .distinct().order_by("title")[:12])
        for p in qs:
            # The SKU is the product's identity, so it is what the row is
            # named by; the title rides along as context and the page only
            # shows it when it says something the SKU doesn't (894 of 920
            # warehouse-side products are titled with their own SKU).
            #
            # This used to derive the name from a linked WarehouseProduct
            # instead, on the theory that staff recognise stock by what is
            # written in the warehouse. Those names are per-VARIANT, so the
            # lowest-id row of N1464T ("PETROL+MARLETTO") ended up labelling
            # the whole product "PETROL" — and it cost one query per result
            # on every keystroke to get there.
            # Counted the same way catalog_product_variants LISTS them —
            # only variants with a real WarehouseProduct behind them. A raw
            # .variants.count() reads the catalog's leftovers too (old sync
            # slugs, test rows, variants whose warehouse row is gone), so
            # MT-3016 advertised "11 variants" and then drew 5 chips.
            results.append({"id": p.id, "title": p.title or "", "sku": p.sku or "",
                            "variants": (p.variants
                                         .filter(warehouse_products__isnull=False)
                                         .distinct().count())})
    return JsonResponse({"results": results})


@login_required
def catalog_product_variants(request, pk, product_id):
    """List the EXISTING variants of one catalog product, for the "New product"
    panel's existing-main-product picker — lets staff see what's already on
    the product BEFORE typing a variant name, instead of guessing.

    Each is labelled with its values, the words the row's fields take.

    Every variant of the product is listed, the same set the row check
    (catalog_variant_match) answers from — otherwise a row could say
    "exists" for a variant the list never showed. One with no warehouse
    row yet (an order's variant nothing has been received for) says so
    through `in_warehouse`."""
    from marketing.attributes import attribute_label, display_value
    # Scoped like catalog_base_search (see _receivable_products) so this
    # intake endpoint can't be used to read out a storefront-only product's
    # SKU/barcode/quantity by guessing its id.
    product = _receivable_products().filter(pk=product_id).first()
    if product is None:
        return JsonResponse({"results": []})
    from marketing.models import with_live_quantity
    variants = with_live_quantity(
        product.variants
        .prefetch_related("product_variant_attribute_values__product_variant_attribute")
        .order_by("variant_sku"))
    from marketing.supplier_items import suppliers_of
    variants = list(variants)
    suppliers = suppliers_of(v.id for v in variants)
    results = []
    # Every variant's values in the product's own attribute order, so the
    # list reads down alike: Color, then Width, …
    order = {name: i for i, name in enumerate(product_attribute_names(product))}
    for v in variants:
        values = sorted(v.product_variant_attribute_values.all(),
                        key=lambda x: (order.get(x.product_variant_attribute.name, len(order)), x.id))
        av = values[0] if values else None
        results.append({
            "id": v.id,
            # The values the row's fields are written in ("light gray 320").
            "label": " ".join(x.product_variant_attribute_value for x in values),
            "attribute_name": (av.product_variant_attribute.name if av else None),
            # Every value, so picking the chip fills the row's fields.
            "attributes": [{"name": x.product_variant_attribute.name,
                            "value": x.product_variant_attribute_value}
                           for x in values],
            # The same values as the reader reads them: "Width" / "320 cm".
            "shown": [{"name": attribute_label(x.product_variant_attribute.name),
                       "value": display_value(x.product_variant_attribute.name,
                                              x.product_variant_attribute_value)}
                      for x in values],
            "variant_sku": v.variant_sku,
            "variant_barcode": v.variant_barcode,
            # Live, not the stored mirror: a variant whose only roll was
            # deleted read "33.66" here long after its stock hit zero.
            "variant_quantity": float(v.live_quantity or 0),
            "in_warehouse": v.stock_tracked,
            # Who sells it and what each of them calls it — the row fills
            # in the chosen account's code and lists the others.
            "suppliers": suppliers.get(v.id, []),
        })
    # The product's own type, unit and pack, which the form states rather
    # than asks. `invoice` is the purchase being edited, whose own stock
    # doesn't stop it changing them.
    from accounting.models import Invoice
    invoice_id = request.GET.get("invoice") or ""
    invoice = (Invoice.objects.filter(pk=int(invoice_id), type="purchase").first()
               if invoice_id.isdigit() else None)
    return JsonResponse({"results": results, "product": _product_facts(product, invoice)})


def _customer_account_in_book(book_id, customer_type, customer_pk, personally=False):
    """(account, contact's company) for the customer a form picked: the
    account in `book_id` their order is raised against — the company's,
    else the contact's (the contact's own when `personally`), the choice
    get_or_create_current_account_for_order makes. The account is None
    while they have none there yet. None when the customer isn't found."""
    from accounting.models_accounts import CurrentAccount
    from crm.models import Company, Contact

    if not str(customer_pk or "").isdigit():
        return None
    contacts_company = None
    if customer_type == "company":
        contact, company = None, Company.objects.filter(pk=int(customer_pk)).first()
    else:
        contact = Contact.objects.filter(pk=int(customer_pk)).first()
        contacts_company = getattr(contact, "company", None) if contact else None
        company = None if personally else contacts_company
    if contact is None and company is None:
        return None
    accounts = (CurrentAccount.objects.filter(book_id=book_id)
                .select_related("default_currency"))
    account = (accounts.filter(company=company) if company else
               accounts.filter(contact=contact)).first()
    return account, contacts_company


def customer_open_orders(book_id, customer_type, customer_pk, personally=False):
    """The orders not yet shipped (or cancelled) on the account a new order
    for this customer would be raised against in `book_id` — what the order
    form and a purchase bought for a customer offer to add to instead of
    starting another order. Each says its status, so whoever is typing
    decides whether one already in packaging should take more."""
    from .models import Order
    from .order_purchases import _CLOSED_STATUSES
    from .split_orders import label_split_rows

    found = _customer_account_in_book(book_id, customer_type, customer_pk, personally)
    if found is None or found[0] is None:
        return []
    orders = list(Order.objects.filter(current_account=found[0])
                  .exclude(status__in=_CLOSED_STATUSES)
                  .select_related("currency", "contact", "company")
                  .prefetch_related("items", "adjustments")
                  .order_by("created_at"))
    label_split_rows(orders)
    rows = []
    for order in orders:
        symbol = (order.currency.symbol or order.currency.code) if order.currency_id else ""
        # A split order is named and summed as the one order it is on screen.
        total = getattr(order, "combined_total", None)
        if total is None:
            total = order.total_value()
        rows.append({
            "pk": order.pk,
            "number": getattr(order, "combined_number", None) or order.order_number or str(order.pk),
            "status": order.status,
            "status_label": str(order.get_status_display()),
            "date": order.order_date.strftime("%d.%m.%Y") if order.order_date else "",
            "lines": len(order.items.all()),
            "total": f"{symbol}{total:,.2f}",
            "customer": str(order.get_client() or ""),
            "url": reverse("operating:order_detail", args=[order.pk]),
            "edit_url": reverse("operating:edit_order", args=[order.pk]),
        })
    return rows


@login_required
def customer_open_orders_view(request):
    """`customer_open_orders` for the order form: ?book=&type=&pk=, and
    &personally=1 when the form says to charge the contact personally."""
    from accounting.models import Book
    from accounting.services_accounts import member_can_use_book

    book = Book.objects.filter(pk=request.GET.get("book") or 0).first() \
        if str(request.GET.get("book") or "").isdigit() else None
    if book is None or not member_can_use_book(getattr(request.user, "member", None), book):
        return JsonResponse({"orders": []})
    return JsonResponse({"orders": customer_open_orders(
        book.pk, request.GET.get("type"), request.GET.get("pk"),
        personally=request.GET.get("personally") == "1")})


@login_required
def warehouse_customer_open_orders(request, pk):
    """`customer_open_orders` for a purchase bought for a customer: its
    order is in the receiving warehouse's book."""
    from accounting.services_accounts import member_can_use_book

    warehouse = get_object_or_404(Warehouse.objects.select_related("accounting_book"), pk=pk)
    book = warehouse.accounting_book
    if book is None or not member_can_use_book(getattr(request.user, "member", None), book):
        return JsonResponse({"orders": []})
    return JsonResponse({"orders": customer_open_orders(
        book.pk, request.GET.get("type"), request.GET.get("pk"))})


def customer_currency_facts(book_id, customer_type, customer_pk, personally=False):
    """What a customer's order in this book is priced in.

    The order is raised against the account get_or_create_current_account_
    for_order picks in that book — the company's, else the contact's (the
    contact's own when `personally`) — and an order is priced in its
    customer's own currency. A customer with no account there yet gets one
    in the default currency, which is what this answers for them.

    `company` names the company a contact is filed under, so the order
    form can offer to charge the person instead.

    Shared by both screens that price goods for a customer: the order form
    and a purchase bought for one. Neither should have its own idea of what
    a customer is billed in.
    """
    from django.conf import settings as _s
    from accounting.models import Book
    from accounting.services_accounts import new_customer_currency

    found = _customer_account_in_book(book_id, customer_type, customer_pk, personally)
    if found is None:
        return None
    account, contacts_company = found
    # No account in this book yet: it will be opened in the currency the
    # book opens customers in, so that is what the prices are in.
    currency = (account.default_currency if account and account.default_currency_id
                else new_customer_currency(Book.objects.filter(pk=book_id).first()))
    base = getattr(_s, "BASE_CURRENCY_CODE", "USD")
    return {
        "currency": currency.code,
        "symbol": currency.symbol or currency.code,
        "account": account.name if account else None,
        "company": contacts_company.name if contacts_company else None,
        # Said plainly, because a price typed in one currency and read as
        # another is the whole class of mistake this exists to stop.
        "is_base": currency.code.upper() == base.upper(),
        "base": base,
    }


@login_required
def customer_currency(request):
    """`customer_currency_facts` for the order form: ?book=&type=&pk=, and
    &personally=1 when the form says to charge the contact personally."""
    facts = customer_currency_facts(request.GET.get("book"),
                                    request.GET.get("type"),
                                    request.GET.get("pk"),
                                    personally=request.GET.get("personally") == "1")
    if facts is None:
        return JsonResponse({"error": "not found"}, status=404)
    return JsonResponse(facts)


@login_required
def warehouse_customer_currency(request, pk):
    """`customer_currency_facts` for a purchase bought for a customer: the
    order is created in the receiving warehouse's book."""
    warehouse = get_object_or_404(Warehouse, pk=pk)
    facts = customer_currency_facts(warehouse.accounting_book_id,
                                    request.GET.get("type"),
                                    request.GET.get("pk"))
    if facts is None:
        return JsonResponse({"error": "not found"}, status=404)
    return JsonResponse(facts)


def customer_last_prices(account):
    """What `account` was last charged for each variant, from its orders:
    {variant SKU, upper-cased: {price, currency, date, order}}. The latest
    order wins; a cancelled order sold nothing, so it doesn't count."""
    from .models import OrderItem

    if account is None:
        return {}
    rows = (OrderItem.objects
            .filter(order__current_account=account)
            .exclude(order__status="cancelled")
            .order_by("-order__order_date", "-order_id", "-pk")
            .values_list("product_variant__variant_sku", "price", "order__currency__code",
                         "order__order_date", "order__order_number", "order_id"))
    prices = {}
    for sku, price, currency, on, number, order_id in rows:
        key = (sku or "").strip().upper()
        if key and key not in prices:
            prices[key] = {
                "price": float(price),
                "currency": currency or "",
                "date": on.strftime("%d.%m.%Y") if on else "",
                "order": number or str(order_id),
            }
    return prices


@login_required
def warehouse_customer_last_prices(request, pk):
    """`customer_last_prices` for a purchase bought for a customer, shown
    under each row's sale price. The customer is the one picked (?type=&pk=)
    or the order's the purchase is for (?order=), on its account in the
    receiving warehouse's book."""
    from accounting.services_accounts import member_can_use_book
    from .models import Order

    warehouse = get_object_or_404(Warehouse.objects.select_related("accounting_book"), pk=pk)
    book = warehouse.accounting_book
    if book is None or not member_can_use_book(getattr(request.user, "member", None), book):
        return JsonResponse({"prices": {}})
    order_id = request.GET.get("order") or ""
    if order_id.isdigit():
        order = (Order.objects.filter(pk=int(order_id), current_account__book=book)
                 .select_related("current_account").first())
        account = order.current_account if order else None
    else:
        found = _customer_account_in_book(book.pk, request.GET.get("type"), request.GET.get("pk"))
        account = found[0] if found else None
    return JsonResponse({"prices": customer_last_prices(account)})


@login_required
def supplier_codes(request, pk):
    """The codes ONE account calls our variants by, for the purchase page:
    what its Supplier SKU box suggests, and what a typed code is checked
    against before the save refuses it (_intake_check_supplier_skus).

    GET: account — the purchase's current account."""
    from accounting.models import CurrentAccount
    from marketing.supplier_items import codes_of
    account_id = (request.GET.get("account") or "").strip()
    warehouse = get_object_or_404(Warehouse, pk=pk)
    account = (CurrentAccount.objects
               .filter(pk=int(account_id), book_id=warehouse.accounting_book_id).first()
               if account_id.isdigit() else None)
    return JsonResponse({"codes": codes_of(account)})


@login_required
def catalog_variant_match(request, pk, product_id):
    """Classify a variant row of the goods-receipt page the way the save will:

    - EXISTING — its SKU is a variant of this product; stock is added to it.
    - CONFLICT — its SKU belongs to another product; the save refuses it.
    - LOOK-ALIKE — a new SKU whose attribute values equal an existing
      variant's; the save refuses it (see _intake_check_lookalikes).
    - NEW — anything else.

    A variant is its SKU. Matching on a colour used to add stock to
    whichever variant shared it.

    GET: sku, and `attrs` — JSON [{name, value}] — or, from a page older
    than attribute fields, `name`."""
    import json as _json
    from marketing.models import ProductVariant
    from .catalog_sync import find_lookalike, find_partial, variant_attributes

    sku = (request.GET.get("sku") or "").strip()
    try:
        rows = _json.loads(request.GET.get("attrs") or "null")
    except ValueError:
        rows = None
    pairs = _row_attributes({"attributes": rows, "name": request.GET.get("name")})
    described = [{"name": n, "value": v} for n, v in pairs]
    if not pairs and not sku:
        return JsonResponse({"exists": False, "attributes": []})

    # Scoped like catalog_base_search — see _receivable_products.
    product = _receivable_products().filter(pk=product_id).first()
    match = (ProductVariant.objects.filter(product=product, variant_sku__iexact=sku).first()
             if product is not None and sku else None)

    if match is not None:
        # A featured product's variant keeps the attributes the web team
        # gave it (sync_roll_to_catalog), so what the row says beyond them
        # is not saved. Named here so the row can say so before the save.
        ignored = []
        if product.featured:
            held = set(variant_attributes(match))
            ignored = [n for n, v in pairs if (n, v) not in held]
        return JsonResponse({
            "exists": True, "attributes": described,
            "variant_sku": match.variant_sku,
            "variant_quantity": float(match.live_quantity or 0),
            "ignored_attributes": ignored,
        })

    # A SKU already spoken for by ANOTHER product is not "new" either:
    # variant_sku is globally unique, so the save refuses it. Not scoped to
    # hidden products — a featured web product's variant blocks it too.
    if sku:
        clash = (ProductVariant.objects.filter(variant_sku__iexact=sku)
                 .exclude(product_id=product_id).select_related("product").first())
        if clash is not None:
            return JsonResponse({
                "exists": False, "conflict": True, "attributes": described,
                "variant_sku": clash.variant_sku,
                "conflict_product": clash.product.title,
                "conflict_product_sku": clash.product.sku or "",
            })

    twin = find_lookalike(product, pairs) if product is not None else None
    if twin is not None:
        return JsonResponse({
            "exists": False, "lookalike": True, "attributes": described,
            "variant_sku": twin.variant_sku,
        })
    # Values that only add to a variant's (white + 320 against white) are
    # most likely that variant with a value nobody filled in, so the row
    # asks whether to fill it in or keep this one separate. A product on
    # the website keeps the values the web team gave it, so it isn't asked.
    partial = (find_partial(product, pairs)
               if product is not None and not product.featured else None)
    if partial is not None:
        return JsonResponse({
            "exists": False, "partial": True, "attributes": described,
            "variant_sku": partial.variant_sku,
            "uses": _variant_uses(partial),
        })
    return JsonResponse({"exists": False, "attributes": described})


@login_required
def warehouse_next_sku(request, pk):
    """Preview the next auto product SKU for a supplier prefix so the goods-receipt
    page can show it (and root the variant SKUs on it) BEFORE saving. Indicative
    only — the final SKU is minted authoritatively on save."""
    prefix = (request.GET.get("prefix") or "").strip().upper()[:6] or _fallback_prefix()
    try:
        sku = _product_sku_minter(prefix)()
    except Exception:
        sku = f"{prefix}001"
    return JsonResponse({"prefix": prefix, "sku": sku})


def warehouse_next_barcode(request, pk):
    """Preview the next auto stock-item barcode for a prefix, so the
    goods-receipt page can show each roll the label it will carry BEFORE
    saving. Indicative only, exactly like warehouse_next_sku: the codes are
    minted authoritatively on save, against what the database holds then."""
    prefix = (request.GET.get("prefix") or "").strip().upper()[:6] or _fallback_prefix()
    try:
        barcode = _barcode_minter(prefix)()
    except Exception:
        barcode = f"{prefix}000001"
    return JsonResponse({"prefix": prefix, "barcode": barcode})


def _warehouse_dup_sku_count(warehouse):
    """How many SKUs in the warehouse are carried by >1 WarehouseProduct
    (i.e. duplicate variant rows that should be merged). Case-insensitive."""
    from django.db.models import Count
    from django.db.models.functions import Lower
    return (WarehouseProduct.objects.filter(warehouse=warehouse)
            .exclude(sku__isnull=True).exclude(sku="")
            .annotate(lsku=Lower("sku")).values("lsku")
            .annotate(n=Count("id")).filter(n__gt=1).count())


@method_decorator(login_required, name='dispatch')
class WarehouseMergeDuplicates(View):
    """Merge every same-SKU duplicate variant in the warehouse into one record.
    GET = dry-run PREVIEW (which products/stock items would merge, which survives) so
    the user can approve; POST = actually merge (see _merge_warehouse_dupes_by_sku)."""

    def get(self, request, pk):
        from django.db.models import Count
        from django.db.models.functions import Lower
        warehouse = get_object_or_404(Warehouse, pk=pk)
        dup_skus = (WarehouseProduct.objects.filter(warehouse=warehouse)
                    .exclude(sku__isnull=True).exclude(sku="")
                    .annotate(lsku=Lower("sku")).values("lsku")
                    .annotate(n=Count("id")).filter(n__gt=1)
                    .values_list("lsku", flat=True))
        groups = []
        for lsku in list(dup_skus):
            prods = list(WarehouseProduct.objects
                         .filter(warehouse=warehouse, sku__iexact=lsku)
                         .select_related("catalog_variant__product").order_by("id"))
            if len(prods) <= 1:
                continue
            items, total_stock, total_qty, main = [], 0, Decimal("0"), ""
            for i, p in enumerate(prods):
                tc = p.stock_items.count()
                total_stock += tc
                total_qty += (p.quantity or Decimal("0"))
                if not main and p.catalog_variant_id and p.catalog_variant and p.catalog_variant.product_id:
                    main = p.catalog_variant.product.title or ""
                items.append({
                    "id": p.id, "name": p.name, "sku": p.sku,
                    "quantity": float(p.quantity or 0), "tops": tc,
                    "survivor": i == 0,
                })
            groups.append({
                "sku": prods[0].sku, "main_product": main,
                "variant_name": prods[0].name, "count": len(prods),
                "total_stock": total_stock, "total_quantity": float(total_qty),
                "products": items,
            })
        return JsonResponse({"success": True, "groups": groups})

    def post(self, request, pk):
        from django.db.models import Count
        from django.db.models.functions import Lower
        warehouse = get_object_or_404(Warehouse, pk=pk)
        dup_rows = (WarehouseProduct.objects.filter(warehouse=warehouse)
                    .exclude(sku__isnull=True).exclude(sku="")
                    .annotate(lsku=Lower("sku")).values("lsku")
                    .annotate(n=Count("id")).filter(n__gt=1))
        groups = 0
        merged_total = 0
        for row in list(dup_rows):
            _surv, m = _merge_warehouse_dupes_by_sku(warehouse, row["lsku"])
            if m:
                groups += 1
                merged_total += m
        return JsonResponse({"success": True, "groups": groups, "merged": merged_total})


class IntakeError(Exception):
    """Aborts an intake with a user-facing message.

    Carries the exact payload/status the endpoint used to return inline, so
    perform_intake() can be called from anywhere (the warehouse endpoint, the
    purchase-order confirm) while every caller still reports failures the
    same way.
    """

    def __init__(self, payload, status=400):
        self.payload = (payload if isinstance(payload, dict)
                        else {"success": False, "error": payload})
        self.status = status
        super().__init__(self.payload.get("error", ""))


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _intake_account(data):
    """The current account a receipt posts to. REQUIRED.

    Goods arriving are goods we owe for, so an intake with no account to
    post against is always a mistake — it used to be allowed, and silently
    added stock while the alım never happened."""
    from accounting.models_accounts import CurrentAccount
    current_account_id = _int_or_none(data.get("current_account_id"))
    current_account_obj = (CurrentAccount.objects.filter(pk=current_account_id).first()
                           if current_account_id is not None else None)
    if current_account_obj is None:
        raise IntakeError(
            {"success": False,
             "error": str(_lz("Pick a current account — the purchase invoice is posted to it."))},
            status=400)
    return current_account_obj


def _intake_check_book(warehouse, current_account):
    """Refuse a purchase whose stock and debt would land in different books.

    The invoice is posted in the account's book (create_purchase_invoice_for_intake),
    the rolls sit in the warehouse's — both must be the same book, or one
    book would owe for stock another one holds."""
    if warehouse.accounting_book_id != current_account.book_id:
        raise IntakeError(
            {"success": False,
             "error": str(_lz("This warehouse belongs to another book — pick one of "
                              "the supplier account's book."))},
            status=400)


def _intake_prefix(data, account_name):
    """The barcode/SKU prefix a receipt mints with: the one the form sent,
    else the account's consonants, else the house code."""
    prefix = (data.get("barcode_prefix") or "").strip().upper()
    if not prefix:
        prefix = _consonant_prefix(account_name) if account_name else _fallback_prefix()
    return prefix[:6] or _fallback_prefix()


def _intake_check_rates(products_in, current_account_obj, rates):
    """Refuse, before any stock is written, a line priced in a currency the
    alım has no rate for.

    Finding that out after the rolls are in leaves stock standing against no
    invoice at all, so it is checked with the rest of pass 1 rather than at
    the bookkeeping step, where the failure is only a warning."""
    from accounting.services_accounts import (
        convert_lines_to_currency, invoice_currency_for, MixedCurrencyError,
    )
    priced = [
        {"unit_price": Decimal("1"), "currency": (v.get("currency") or "USD")}
        for p_in in products_in
        for v in (p_in.get("variants") or [])
    ]
    billing = invoice_currency_for(current_account_obj)
    try:
        convert_lines_to_currency(priced, billing, rates=rates, on_date=None)
    except MixedCurrencyError as exc:
        raise IntakeError({"success": False, "error": str(exc)}, status=400)

    # The stock is valued in USD, every book's base, and the ledger's stock
    # account is built from that. A price with no way into USD would be
    # stored unvalued — or, as it once was, at parity — so it is refused.
    cost_rates = _PurchaseRates(billing, rates)
    for line in priced:
        code = line["currency"].upper()
        if cost_rates.rate(code, "USD") is None:
            from django.utils.translation import gettext as _t
            raise IntakeError({
                "success": False,
                "error": _t("There is no %(code)s → USD rate for today, so this stock "
                            "can't be valued. Try again later.") % {"code": code},
            }, status=400)


def _is_negative_price(value):
    """A stated price below zero. Blank or unreadable is not negative: every
    caller already treats those as "no price given"."""
    price = _safe_decimal(value)
    return price is not None and price < 0


def _negative_price_message():
    from django.utils.translation import gettext as _t
    return _t("A purchase price cannot be negative.")


def _intake_check_prices(products_in):
    """Refuse, before any stock is written, a line with a negative price,
    and a line bringing stock in with no price.

    Intake used to drop one silently: `price > 0` guards turned a typed -12
    into "no price", so the receipt went through unvalued and nobody was
    told. WarehouseProduct's costs are constrained non-negative now, so
    this is also what keeps a bad line from failing halfway through.

    Every stock item carries what it cost (WarehouseProductItem.
    unit_cost_base), so a line with rolls and no price — blank, or 0, which
    the costing reads as no price — is refused too: the price on the
    purchase is where that cost comes from."""
    from django.utils.translation import gettext as _t

    def label(p_in, v, i):
        return ((v.get("sku") or _row_label(v) or "").strip()
                or ((p_in.get("main_product") or {}).get("name") or "").strip()
                or _t("product %(n)s") % {"n": i})

    negative, missing = [], []
    for i, p_in in enumerate(products_in, start=1):
        for v in (p_in.get("variants") or []):
            if _is_negative_price(v.get("price")):
                negative.append(label(p_in, v, i))
                continue
            brings = any((_safe_decimal(t.get("qty")) or 0) > 0 for t in (v.get("tops") or []))
            price = _safe_decimal(v.get("price"))
            if brings and not (price and price > 0):
                missing.append(label(p_in, v, i))
    if negative:
        raise IntakeError({
            "success": False,
            "error": _t("A purchase price cannot be negative: %(lines)s")
                     % {"lines": ", ".join(negative)},
        }, status=400)
    if missing:
        raise IntakeError({
            "success": False,
            "error": _t("Type a purchase price for: %(lines)s")
                     % {"lines": ", ".join(missing)},
        }, status=400)


def _intake_resolve_products(products_in, prefix, *, own_product_ids=(),
                             default_unit=None):
    """Pass 1: resolve + validate EVERY product before writing anything, so
    a mistake on product #3 never leaves #1/#2 half-saved.

    `own_product_ids` — main products a purchase being edited already
    carries. They are accepted as "existing" even when they are not the
    hidden catalog products intake normally picks from, because refusing a
    purchase its own product would make it uneditable.

    `default_unit` — the payload's batch-wide unit, from before each
    product carried its own. A card without a unit takes it."""
    from django.db.models import Q
    from marketing.models import Product as _Prod, ProductCategory as _PCat
    import re as _re_sku

    fabric_cat = _default_fabric_category()
    resolved = []
    # Typed main SKUs already claimed by an earlier card of THIS batch.
    # Product.sku is unique, so two cards naming the same code can't both
    # be created — and the second one only found out by hitting the
    # database constraint, which left the save with no answer to give.
    typed_skus = {}
    for i, p_in in enumerate(products_in, start=1):
        # Product group (category) — panel sends the chosen id; anything
        # missing/invalid falls back to fabric (kumaş), the house default.
        category = None
        cat_id = str(p_in.get("category_id") or "").strip()
        if cat_id.isdigit():
            category = _PCat.objects.filter(pk=int(cat_id)).first()
        if category is None:
            category = fabric_cat
        # What one stock item of it physically is (roll, box, …). Anything
        # missing/unknown is None, and the caller falls back to the unit's.
        pack_type = str(p_in.get("pack_type") or "").strip()
        if pack_type not in dict(WarehouseProduct.PACK_CHOICES):
            pack_type = None
        # Whether each item gets a label of its own or the barcode names
        # the variant. Missing/unknown is None: the unit's usual one.
        tracking = str(p_in.get("tracking") or "").strip()
        if tracking not in dict(units.TRACKING_CHOICES):
            tracking = None
        variants_in = p_in.get("variants") or []
        if not isinstance(variants_in, list) or not variants_in:
            raise IntakeError({"success": False, "error": _gettext("Product %(n)s: add at least one variant.") % {"n": i}}, status=400)
        mp = p_in.get("main_product") or {}
        mode = (mp.get("mode") or "new").strip()
        main_product = None
        if mode == "existing" and str(mp.get("id") or "").isdigit():
            main_product = (_Prod.objects
                            .filter(Q(pk__in=_receivable_products().values("pk"))
                                    | Q(pk__in=list(own_product_ids)))
                            .filter(pk=int(mp["id"])).first())
        # A new product with no name of its own is titled by its SKU.
        base_name = (mp.get("name") or "").strip() or (mp.get("sku") or "").strip()
        if main_product is not None:
            base_name = main_product.title
        elif not base_name:
            raise IntakeError({"success": False, "error": _gettext("Product %(n)s: the main product's name is required.") % {"n": i}}, status=400)

        has_variants = p_in.get("has_variants")
        if has_variants is None:
            has_variants = True
        # Main-product SKU. Two different things arrive in this field:
        #
        #   AUTO — the previewed "PREFIX###" code the page showed (so what
        #     the user saw is what gets saved). Advisory: if it was taken
        #     in the meantime we just mint the next one.
        #   TYPED — the mill's own code (e.g. "K24644"). NOT advisory: this
        #     is the product's real identity, so it is used verbatim or the
        #     batch is refused. Quietly minting "KRV002" over a code the
        #     user typed is how a product ends up filed under a number
        #     nobody recognizes.
        # Only meaningful when a main product is about to be CREATED. Picking
        # an existing one sends its own SKU back for redisplay, and checking
        # that for clashes made a product collide with itself.
        desired_sku = "" if main_product is not None else (mp.get("sku") or "").strip().upper()[:64]
        sku_is_auto = bool(_re_sku.match(
            r"^" + _re_sku.escape(prefix) + r"\d{3,}$", desired_sku or ""))
        if desired_sku and not sku_is_auto:
            clash = _Prod.objects.filter(sku__iexact=desired_sku).first()
            if clash is not None:
                raise IntakeError(
                    {"success": False,
                     "error": _gettext("Product %(n)s: the SKU “%(sku)s” is already used by "
                                       "“%(product)s” — pick that product from the list "
                                       "or type another SKU.")
                              % {"n": i, "sku": desired_sku, "product": clash.title}},
                    status=400)
            first = typed_skus.get(desired_sku.upper())
            if first is not None:
                raise IntakeError(
                    {"success": False,
                     "error": str(_lz("Products %(first)d and %(second)d are both "
                                      "given the SKU “%(sku)s”. A SKU names one "
                                      "product — give each its own, or enter them "
                                      "as one product with two variants.")
                                  % {"first": first, "second": i, "sku": desired_sku})},
                    status=400)
            typed_skus[desired_sku.upper()] = i

        # A new fabric's GSM, when the card was given one; nonsense is none.
        gsm = _safe_decimal(p_in.get("gsm"))
        if gsm is not None and not (gsm.is_finite() and Decimal("0") < gsm < Decimal("100000")):
            gsm = None

        resolved.append({
            "main_product": main_product, "base_name": base_name,
            "desired_sku": desired_sku, "sku_is_auto": sku_is_auto,
            "has_variants": has_variants,
            "variants_in": variants_in, "category": category,
            "pack_type": pack_type,
            "tracking": tracking,
            "unit": _intake_unit(p_in.get("unit") or default_unit),
            "gsm": gsm.quantize(Decimal("0.1")) if gsm is not None else None,
        })
    return resolved


def _intake_typed_barcodes(products_in, *, current_barcodes=None):
    """Validate every hand-typed roll barcode in the batch, up front.

    A duplicate barcode makes the roll unscannable (lookup returns
    whichever row it hits first), so this is a hard refusal, not a
    warning — and it happens in pass 1, before a single roll exists,
    so a bad code on product #3 can't leave #1/#2 written.

    `current_barcodes` — {roll id: barcode} for the rolls a purchase being
    edited already has. A row naming one of those keeps its own code without
    that counting as taken, may not have it emptied (picking cannot scan a
    roll with no label), and a changed code is checked against everything
    else. A code freed by a roll this same edit removes is still treated as
    taken, which is the safe direction to be wrong in.

    Returns the codes, so the minter can steer clear of them."""
    current_barcodes = current_barcodes or {}
    manual_codes = []
    seen_codes = set()
    for p_in in products_in:
        for v_in in (p_in.get("variants") or []):
            for t in (v_in.get("tops") or []):
                if _safe_decimal(t.get("qty")) in (None, Decimal("0")):
                    continue          # blank row — not being created
                roll_id = _int_or_none(t.get("stock_item_id"))
                own = roll_id is not None and roll_id in current_barcodes
                code = (t.get("barcode") or "").strip()
                if not code:
                    if own and current_barcodes[roll_id]:
                        raise IntakeError(
                            {"success": False,
                             "error": str(_lz("A roll's barcode can't be removed")) +
                                      f": “{current_barcodes[roll_id]}”."},
                            status=400)
                    continue
                key = code.upper()
                if key in seen_codes:
                    raise IntakeError(
                        {"success": False,
                         "error": _gettext("The barcode “%(code)s” was entered more than once in this list.") % {"code": code}},
                        status=400)
                unchanged = own and (current_barcodes[roll_id] or "").upper() == key
                if not unchanged and _barcode_taken(
                        code, exclude_roll_ids=((roll_id,) if own else ())):
                    raise IntakeError(
                        {"success": False,
                         "error": _gettext("The barcode “%(code)s” is already in use.") % {"code": code}},
                        status=400)
                seen_codes.add(key)
                manual_codes.append(code)
    return manual_codes


def _intake_main_product(item, prefix, *, invoice=None):
    """The main product one resolved card lands under — created now if the
    card asked for a new one.

    A new product takes the card's unit and pack. An existing one keeps its
    own unless nothing but `invoice` ever brought it stock (see
    _product_stock_elsewhere); whatever the card said, the product's values
    are what the purchase lines and warehouse rows then use."""
    from django.db import transaction, IntegrityError
    from marketing.models import Product as _Prod

    main_product = item["main_product"]
    base_name = item["base_name"]
    desired_sku = item["desired_sku"]
    category = item["category"]
    unit = item["unit"]
    pack_type = item["pack_type"]
    tracking = item.get("tracking")
    if unit and not pack_type and (main_product is None or unit != main_product.unit):
        # A unit with no pack named starts on that unit's usual pack.
        pack_type = units.PACK_FOR_UNIT[unit]

    # NEW main product → the typed SKU if there was one, else an
    # AUTO, globally-unique code = supplier prefix + number (e.g.
    # KZL004): try the previewed one first, then mint, with an
    # IntegrityError retry so a concurrent request can't win the
    # DB-unique Product.sku race. Either way we pre-create WITH the
    # sku and pass existing_base_product below, so sync_roll_to_catalog
    # never re-derives or nulls it.
    if main_product is None:
        def _mint_main(sku):
            return _Prod.objects.create(
                title=base_name, sku=sku, featured=False,
                unit=unit or units.DEFAULT_UNIT,
                pack_type=pack_type or units.PACK_FOR_UNIT[unit or units.DEFAULT_UNIT],
                tracking=tracking or units.TRACKING_FOR_UNIT[unit or units.DEFAULT_UNIT],
                category=category, gsm=item.get("gsm"),
            )
        if desired_sku and not item["sku_is_auto"]:
            # A code the user typed — never substituted. It was
            # checked as free in pass 1, so an IntegrityError here
            # means a concurrent request took it: say so.
            try:
                with transaction.atomic():   # savepoint
                    main_product = _mint_main(desired_sku)
            except IntegrityError:
                raise IntakeError(
                    {"success": False,
                     "error": str(_lz("The SKU “%(sku)s” was given to another "
                                      "product just now — try again.")
                                  % {"sku": desired_sku})},
                    status=409)
        else:
            sku_mint = _product_sku_minter(prefix)
            for _attempt in range(8):
                if _attempt == 0 and desired_sku and not _Prod.objects.filter(sku__iexact=desired_sku).exists():
                    candidate = desired_sku
                else:
                    candidate = sku_mint()
                try:
                    with transaction.atomic():   # savepoint
                        main_product = _mint_main(candidate)
                    break
                except IntegrityError:
                    main_product = None
                    continue
            if main_product is None:
                raise IntakeError(
                    {"success": False,
                     "error": str(_lz("A unique product SKU could not be minted — "
                                      "try again."))},
                    status=409)
    else:
        if not main_product.category_id and category:
            # Existing main product with no group yet — backfill it so
            # its invoices stop showing a blank "Product Group" column.
            main_product.category = category
            main_product.save(update_fields=["category"])
        if ((unit and unit != main_product.unit
             or pack_type and pack_type != main_product.pack_type
             or tracking and tracking != main_product.tracking)
                and not _product_stock_elsewhere(main_product, invoice)):
            # A new unit starts on that unit's usual tracking too, as a
            # brand-new product would, unless the card named one.
            if not tracking and unit and unit != main_product.unit:
                tracking = units.TRACKING_FOR_UNIT[unit]
            main_product.set_unit(unit, pack_type, tracking)
    return main_product


def _intake_variants(item, main_product):
    """The variant rows a resolved card really carries.

    No-variant ("simple product") mode collapses to ONE implicit variant
    that IS the product (no colour/model, sku = main sku)."""
    variants_in = item["variants_in"]
    if item["has_variants"]:
        return variants_in
    src = variants_in[0] if variants_in else {}
    return [{**src, "name": "", "sku": main_product.sku or "",
             "tops": src.get("tops") or []}]


def _purchase_price(v):
    """(price, currency) as a variant row states them."""
    price = _safe_decimal(v.get("price"))
    currency = (v.get("currency") or "USD").strip().upper()
    if currency not in ("USD", "TRY", "EUR"):
        currency = "USD"
    return price, currency


class _PurchaseRates:
    """The rates that turn a purchase price into its stock's USD and TRY
    costs.

    The rates the receipt showed come first — each currency INTO `billing`,
    the very ones the invoice is converted at — so the stock is valued at
    the rate the debt was booked at. Anything they don't cover falls back
    to the published rate for the day. A pair with neither has no rate:
    never parity."""

    def __init__(self, billing="USD", page_rates=None):
        self.page = {}
        for code, rate in (page_rates or {}).items():
            rate = _safe_decimal(rate)
            if rate and rate > 0:
                self.page[(code or "").upper()] = rate
        self.page[(billing or "USD").upper()] = Decimal("1")

    def rate(self, source, target):
        source, target = (source or "").upper(), (target or "").upper()
        if source == target:
            return Decimal("1")
        if source in self.page and target in self.page:
            return self.page[source] / self.page[target]
        try:
            from accounting.services import get_exchange_rate
            rate = _safe_decimal(get_exchange_rate(source, target))
        except Exception:
            rate = None
        return rate if rate and rate > 0 else None

    def costs(self, price, currency):
        """(cost_usd, cost_try) for one unit; None where there is no rate."""
        if not price or price <= 0:
            return None, None
        out = []
        for target in ("USD", "TRY"):
            rate = self.rate(currency, target)
            out.append((price * rate).quantize(Decimal("0.0001")) if rate else None)
        return tuple(out)


def _purchase_costs(price, currency, rates):
    """Purchase price (alış fiyatı) → unit cost in USD/TRY, so the
    warehouse value rollup reflects it. `rates` is a _PurchaseRates."""
    return rates.costs(price, currency)


def _take_purchase_price(wp, price, currency, cost_usd, cost_try):
    """Make `price` the product's last-purchase price."""
    wp.purchase_price = price
    wp.purchase_currency = currency
    wp.cost_usd = cost_usd
    wp.cost_try = cost_try
    wp.save(update_fields=["purchase_price", "purchase_currency",
                           "cost_usd", "cost_try", "updated_at"])


def _row_attributes(v):
    """[(name, value)] one variant row describes its variant with, in the
    stored spelling: the row's own attribute fields, a value typed in
    another language (KREM) stored by the English key its wording points
    at (cream). A row saved before rows had fields carries one free-text
    `name`, read as its colour: the English key for a worded colour, the
    colourway code otherwise."""
    from marketing.attributes import (english_value, normalize_attribute_name,
                                      normalize_attribute_value)

    def pair(name, value):
        name = normalize_attribute_name(name)
        value = (value or "").strip()
        value = english_value(name, value) or value
        value = normalize_attribute_value(name, value)
        return (name, value) if name and value else None

    rows = v.get("attributes")
    pairs = []
    if isinstance(rows, list):
        for a in rows:
            if isinstance(a, dict):
                found = pair(a.get("name"), a.get("value"))
                if found and found[0] not in {n for n, _ in pairs}:
                    pairs.append(found)
    legacy = (v.get("name") or "").strip()
    if not pairs and legacy:
        found = pair("color", legacy)
        pairs = [found] if found else []
    return pairs


def _row_barcode(v):
    """The barcode a row typed for its variant — goods sold by count, whose
    every piece carries it. None when the row typed none."""
    return (v.get("barcode") or "").strip() or None


def _intake_variant_barcodes(products_in):
    """Refuse, before anything is written, a variant barcode a scan could
    not tell apart: one already on a stock item or on another variant, or
    typed on two rows of this batch. A variant keeps its own code."""
    from marketing.models import ProductVariant
    max_len = ProductVariant._meta.get_field("variant_barcode").max_length
    seen = {}
    for p_in in products_in:
        for v_in in (p_in.get("variants") or []):
            code = _row_barcode(v_in)
            if not code:
                continue
            sku = (v_in.get("sku") or "").strip()
            if len(code) > max_len:
                raise IntakeError(
                    {"success": False,
                     "error": _gettext("The barcode “%(code)s” is longer than %(n)d characters.")
                              % {"code": code, "n": max_len}},
                    status=400)
            key = code.upper()
            if key in seen and seen[key] != sku.upper():
                raise IntakeError(
                    {"success": False,
                     "error": _gettext("The barcode “%(code)s” was entered more than once in this list.") % {"code": code}},
                    status=400)
            seen[key] = sku.upper()
            other = (ProductVariant.objects.filter(variant_barcode__iexact=code)
                     .exclude(variant_sku__iexact=sku).first())
            if other is not None or WarehouseProductItem.objects.filter(barcode__iexact=code).exists():
                raise IntakeError(
                    {"success": False,
                     "error": _gettext("The barcode “%(code)s” is already in use.") % {"code": code}},
                    status=400)


def _row_label(v):
    """What a row calls its variant: its values in order, as stored — in
    English, whatever language they were typed in ("KREM" → "Cream"), so
    the warehouse row and the purchase line read like the catalog. Other
    languages read it through the wordings (warehouse_tags.in_reader_language)."""
    from marketing.attributes import value_label
    label = " ".join(value_label(value) for _name, value in _row_attributes(v))
    return label or (v.get("name") or "").strip()


def _intake_check_lookalikes(resolved):
    """Refuse, before any stock is written, a variant the catalog could not
    tell apart from another: a NEW variant whose attribute values equal an
    existing variant of its product, or another row of the same product in
    this delivery. An existing variant is only checked when the row changes
    its values — look-alikes already in the catalog don't block receiving."""
    from django.utils.translation import gettext as _t
    from marketing.models import ProductVariant
    from .catalog_sync import find_lookalike, variant_attributes

    problems = []
    for item in resolved:
        product = item["main_product"]
        seen = {}
        for v in _intake_variants_raw(item):
            pairs = frozenset(_row_attributes(v))
            if not pairs:
                continue
            sku = (v.get("sku") or "").strip()
            label = _row_label(v) or sku
            existing = (ProductVariant.objects.filter(product=product, variant_sku__iexact=sku).first()
                        if product is not None and sku else None)
            if existing is not None and frozenset(variant_attributes(existing)) == pairs:
                seen.setdefault(pairs, label)
                continue
            if pairs in seen:
                problems.append(_t("%(a)s and %(b)s have the same attribute values.")
                                % {"a": seen[pairs], "b": label})
                continue
            seen[pairs] = label
            twin = (find_lookalike(product, list(pairs),
                                   exclude_variant_id=existing.pk if existing else None)
                    if product is not None else None)
            if twin is not None:
                problems.append(_t("%(label)s has the same attribute values as %(sku)s — "
                                   "add the stock to %(sku)s, or give it a value that tells "
                                   "it apart.") % {"label": label, "sku": twin.variant_sku})
    if problems:
        raise IntakeError({"success": False, "error": " ".join(problems),
                           "lookalikes": problems}, status=400)


def _intake_check_described(products_in):
    """Refuse, before anything is written, a row that leaves its variant
    with no attribute value: every variant says what it is, a product of
    one variant too. A row naming none is fine only for an existing variant
    that already has values, which it keeps. Reads the products as posted,
    so a draft purchase is told the same as a receipt."""
    from django.utils.translation import gettext as _t
    from marketing.models import Product, ProductVariant
    from .catalog_sync import variant_attributes

    problems = []
    for p_in in products_in or []:
        if not isinstance(p_in, dict):
            continue
        mp = p_in.get("main_product") or {}
        product = (Product.objects.filter(pk=int(mp["id"])).first()
                   if mp.get("mode") == "existing" and str(mp.get("id") or "").isdigit()
                   else None)
        has_variants = p_in.get("has_variants") is not False
        rows = [v for v in (p_in.get("variants") or []) if isinstance(v, dict)]
        for v in (rows if has_variants else rows[:1]):
            if has_variants and not (
                    _row_label(v) or (v.get("sku") or "").strip() or v.get("tops")):
                continue
            if _row_attributes(v):
                continue
            sku = ((v.get("sku") or "").strip() if has_variants
                   else ((product.sku or "") if product is not None else ""))
            existing = (ProductVariant.objects.filter(variant_sku__iexact=sku).first()
                        if sku else None)
            if existing is not None and variant_attributes(existing):
                continue
            problems.append(_t("%(label)s has no attribute value — add an attribute "
                               "(color, width…) and give it a value.")
                            % {"label": sku or (mp.get("name") or mp.get("title") or "").strip()
                               or (product.title if product is not None else "")})
    if problems:
        raise IntakeError({"success": False, "error": " ".join(problems),
                           "undescribed": problems}, status=400)


def _intake_variants_raw(item):
    """The rows a card carries, as sent (no-variant mode: its one row)."""
    rows = item["variants_in"]
    return rows if item["has_variants"] else rows[:1]


def _intake_variant_identity(main_product, base_name, v, idx, seen_skus):
    """What ONE variant row is, before any stock exists: its SKU
    (deduplicated within the product, and globally when auto) and its
    attributes. Mutates `seen_skus`.

    Shared by intake and by a draft purchase bought for a customer, which
    has to put the variant in the catalog at save time so the customer's
    order has a line to point at — and must mint the SKU the receipt will
    later find.

    Returns a dict: sku, name, attributes."""
    v_name = _row_label(v)
    attributes = _row_attributes(v)
    typed_sku = (v.get("sku") or "").strip()[:SKU_MAX_LENGTH]
    v_sku = typed_sku
    if not v_sku:
        # AUTO variant SKU rooted on the (minted) main product SKU.
        root = (main_product.sku or base_name or "SKU").strip()
        suffix = "-".join(t for t in (_slug_token(val) for _, val in attributes) if t) or str(idx)
        v_sku = f"{root}.{suffix}"[:SKU_MAX_LENGTH]

    def _bump(s, n):
        tail = str(n)
        return f"{s[:max(1, SKU_MAX_LENGTH - len(tail))]}{tail}"

    base_v = v_sku
    dup = 1
    if typed_sku:
        # Respect a typed SKU; only avoid clashing within THIS product
        # (a global clash surfaces as a CatalogSyncConflict warning).
        while v_sku in seen_skus:
            dup += 1
            v_sku = _bump(base_v, dup)
    else:
        # AUTO SKU: keep it unique product-wide AND globally.
        while v_sku in seen_skus or _variant_sku_exists(v_sku):
            dup += 1
            v_sku = _bump(base_v, dup)
    seen_skus.add(v_sku)

    return {"sku": v_sku, "name": v_name, "attributes": attributes}


def _intake_variant_wp(warehouse, main_product, base_name, v, idx, seen_skus, *,
                       rates, take_price=True):
    """Find or create the WarehouseProduct ONE variant row lands in, and
    work out everything else the row means: its SKU (deduplicated within the
    product, and globally when auto), its colour/model attribute, its price
    and cost. Mutates `seen_skus`.

    `take_price` — intake makes every batch's price the product's
    last-purchase price. A purchase edit decides that for itself.

    Returns a dict: wp, created, sku, name, wp_name, attributes,
    price, currency, cost_usd, cost_try."""
    ident = _intake_variant_identity(main_product, base_name, v, idx, seen_skus)
    v_sku, v_name = ident["sku"], ident["name"]

    price, currency = _purchase_price(v)
    cost_usd, cost_try = _purchase_costs(price, currency, rates)

    wp_name = (f"{base_name} {v_name}".strip()) or v_sku
    # Reuse an existing same-SKU product in this warehouse rather
    # than creating a duplicate row (same SKU = same variant).
    wp = (WarehouseProduct.objects
          .filter(warehouse=warehouse, sku__iexact=v_sku).first())
    created = wp is None
    if created:
        # Stock is always a catalog variant, so the variant comes first and
        # the row is born linked; one the catalog can't take refuses the
        # receipt instead of shelving stock nothing in the catalog is.
        from .catalog_sync import sync_roll_to_catalog, CatalogSyncConflict
        try:
            _p, cat_variant, _pc, _vc = sync_roll_to_catalog(
                base_name=base_name, attributes=ident["attributes"],
                variant_sku=v_sku, cost=cost_usd,
                existing_base_product=main_product, refuse_lookalike=True,
            )
        except CatalogSyncConflict as exc:
            raise IntakeError({"success": False, "error": f"{v_sku}: {exc}"}, status=409)
        wp = WarehouseProduct.objects.create(
            warehouse=warehouse, name=wp_name, sku=v_sku,
            catalog_variant=cat_variant,
            quantity=Decimal("0"),
            purchase_price=(price if (price and price > 0) else None),
            purchase_currency=currency,
            cost_usd=cost_usd, cost_try=cost_try,
        )
    elif take_price and price and price > 0:
        _take_purchase_price(wp, price, currency, cost_usd, cost_try)

    return {
        "wp": wp, "created": created, "sku": v_sku, "name": v_name,
        "wp_name": wp_name, "attributes": ident["attributes"],
        "price": price, "currency": currency,
        "cost_usd": cost_usd, "cost_try": cost_try,
    }


def _set_variant_barcode(variant, product, code):
    """Give a variant of goods sold by count the barcode a receipt typed for
    it. Nothing typed leaves the variant's own; items labelled one by one
    have no variant barcode to set."""
    if code and product.sold_by_count and code != variant.variant_barcode:
        variant.variant_barcode = code
        variant.save(update_fields=["variant_barcode"])


def _intake_catalog_link(wp, target, main_product, base_name, variant_barcode, warnings):
    """Mirror a variant row onto the catalog and link its WarehouseProduct
    to the variant. A clash is a warning, never a failed receipt.

    `variant_barcode` — what the row typed for the variant of goods sold by
    count (_row_barcode); it replaces the one the variant had."""
    from .catalog_sync import sync_roll_to_catalog, CatalogSyncConflict, LookAlikeVariant
    try:
        _p, cat_variant, _pc, _vc = sync_roll_to_catalog(
            base_name=base_name,
            attributes=target["attributes"],
            variant_sku=target["sku"], variant_barcode=variant_barcode,
            cost=target["cost_usd"],
            existing_base_product=main_product,
            refuse_lookalike=True,
        )
    except LookAlikeVariant as exc:
        # Pass 1 checks this; reaching it means a concurrent save made the
        # twin. Refused like the check would have, and rolled back.
        raise IntakeError({"success": False, "error": f"{target['sku']}: {exc}"}, status=409)
    except CatalogSyncConflict as exc:
        warnings.append(f"{target['sku']}: {exc}")
        return None
    _set_variant_barcode(cat_variant, main_product, variant_barcode)
    wp.catalog_variant = cat_variant
    wp.save(update_fields=["catalog_variant"])
    # Linked now, so the rolls just received count towards its cost.
    from .catalog_sync import remember_stock_cost
    remember_stock_cost(cat_variant)
    return cat_variant


def _intake_check_supplier_skus(products_in, account):
    """Refuse, before anything is written, a supplier SKU this account
    already uses for a DIFFERENT variant of ours — or that the purchase
    itself puts on two.

    One of their codes means one of our variants. Letting a second through
    used to be a warning on a receipt that went in anyway, with the code
    quietly dropped — which left nothing to match their next invoice by."""
    from marketing.models import Product
    from marketing.supplier_items import SupplierSkuTaken, holder_of

    def refuse(message):
        raise IntakeError({"success": False, "error": str(message),
                           "supplier_sku_taken": True}, status=409)

    seen = {}
    for p_in in products_in or []:
        if not isinstance(p_in, dict):
            continue
        mp = p_in.get("main_product") or {}
        main_sku = (mp.get("sku") or "").strip()
        if mp.get("mode") == "existing" and str(mp.get("id") or "").isdigit():
            main_sku = (Product.objects.filter(pk=int(mp["id"]))
                        .values_list("sku", flat=True).first() or "")
        simple = p_in.get("has_variants") is False
        for v in (p_in.get("variants") or []):
            code = str(v.get("supplier_sku") or "").strip()
            if not code:
                continue
            # A simple product is its one variant, whose SKU is the product's.
            ours = (main_sku if simple else (v.get("sku") or "")).strip().upper()
            if code.upper() in seen and (not ours or seen[code.upper()] != ours):
                refuse(_gettext("Supplier SKU '%(sku)s' is on two different variants of this "
                                "purchase — one of their codes means one of ours.") % {"sku": code})
            seen[code.upper()] = ours
            holder = holder_of(account, code)
            if holder is not None and holder.variant.variant_sku.upper() != ours:
                refuse(SupplierSkuTaken(code, holder))


def _intake_note_supplier(account, variant, v, target, on_date):
    """Record on the catalog who sold this variant, what they call it and
    what they charged (marketing.supplier_items). The row's SKU is OURS;
    `supplier_sku` is the code on their paper, and absent from a payload
    that predates the field, which leaves theirs as it was.

    A code they already use for another variant was refused before any
    writing began (_intake_check_supplier_skus); reaching it here means a
    concurrent save took the code, and this one is rolled back the same."""
    if variant is None:
        return
    from marketing.supplier_items import SupplierSkuTaken, record_purchase
    try:
        record_purchase(account, variant, supplier_sku=v.get("supplier_sku"),
                        unit_price=target["price"], currency=target["currency"],
                        on_date=on_date)
    except SupplierSkuTaken as exc:
        raise IntakeError({"success": False, "error": str(exc),
                           "supplier_sku_taken": True}, status=409)


def announce_order_hold(request, result):
    """Put perform_intake's customer-order hold outcome on the next page."""
    if result.get("order_hold"):
        level, text = result["order_hold"]
        getattr(messages, level)(request, text)


def perform_intake(warehouse, data, *, user=None, member=None, invoice=None):
    """Receive a delivery into `warehouse`: create the products, variants and
    physical stock items described by `data`, then post the purchase invoice.

    `data` is the goods-receipt payload (see WarehouseManualAdd for its
    shape). Raises IntakeError on any validation failure, having written
    nothing.

    `invoice` — an existing DRAFT purchase order being confirmed. Its lines
    are refilled from what actually arrived and it is received, instead of a
    new invoice being minted. Callers passing this MUST wrap the call in a
    transaction: with an invoice in play the bookkeeping step stops being
    best-effort, so an aborted confirm leaves neither stock nor a posting.

    Returns {"created": [...], "warnings": [...], "prefix": str,
             "purchase": {...}|None}.
    """
    from django.db import transaction

    from accounting.processing import ProcessingError, plan_rows as goods_out_rows
    products_in = data.get("products")
    if not isinstance(products_in, list) or not products_in:
        # Rolls sent out to be worked on come back as goods in.
        if invoice is not None and goods_out_rows(data):
            raise IntakeError({"success": False, "error": _gettext(
                "Enter what came back from this supplier before receiving the "
                "purchase.")}, status=400)
        raise IntakeError({"success": False, "error": _gettext("Add at least one product.")}, status=400)

    # ── Current account → barcode prefix + purchase posting below ──
    current_account_obj = _intake_account(data)
    _intake_check_book(warehouse, current_account_obj)
    account_name = current_account_obj.name
    prefix = _intake_prefix(data, account_name)
    _intake_check_rates(products_in, current_account_obj, data.get("rates"))
    _intake_check_prices(products_in)
    _intake_check_supplier_skus(products_in, current_account_obj)
    resolved = _intake_resolve_products(products_in, prefix,
                                        default_unit=data.get("unit"))
    _intake_check_described(products_in)
    _intake_check_lookalikes(resolved)
    # Our own rolls this purchase sent out (accounting.processing): a
    # goods-in row carrying one's barcode is that roll come back, so its
    # code is its own, not a clash.
    from accounting.processing import start_receipt
    try:
        receipt = start_receipt(invoice) if invoice is not None else None
    except ProcessingError as exc:
        raise IntakeError({"success": False, "error": str(exc)}, status=400)
    if receipt is not None:
        for p_in in products_in:
            for v_in in (p_in.get("variants") or []):
                for t in (v_in.get("tops") or []):
                    back = receipt.roll_for(t.get("barcode"))
                    if back is not None:
                        t["stock_item_id"] = back.pk
    manual_codes = _intake_typed_barcodes(
        products_in, current_barcodes=receipt.ids_by_code() if receipt else None)
    _intake_variant_barcodes(products_in)
    # The customer order this stock is bought for. Only a confirmed draft
    # can have one: a purchase for a customer is always saved first, since
    # saving it is what creates the customer's order.
    from .order_purchases import order_bought_for
    for_order = order_bought_for(invoice) if invoice is not None else None

    created_list = []
    warnings = []
    purchase_lines = []   # aggregated across the WHOLE batch → one alış faturası
    mint = _barcode_minter(prefix, reserved=manual_codes)
    from accounting.services_accounts import invoice_currency_for
    cost_rates = _PurchaseRates(invoice_currency_for(current_account_obj), data.get("rates"))

    renamed = []
    try:
        with transaction.atomic():
            # Logged on the purchase below, once it exists.
            renamed = _apply_sku_choices(products_in)
            for item in resolved:
                main_product = _intake_main_product(item, prefix, invoice=invoice)
                base_name = item["base_name"]
                created = {"main_product": {
                               "id": main_product.id, "title": main_product.title,
                               "sku": main_product.sku,
                           },
                           "variants": 0, "tops": 0,
                           "barcodes": [], "variant_skus": []}

                seen_skus = set()
                for idx, v in enumerate(_intake_variants(item, main_product), start=1):
                    stock_items = v.get("tops") or []
                    if (not _row_label(v)
                            and not (v.get("sku") or "").strip() and not stock_items):
                        continue
                    target = _intake_variant_wp(
                        warehouse, main_product, base_name, v, idx, seen_skus,
                        rates=cost_rates,
                    )
                    wp = target["wp"]

                    # Our own rolls coming back as this variant keep their
                    # record; only the others are new stock.
                    back = ([t for t in stock_items if receipt.roll_for(t.get("barcode"))]
                            if receipt is not None else [])
                    added_qty, new_roll_ids = _add_stock_to_variant(
                        wp, [t for t in stock_items if t not in back],
                        _item_minter(main_product, mint), user,
                        notes_supplier=account_name,
                    )
                    if receipt is not None:
                        from accounting.processing import return_roll
                        receipt.came_in.extend(new_roll_ids)
                        for t in back:
                            qty = _safe_decimal(t.get("qty"))
                            if qty is None or qty <= 0:
                                continue
                            return_roll(receipt, receipt.roll_for(t.get("barcode")), wp, qty,
                                        user=user, unit_cost=target["cost_usd"])
                            added_qty += qty
                    if new_roll_ids:
                        created["barcodes"].extend(
                            WarehouseProductItem.objects
                            .filter(pk__in=new_roll_ids, barcode__isnull=False)
                            .order_by("id")
                            .values_list("barcode", flat=True)
                        )
                    created["tops"] += len(new_roll_ids)

                    cat_variant_obj = _intake_catalog_link(
                        wp, target, main_product, base_name, _row_barcode(v), warnings)
                    _intake_note_supplier(
                        current_account_obj, cat_variant_obj, v, target,
                        invoice.date if invoice is not None else timezone.localdate())
                    created["variants"] += 1
                    created["variant_skus"].append(target["sku"])

                    # Purchase-invoice line — only for stock actually added
                    # in THIS request (added_qty), never the product's full
                    # roll total, so re-adding to an existing SKU doesn't
                    # re-bill previous intakes.
                    if added_qty > 0:
                        price = target["price"]
                        purchase_lines.append({
                            "description": target["wp_name"],
                            "quantity": added_qty,
                            "unit": main_product.unit,
                            "unit_price": price if (price and price > 0) else Decimal("0"),
                            "currency": target["currency"],
                            "product": main_product,
                            "variant": cat_variant_obj,
                            "stock_item_ids": new_roll_ids,
                        })

                created_list.append(created)

            # Our rolls that went out and did not come back were used up in
            # the work; what they were worth is spread over what came in.
            if receipt is not None:
                from accounting.processing import settle
                try:
                    settled = settle(receipt, user=user)
                except ProcessingError as exc:
                    raise IntakeError({"success": False, "error": str(exc)}, status=400)
                for touched_wp in settled:
                    _recount_wp(touched_wp)
                    _resync_wp_catalog(touched_wp)
                for line in receipt.lines.values():
                    if line.from_product is not None:
                        _recount_wp(line.from_product)
                        _resync_wp_catalog(line.from_product)
    except IntakeError:
        raise
    except Exception as exc:
        import traceback
        traceback.print_exc()
        raise IntakeError({"success": False, "error": _gettext("Save error: %(error)s") % {"error": exc}}, status=500)

    # ── Alış faturası (purchase invoice) — the intake above IS a
    # purchase: we now owe this account for the goods, across every
    # product in the batch. Posted to the CHOSEN current account as ONE received
    # purchase invoice so the alım shows up in the invoice list
    # (type=purchase) and the current account statement links straight back to it.
    # Best-effort: a bookkeeping hiccup must never roll back the physical
    # stock that was just added.
    purchase_info = None
    if purchase_lines:
        try:
            from accounting.services_accounts import create_purchase_invoice_for_intake
            from accounting.services_accounts import (
                convert_lines_to_currency, invoice_currency_for,
            )
            # One invoice, one currency. A line priced in anything else is
            # restated into the account's currency HERE, at the rate the
            # receipt showed the operator — not summed in as though the
            # numbers already matched.
            billed_lines = convert_lines_to_currency(
                purchase_lines, invoice_currency_for(current_account_obj),
                rates=data.get("rates"), on_date=None,
            )
            inv = create_purchase_invoice_for_intake(
                current_account_obj, billed_lines, member=member, user=user,
                invoice=invoice,
            )
            purchase_info = {
                "invoice_id": inv.pk,
                "number": inv.display_number,
                "total": float(inv.total or 0),
                "currency": inv.currency.code,
            }
            from accounting.purchase_audit import log_purchase
            if invoice is None:
                log_purchase(inv, "created", user=user,
                             new=_gettext("received into %(warehouse)s") % {"warehouse": warehouse.name})
            else:
                log_purchase(inv, "status", field="status", old="ordered", new=inv.status, user=user)
            for old_sku, new_sku in renamed:
                log_purchase(inv, "item_updated", field="sku", item_label=new_sku,
                             old=old_sku, new=new_sku, user=user)
            # Link each physical stock item back to the invoice line it was
            # received against — items are created in the same order
            # as purchase_lines, so zipping by line_no is exact.
            inv_items = list(inv.items.order_by("line_no"))
            # purchase_lines, not billed_lines: same order and count, and
            # stock_item_ids is carried through the conversion untouched either way.
            for line, item in zip(purchase_lines, inv_items):
                stock_item_ids = line.get("stock_item_ids") or []
                if stock_item_ids:
                    WarehouseProductItem.objects.filter(pk__in=stock_item_ids).update(
                        purchase_invoice_item=item
                    )
            from accounting.signals_ledger import post_purchase_again
            post_purchase_again(inv)
            if not any(l["unit_price"] > 0 for l in purchase_lines):
                from django.utils.translation import gettext as _t
                warnings.append(_t(
                    "The purchase invoice was created with a total of 0 — no "
                    "price was entered. You can edit the invoice from the "
                    "account page."
                ))
        except Exception as exc:
            if invoice is not None:
                # Confirming an order: the caller wraps this in a transaction,
                # so a bookkeeping failure must abort the whole confirm rather
                # than leave stock standing against a still-draft order (which
                # a second confirm would then duplicate).
                raise IntakeError(
                    {"success": False,
                     "error": _gettext("The purchase invoice could not be saved: %(error)s") % {"error": exc}}, status=500)
            warnings.append(_gettext("Stock was added but the purchase invoice could not be created: %(error)s")
                            % {"error": exc})

    # Hold what arrived for the customer it was bought for. A hold that
    # can't be made is a warning — the goods are in either way, and can
    # still be picked for the order by hand.
    # Reported through `order_hold`, which the receiving views turn into a
    # message on the page the user lands on — the form only logs warnings.
    held = []
    order_hold = None
    if for_order is not None and purchase_info is not None:
        from django.utils.translation import gettext as _t
        from accounting.models import Invoice as _Invoice
        from .order_purchases import hold_received_rolls
        number = for_order.order_number or for_order.pk
        try:
            with transaction.atomic():
                held = hold_received_rolls(
                    _Invoice.objects.select_related("for_order")
                    .get(pk=purchase_info["invoice_id"]),
                    user=user)
        except Exception as exc:
            order_hold = ("warning", _t(
                "The rolls could not be reserved for order %(number)s: %(error)s")
                % {"number": number, "error": exc})
        else:
            if held:
                order_hold = ("success", _t(
                    "%(count)s rolls reserved for order %(number)s.")
                    % {"count": len(held), "number": number})
            else:
                order_hold = ("warning", _t(
                    "Nothing was reserved for order %(number)s — none of the received "
                    "rolls match a line of it.")
                    % {"number": number})
        warnings.append(order_hold[1])
        # The customer's bill was held back while this purchase was on its
        # way (post_order_movement). Now it is in, so post it — unless
        # another purchase for the same order is still to come.
        from accounting.services_accounts import post_order_movement
        post_order_movement(for_order, member=member)

    return {
        "created": created_list,
        "warnings": warnings,
        "prefix": prefix,
        "purchase": purchase_info,
        "held_for_order": [
            {"barcode": h["barcode"], "quantity": float(h["quantity"])} for h in held
        ],
        "order_hold": order_hold,
    }


@method_decorator(login_required, name='dispatch')
class WarehouseManualAdd(View):
    """Create one or more brand-new (un-labelled) products straight into the
    warehouse in a SINGLE atomic submit. A delivery often contains several
    unrelated products, not just variants of one — the whole batch is built
    on one goods-receipt page and posted here as ONE request; if any product in the batch
    is invalid, nothing in the batch is saved.

    Each product = ONE main product (group) → its VARIANTS → each variant's
    TOPS (rolls), every stock item getting an auto-generated, globally-unique
    barcode whose prefix is the supplier's consonants ("Kızılırmak" →
    KZL000001). Unit-agnostic so it fits fabric (m), bedding (pcs), etc.

    JSON body:
      {
        "current_account_id": 163,                   # REQUIRED → barcode prefix + alım
        "barcode_prefix": "KZL",          # optional explicit override
        "unit": "m",                     # legacy batch-wide unit, used by a
                                          # product that names none
        "products": [
          {
            "main_product": {"mode": "new"|"existing", "id": 12,
                              "name": "GREK", "sku": "GREK"},
            "unit": "m",                 # m | piece | kg | pack
            "pack_type": "roll",          # roll | box | bale | bag | bundle | pallet
            "has_variants": true,
            "variants": [
              {"name": "Beyaz", "sku": "GREK-BEYAZ",
               "tops": [{"qty": 160}, {"qty": 150}]}
            ]
          }
        ]
      }
    """

    def post(self, request, pk):
        from accounting.views_purchase import can_confirm_purchase

        # Receiving in one step is the same act as confirming an order —
        # stock in, debt posted — so it answers to the same permission.
        # Without it a purchase can still be written down as an order.
        if not can_confirm_purchase(request.user):
            return JsonResponse(
                {"success": False,
                 "error": _gettext("You don't have goods-receipt permission — save the order "
                                   "and ask someone authorised to confirm it.")}, status=403)

        warehouse = get_object_or_404(Warehouse, pk=pk)
        if warehouse.is_combined:
            # Virtual view — receiving goods must target a real member depot.
            return JsonResponse({"success": False,
                                 "error": _gettext("A combined warehouse is virtual — goods must be received into one of its member warehouses.")}, status=400)
        try:
            data = json.loads((request.body or b"").decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"success": False, "error": _gettext("Invalid data.")}, status=400)

        try:
            result = perform_intake(
                warehouse, data,
                user=request.user if request.user.is_authenticated else None,
                member=getattr(request.user, "member", None),
            )
        except IntakeError as exc:
            return JsonResponse(exc.payload, status=exc.status)
        announce_order_hold(request, result)
        return JsonResponse({"success": True, **result})



def _plain_decimal(value):
    """A Decimal as the form should show it: "30", "3.5" — not "30.00" or
    "3.500000"."""
    if value is None:
        return ""
    text = format(Decimal(value).normalize(), "f")
    return text


def _purchase_variant_label(wp, title):
    """What the goods-receipt form calls a line's variant: the warehouse
    name with the main product's title taken off the front."""
    name = wp.name or ""
    if title and name.startswith(title):
        return name[len(title):].strip()
    return name


def _variant_uses(variant, item=None, *, invoice=None):
    """What carries `variant` besides purchase line `item` — or, for a
    draft purchase that has no lines yet, besides `invoice` itself (None:
    besides nothing) — as short lines the page can list before a rename:
    other purchases' items, items no purchase brought, meters gone out,
    orders other than the one the purchase is bought for, other draft
    purchases naming it, and the website. Empty: the variant is the
    purchase's alone."""
    from collections import Counter
    from django.db.models import TextField
    from django.db.models.functions import Cast
    from accounting.models import Invoice, InvoiceItem
    from .models import OrderItem, OrderStockReservation

    if variant is None:
        return []
    if item is not None:
        invoice = item.invoice
    rolls = list(WarehouseProductItem.objects
                 .filter(product__catalog_variant=variant)
                 .select_related("purchase_invoice_item__invoice"))
    uses = []
    by_doc = Counter(
        r.purchase_invoice_item.invoice.display_number if r.purchase_invoice_item_id else None
        for r in rolls if item is None or r.purchase_invoice_item_id != item.pk)
    for doc, count in sorted(by_doc.items(), key=lambda kv: str(kv[0])):
        uses.append(_gettext("%(count)s item(s) from %(document)s") % {"count": count, "document": doc}
                    if doc else _gettext("%(count)s item(s) with no purchase") % {"count": count})
    # Meters that have left went out under this SKU; the barcodes still
    # name each item, but the paperwork that went with them says the old one.
    out = sum(1 for r in rolls if _roll_meters_out(r) > 0)
    if out:
        uses.append(_gettext("stock has gone out of %(count)s item(s)") % {"count": out})
    lines = InvoiceItem.objects.filter(variant=variant).select_related("invoice")
    if invoice is not None and invoice.pk:
        lines = lines.exclude(invoice_id=invoice.pk)
    for number in sorted({li.invoice.display_number for li in lines
                          if li.invoice.display_number not in by_doc}):
        uses.append(_gettext("purchase or invoice %(number)s") % {"number": number})
    orders = {it.order for it in OrderItem.objects.filter(product_variant=variant)
              .select_related("order")}
    orders |= {h.order for h in OrderStockReservation.objects
               .filter(stock_item__product__catalog_variant=variant, order__isnull=False)
               .select_related("order")}
    for order in sorted(orders, key=lambda o: o.pk):
        if invoice is not None and order.pk == invoice.for_order_id:
            continue
        uses.append(_gettext("order %(number)s (%(status)s)")
                    % {"number": order.order_number or order.pk,
                       "status": order.get_status_display()})
    # A draft purchase names its variants by SKU in its plan.
    drafts = (Invoice.objects.filter(type="purchase", status="ordered")
              .annotate(plan_text=Cast("intake_plan", TextField()))
              .filter(plan_text__icontains=f'"{variant.variant_sku}"'))
    if invoice is not None and invoice.pk:
        drafts = drafts.exclude(pk=invoice.pk)
    for draft in drafts:
        uses.append(_gettext("draft purchase %(number)s") % {"number": draft.display_number})
    if item is None and invoice is not None and variant.product.featured:
        # Renamed on the product page only (_apply_sku_choices), so a
        # draft's row asks rather than renaming it unasked.
        uses.append(_gettext("the website"))
    return uses


def _apply_sku_choices(products_in, *, invoice=None, user=None):
    """Rename the variants the page was told to rename. A row carries
    sku_choice "rename" and rename_from — the SKU of the variant it changes
    — when its values were new for a variant used elsewhere (a received
    line's own) or only added to one (white → white + 320), and the
    person chose to change that variant for everyone rather than make a
    separate one. The variant takes the row's SKU and values; its rows,
    rolls, orders and history stay on it.

    Runs before the rows are resolved, so they find the variant under its
    new SKU. Returns [(old_sku, new_sku)]."""
    from marketing.models import ProductVariant
    from .catalog_sync import _attribute_pairs

    renamed = []
    for p_in in products_in:
        for v in (p_in.get("variants") or []):
            if v.get("sku_choice") != "rename":
                continue
            old_sku = (v.get("rename_from") or "").strip()
            new_sku = (v.get("sku") or "").strip()[:SKU_MAX_LENGTH]
            if not old_sku or not new_sku or old_sku.upper() == new_sku.upper():
                continue
            variant = (ProductVariant.objects.select_related("product")
                       .filter(variant_sku__iexact=old_sku).first())
            taken = ProductVariant.objects.filter(variant_sku__iexact=new_sku).first()
            if variant is None:
                if taken is not None:
                    continue    # renamed already — a draft saved before confirming
                raise IntakeError({"success": False,
                                   "error": str(_lz("This purchase changed while you were editing it — reload the page."))},
                                  status=409)
            if taken is not None:
                raise IntakeError({"success": False,
                                   "error": _gettext("%(sku)s is already used by another variant.")
                                   % {"sku": taken.variant_sku}}, status=409)
            if variant.product.featured:
                raise IntakeError({"success": False,
                                   "error": _gettext("%(sku)s is on the website, so it is renamed on the product page.")
                                   % {"sku": variant.variant_sku}}, status=400)
            _rename_variant(variant, new_sku, invoice=invoice, user=user,
                            attributes=_attribute_pairs(_row_attributes(v), None, None))
            renamed.append((old_sku, variant.variant_sku))
    return renamed


def _rename_variant(variant, new_sku, *, invoice=None, user=None, attributes=None):
    """Give `variant` a new SKU (and, when given, these values), and say so
    on the purchase it was done from. Its warehouse rows follow
    (operating.signals)."""
    from .catalog_sync import set_variant_attributes

    old_sku = variant.variant_sku
    variant.variant_sku = new_sku
    variant.save(update_fields=["variant_sku"])
    if attributes:
        set_variant_attributes(variant, attributes, replace=True)
    if invoice is not None:
        from accounting.purchase_audit import log_purchase
        log_purchase(invoice, "item_updated", field="sku", item_label=new_sku,
                     old=old_sku, new=new_sku, user=user)


def _rename_own_variants(products_in, items, rolls, *, invoice=None, user=None):
    """A received line sent back with a new SKU for its own variant:

    - the variant is the line's alone → renamed in place, no question;
    - it is used elsewhere and the page asked → done in _apply_sku_choices
      ("rename") or left to become a separate variant ("separate");
    - it is used elsewhere and nothing was chosen → refused, so the save
      never guesses between the two.

    A SKU that is another variant's already means the line moves there.
    Runs before the rows are resolved, so everything after sees the new SKU."""
    from marketing.models import ProductVariant

    for p_in in products_in:
        for v in (p_in.get("variants") or []):
            item = items.get(_int_or_none(v.get("invoice_item_id")))
            sku = (v.get("sku") or "").strip()[:SKU_MAX_LENGTH]
            if item is None or not sku or v.get("sku_choice") in ("rename", "separate"):
                continue
            line_rolls = [r for r in rolls.values() if r.purchase_invoice_item_id == item.pk]
            wps = {r.product_id: r.product for r in line_rolls}
            if len(wps) != 1:
                continue
            wp = next(iter(wps.values()))
            variant = wp.catalog_variant
            if (variant is None or sku.upper() == (variant.variant_sku or "").upper()
                    or ProductVariant.objects.filter(variant_sku__iexact=sku).exists()):
                continue
            if _variant_uses(variant, item):
                raise IntakeError(
                    {"success": False,
                     "error": _gettext("%(sku)s is used outside this purchase too — choose on its row "
                                       "whether to rename it for all, or make a separate variant.")
                     % {"sku": variant.variant_sku}}, status=400)
            _rename_variant(variant, sku, invoice=invoice, user=user)
            for r in line_rolls:
                r.product.sku = sku


def _refresh_renamed_rolls(rolls, renamed):
    """The rolls perform_purchase_edit loaded still carry the SKUs their
    rows had; a variant renamed since gave its rows a new one."""
    new_for = {old.upper(): new for old, new in renamed}
    for r in rolls.values():
        new = new_for.get((r.product.sku or "").upper())
        if new:
            r.product.sku = new


def perform_purchase_edit(invoice_pk, warehouse, data, *, user=None, member=None):
    """Apply the goods-receipt form to a purchase that has ALREADY been
    received — all of it, the same form a draft order is edited with.

    `data` is that form's payload (see WarehouseManualAdd), where a variant
    row that is already a line of this purchase carries `invoice_item_id`
    and a roll that already exists carries `stock_item_id`. Anything
    without an id is new and is received exactly the way intake receives
    it. `warehouse` is the one the purchase should now be in.

    What the purchase says is corrected in place, never rebuilt: rolls keep
    their rows (and so their labels, photos, history and holds), lines keep
    theirs, and the posted debt keeps its movement. Specifically:

      account   — the debt moves with it, and so does the invoice if the
                  account keeps its books elsewhere (renumbered there, since
                  numbers run per book). Refused once payments are
                  allocated to the purchase: they belong to the old account.
      warehouse — the rolls move there, as a warehouse-to-warehouse move
                  would move them. Used-up rolls stay where they went out
                  from. Never across books, same as that move.
      a line    — renaming it renames its variant; a different variant or
                  main product moves its rolls onto that one; a new price
                  is what those rolls cost.
      a roll    — its length and barcode are corrected with the same rules
                  as the roll edit, holds trimmed to fit. Its line's
                  quantity moves by the same meters, and by nothing else: a
                  roll re-measured or cut on the warehouse page since
                  doesn't change what the supplier billed.
      removed   — a roll no longer listed is deleted, a line with nothing
                  left goes with it.

    Two things stay out of reach, because an order depends on them: a roll
    reserved for an order can't be removed, or turned into another variant.
    A roll meters have already gone out of is further out of reach: its
    length, barcode and variant are that shipment's or stock-out's record,
    and it can't be removed either.

    Returns {"invoice", "warnings", "reservations_trimmed"}. Raises
    IntakeError, having written nothing.
    """
    from datetime import timedelta
    from django.db import transaction
    from accounting.models_accounts import CurrentAccountSettings, Invoice
    from accounting.services_accounts import (
        MixedCurrencyError, _currency_by_code, convert_lines_to_currency,
        invoice_currency_for, mark_as_supplier, sync_purchase_invoice_items,
    )
    from accounting.views_purchase import _parse_date

    products_in = data.get("products")
    if not isinstance(products_in, list) or not products_in:
        raise IntakeError({"success": False, "error": _gettext("There must be at least one product.")}, status=400)

    with transaction.atomic():
        invoice = (Invoice.objects.select_for_update()
                   .filter(pk=invoice_pk, type="purchase").first())
        if invoice is None:
            raise IntakeError({"success": False, "error": _gettext("Purchase not found.")}, status=404)
        if invoice.status == "cancelled":
            raise IntakeError({"success": False, "error": _gettext("A cancelled purchase can't be edited.")}, status=400)
        if invoice.status == "ordered":
            raise IntakeError(
                {"success": False,
                 "error": str(_lz("This purchase is still an order — save it as an order instead."))},
                status=400)
        # Its lines are what another book gave up, at that book's cost; a
        # new price or a removed roll here would leave the two books
        # disagreeing about one event.
        from accounting.services_stock_transfer import live_transfer_of
        transfer = live_transfer_of(invoice)
        if transfer is not None:
            raise IntakeError(
                {"success": False,
                 "error": _gettext("This purchase is stock transfer %(number)s from %(book)s — "
                                   "undo the transfer instead of editing it.")
                 % {"number": transfer.number, "book": transfer.from_book.name}},
                status=400)
        # Its work lines changed rolls' variants and costs; this form
        # corrects goods, and would not put those back.
        if invoice.processing_lines.exists():
            raise IntakeError(
                {"success": False,
                 "error": _gettext("This purchase sent our rolls to be worked on — undo its "
                                   "receipt to change it, then receive it again.")},
                status=400)

        old_account = invoice.current_account
        account = _intake_account(data)
        from accounting.purchase_charges import (
            ChargeError, parse_charges, post_charges, save_charges,
        )
        try:
            charges = parse_charges(data, account)
        except ChargeError as exc:
            raise IntakeError({"success": False, "error": str(exc)}, status=400)
        _intake_check_supplier_skus(products_in, account)
        account_changed = account.pk != old_account.pk
        if account_changed and invoice.allocations.exists():
            raise IntakeError(
                {"success": False,
                 "error": str(_lz("Payments are allocated to this purchase, so it can't move to "
                                  "another account. Take the allocations off first."))},
                status=400)

        rolls = {
            r.pk: r for r in (WarehouseProductItem.objects
                              .select_for_update(of=("self",))
                              .filter(purchase_invoice_item__invoice=invoice)
                              .select_related("product", "product__warehouse"))
        }
        items = {it.pk: it for it in invoice.items.all()}
        # Which products each line's rolls sat on BEFORE this edit — a line
        # landing somewhere new is what needs its catalog link, and a line
        # that never had rolls is not measured by them.
        line_wps_before = {}
        # What each line's rolls measured BEFORE this edit. A line's
        # quantity is what the supplier billed; it moves only by what this
        # form changes about its rolls. Rebuilding it from their lengths
        # quietly billed the supplier for whatever the warehouse had since
        # re-measured or cut off — invoice 117 lost the 4 m cut for samples.
        line_meters_before = {}
        for r in rolls.values():
            line_wps_before.setdefault(r.purchase_invoice_item_id, set()).add(r.product_id)
            line_meters_before[r.purchase_invoice_item_id] = (
                line_meters_before.get(r.purchase_invoice_item_id, Decimal("0"))
                + (r.quantity or Decimal("0")))

        _refresh_renamed_rolls(rolls, _apply_sku_choices(products_in, invoice=invoice, user=user))
        _rename_own_variants(products_in, items, rolls, invoice=invoice, user=user)

        prefix = _intake_prefix(data, account.name)
        _intake_check_rates(products_in, account, data.get("rates"))
        _intake_check_prices(products_in)
        resolved = _intake_resolve_products(
            products_in, prefix,
            own_product_ids={it.product_id for it in items.values() if it.product_id},
            default_unit=data.get("unit"))
        _intake_check_described(products_in)
        _intake_check_lookalikes(resolved)
        manual_codes = _intake_typed_barcodes(
            products_in, current_barcodes={pk: r.barcode for pk, r in rolls.items()})
        _intake_variant_barcodes(products_in)

        # ── Every id the form names must be this purchase's own, once. ──
        named_items, named_rolls = set(), set()
        # A roll meters have already left is part of that delivery's record:
        # its length, its label and its being on this purchase at all. A
        # shorter length is refused anyway (_set_roll_length), but a longer
        # one quietly put back stock nobody has.
        history_changed = []
        for card in resolved:
            rows = card["variants_in"] if card["has_variants"] else card["variants_in"][:1]
            for v in rows:
                if v.get("invoice_item_id") not in (None, ""):
                    item_id = _int_or_none(v.get("invoice_item_id"))
                    if item_id not in items or item_id in named_items:
                        raise IntakeError(
                            {"success": False,
                             "error": str(_lz("This purchase changed while you were editing it — reload the page."))},
                            status=409)
                    named_items.add(item_id)
                for t in (v.get("tops") or []):
                    if t.get("stock_item_id") in (None, ""):
                        continue
                    roll_id = _int_or_none(t.get("stock_item_id"))
                    if roll_id not in rolls or roll_id in named_rolls:
                        raise IntakeError(
                            {"success": False,
                             "error": str(_lz("This purchase changed while you were editing it — reload the page."))},
                            status=409)
                    qty = _safe_decimal(t.get("qty")) or Decimal("0")
                    if qty > 0:
                        named_rolls.add(roll_id)
                    roll = rolls[roll_id]
                    code = (t.get("barcode") or "").strip()
                    if qty > 0 and _roll_meters_out(roll) > 0 and (
                            qty != roll.quantity
                            or (code and code.upper() != (roll.barcode or "").upper())):
                        history_changed.append(roll)

        # ── Rolls the form no longer lists are removed — unless an order
        # holds them. Locked + checked INSIDE this transaction, so a
        # packer's concurrent scan can't slip a fresh hold onto a roll
        # between "check" and "delete". ──
        removed = [r for pk, r in rolls.items() if pk not in named_rolls]
        history_changed += [r for r in removed if _roll_meters_out(r) > 0]
        if history_changed:
            raise IntakeError({
                "success": False,
                "error": str(_lz("Meters have already gone out of these rolls, so their length and "
                                 "barcode can't change and they can't be removed. Correct the "
                                 "shipment or stock-out first.")),
                "blocked": [{"barcode": r.barcode} for r in history_changed],
            }, status=422)
        blockers = [
            {"barcode": r.barcode,
             "order_ids": list(r.reservations.values_list("order_id", flat=True).distinct())}
            for r in removed if r.reservations.exists()
        ]
        if blockers:
            from .order_purchases import rolls_on_orders
            raise IntakeError({
                "success": False,
                "error": _gettext("Rolls you removed are on an order — %(rolls)s. Take them "
                                  "off the order first, then delete them.")
                % {"rolls": rolls_on_orders([r for r in removed if r.reservations.exists()])},
                "blocked": blockers,
            }, status=422)

        touched = {}      # wp.pk → wp: recounted and re-synced at the end
        for roll in removed:
            touched[roll.product_id] = roll.product
            StockMovement.objects.create(
                product=roll.product, stock_item=None, movement_type="adjustment",
                quantity=-(roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity),
                reason="Purchase edit — stock item removed",
                reference=roll.barcode, created_by=user,
            )
            roll.delete()

        # ── The document itself ──
        billing = invoice_currency_for(account)
        order_date = _parse_date(data.get("date")) or invoice.date
        posted_on = invoice.posting_date
        invoice.current_account = account
        if account_changed and account.book_id != invoice.book_id:
            # Numbers run per book, so the one it had could already belong
            # to a document over there.
            invoice.book = account.book
            invoice.number = (CurrentAccountSettings.for_book(account.book)
                              .next_invoice_number(series=invoice.series or "PUR"))
        invoice.date = order_date
        # The supplier is charged on the day the goods came in, and the
        # term runs from there. A purchase received before that day was
        # recorded has no received date and stays on its order date.
        if "received_on" in data:
            invoice.received_on = _parse_date(data.get("received_on")) or invoice.received_on
        if account_changed or invoice.posting_date != posted_on:
            invoice.due_date = invoice.posting_date + timedelta(days=account.payment_term_days or 30)
        if "delivery_date" in data:
            invoice.delivery_date = _parse_date(data.get("delivery_date"))
        if "notes" in data:
            invoice.notes = (data.get("notes") or "")[:2000]
        invoice.currency = _currency_by_code(billing)
        invoice.intake_warehouse = warehouse
        # Still the record of what was received — now as corrected. Its
        # sale prices are the order's (one per item, set on the order).
        from .order_purchases import align_plan_sale_prices, order_bought_for
        align_plan_sale_prices(data, order_bought_for(invoice))
        invoice.intake_plan = data
        invoice.save()

        # ── The lines ──
        cost_rates = _PurchaseRates(billing, data.get("rates"))
        warnings, trimmed, line_updates = [], [], []
        # Rolls whose cost this edit changes, for the re-posting at the end.
        repriced_roll_ids = set()
        line_wps = {}
        for card in resolved:
            main_product = _intake_main_product(card, prefix, invoice=invoice)
            base_name = card["base_name"]
            seen_skus = set()
            for idx, v in enumerate(_intake_variants(card, main_product), start=1):
                tops = [t for t in (v.get("tops") or [])
                        if (_safe_decimal(t.get("qty")) or Decimal("0")) > 0]
                item = items.get(_int_or_none(v.get("invoice_item_id")))
                if (item is None and not _row_label(v)
                        and not (v.get("sku") or "").strip() and not tops):
                    continue

                price, currency = _purchase_price(v)
                try:
                    billed = convert_lines_to_currency(
                        [{"description": "", "unit_price": price if (price and price > 0) else Decimal("0"),
                          "currency": currency}],
                        billing, rates=data.get("rates"), on_date=None)[0]
                except MixedCurrencyError as exc:
                    raise IntakeError({"success": False, "error": str(exc)}, status=400)

                if item is not None and not tops:
                    # Nothing on it now. A line whose rolls were all taken
                    # off goes with them; one that never had rolls isn't
                    # measured by them, so only what is written on it changes.
                    had_rolls = bool(line_wps_before.get(item.pk))
                    line_updates.append({
                        "invoice_item_id": item.pk,
                        "quantity": Decimal("0") if had_rolls else item.quantity,
                        "unit": main_product.unit, "unit_price": billed["unit_price"],
                    })
                    continue

                target = _intake_variant_wp(
                    warehouse, main_product, base_name, v, idx, seen_skus,
                    rates=cost_rates, take_price=False,
                )
                wp = target["wp"]
                touched[wp.pk] = wp
                landed_here = item is None or wp.pk not in line_wps_before.get(item.pk, set())

                line_roll_ids = []
                for t in tops:
                    if t.get("stock_item_id") in (None, ""):
                        continue
                    roll = rolls[_int_or_none(t.get("stock_item_id"))]
                    line_roll_ids.append(roll.pk)

                    # A roll worked on since this purchase brought it in is
                    # the variant the work made it; correcting the purchase
                    # doesn't take that back.
                    worked_on = (roll.product_id != wp.pk and roll.processing_history
                                 .filter(received_at__isnull=False).exists())
                    if roll.product_id != wp.pk and not worked_on:
                        source = roll.product
                        same_variant = (source.sku or "").upper() == (wp.sku or "").upper()
                        if source.warehouse.accounting_book_id != warehouse.accounting_book_id:
                            raise IntakeError(
                                {"success": False,
                                 "error": str(_lz("A purchase can't move to a warehouse that belongs to "
                                                  "another book — the rolls would change owner with no "
                                                  "entry in either ledger.")),
                                 "cross_book": True},
                                status=400)
                        if not same_variant and _roll_meters_out(roll) > 0:
                            raise IntakeError({
                                "success": False,
                                "error": str(_lz("Meters have already gone out of this roll as the "
                                                 "variant it is, so it can't become a different one.")),
                                "blocked": [{"barcode": roll.barcode}],
                            }, status=422)
                        if not same_variant and roll.reservations.exists():
                            raise IntakeError({
                                "success": False,
                                "error": str(_lz("This roll is reserved for an order, so it can't become "
                                                 "a different variant. Fix that order first.")),
                                "blocked": [{
                                    "barcode": roll.barcode,
                                    "order_ids": list(roll.reservations
                                                      .values_list("order_id", flat=True).distinct()),
                                }],
                            }, status=422)
                        # A used-up roll records where its stock went out
                        # from; a warehouse correction doesn't rewrite that.
                        if not (same_variant and roll.status == "consumed"):
                            touched[source.pk] = source
                            if same_variant:
                                reasons = (f"Transferred to {warehouse.name}",
                                           f"Transferred from {source.warehouse.name}")
                            else:
                                reasons = (f"Purchase {invoice.display_number} corrected — now {wp.sku}",
                                           f"Purchase {invoice.display_number} corrected — was {source.sku}")
                            _move_roll(roll, wp, user=user,
                                       reason_out=reasons[0], reason_in=reasons[1])

                    fields = []
                    old_full = roll.quantity or Decimal("0")
                    old_remaining = (roll.quantity_remaining
                                     if roll.quantity_remaining is not None else old_full)
                    try:
                        length_changed = _set_roll_length(roll, _safe_decimal(t.get("qty")))
                    except RollLengthError as exc:
                        raise IntakeError(
                            {"success": False, "error": f"{roll.barcode or roll.pk}: {exc}"},
                            status=400)
                    if length_changed:
                        fields += ["quantity", "quantity_remaining", "status"]
                    code = (t.get("barcode") or "").strip()
                    if code and code.upper() != (roll.barcode or "").upper():
                        roll.barcode = code
                        fields.append("barcode")
                    # A payload from before the field leaves the weight be.
                    if "weight_kg" in t and _label_kg(t["weight_kg"]) != roll.weight_kg:
                        roll.weight_kg = _label_kg(t["weight_kg"])
                        fields.append("weight_kg")
                    if fields:
                        roll.save(update_fields=fields)
                    if length_changed:
                        touched[roll.product_id] = roll.product
                        StockMovement.objects.create(
                            product=roll.product, stock_item=roll, movement_type="adjustment",
                            quantity=(roll.quantity - old_full),
                            reason=(f"Roll length corrected on purchase {invoice.display_number} "
                                    f"({old_full:.2f} → {roll.quantity:.2f})"),
                            reference=roll.barcode or f"Roll #{roll.pk}", created_by=user,
                        )
                        trimmed.extend(_clamp_reservations_to_roll(roll, user=user))
                        _grow_whole_roll_hold(roll, old_remaining, user=user)

                new_tops = [t for t in tops if t.get("stock_item_id") in (None, "")]
                if new_tops:
                    mint = _barcode_minter(_barcode_prefix_from_existing(wp, prefix),
                                           reserved=manual_codes)
                    _added, new_roll_ids = _add_stock_to_variant(
                        wp, new_tops, _item_minter(main_product, mint), user,
                        notes_supplier=account.name, unit_cost=target["cost_usd"],
                    )
                    line_roll_ids += new_roll_ids

                if landed_here:
                    _intake_catalog_link(wp, target, main_product, base_name, _row_barcode(v), warnings)
                elif wp.catalog_variant_id:
                    _set_variant_barcode(wp.catalog_variant, main_product, _row_barcode(v))
                _intake_note_supplier(
                    account, wp.catalog_variant if wp.catalog_variant_id else None,
                    v, target, invoice.date)

                price_changed = item is None or billed["unit_price"] != item.unit_price
                if price_changed and price and price > 0 and line_roll_ids:
                    # What these rolls cost is what this purchase says they
                    # cost — a corrected price is the one that was paid,
                    # with its share of the purchase's charges on top.
                    WarehouseProductItem.objects.filter(pk__in=line_roll_ids).update(
                        unit_cost_base=target["cost_usd"] + F("charges_per_unit"))
                    if item is not None:
                        repriced_roll_ids.update(line_roll_ids)
                    # The product's last-purchase price follows too, unless a
                    # later delivery has already moved it on.
                    if not wp.stock_items.filter(pk__gt=max(line_roll_ids)).exists():
                        _take_purchase_price(wp, price, currency,
                                             target["cost_usd"], target["cost_try"])

                renamed = False
                if not landed_here and not target["created"]:
                    if isinstance(v.get("attributes"), list):
                        # A row with attribute fields is renamed when its
                        # values change — not when their stored spelling
                        # ("dark_cream") differs from the name it was
                        # received under ("KOYU KREM").
                        from .catalog_sync import set_variant_attributes, variant_attributes
                        variant = wp.catalog_variant
                        if frozenset(target["attributes"]) != frozenset(variant_attributes(variant)):
                            if variant is not None and not variant.product.featured:
                                set_variant_attributes(variant, target["attributes"], replace=True)
                            renamed = True
                    elif target["name"] != _purchase_variant_label(wp, main_product.title):
                        renamed = True
                    if renamed:
                        wp.name = target["wp_name"]
                        wp.save(update_fields=["name", "updated_at"])

                meters_now = sum(
                    WarehouseProductItem.objects.filter(pk__in=line_roll_ids)
                    .values_list("quantity", flat=True),
                    Decimal("0"))
                if item is None:
                    quantity = meters_now
                else:
                    quantity = max(Decimal("0"), item.quantity + meters_now
                                   - line_meters_before.get(item.pk, Decimal("0")))
                update = {
                    "invoice_item_id": item.pk if item is not None else None,
                    "product": main_product, "variant": wp.catalog_variant,
                    "unit": main_product.unit, "unit_price": billed["unit_price"],
                    "quantity": quantity, "new_roll_ids": line_roll_ids,
                }
                if landed_here or price_changed or renamed:
                    # billed carries the conversion note when there was one.
                    update["description"] = target["wp_name"] + billed["description"]
                line_updates.append(update)
                line_wps[wp.pk] = wp

        sync_purchase_invoice_items(invoice, line_updates, member=member)
        # A line the form dropped altogether: its rolls went above.
        kept_items = {u["invoice_item_id"] for u in line_updates if u["invoice_item_id"]}
        for it in items.values():
            if it.pk not in kept_items:
                it.delete()

        for wp in touched.values():
            _recount_wp(wp)
            _resync_wp_catalog(wp)

        invoice.refresh_from_db()
        invoice.recompute_payment(save=True)
        movement = invoice.posted_movement
        if movement is not None and (movement.current_account_id != invoice.current_account_id
                                     or movement.book_id != invoice.book_id):
            movement.current_account = invoice.current_account
            movement.book = invoice.book
        invoice.resync_posted_movement(user=user)
        if account_changed:
            old_account.recompute_balance(save=True)
            mark_as_supplier(account)

        # A corrected price is what the goods cost all along, including the
        # meters that have already left. Those were taken out of stock at
        # the old price when they shipped, and the purchase has just put the
        # whole difference into 1300 — so without this the part belonging to
        # goods already gone would sit in stock for ever, and their cost of
        # goods sold (or sample, or loss) would stay at a price nobody paid.
        # Re-posting replaces each entry with the same one at the new cost;
        # a movement that posts nothing still posts nothing.
        #
        # Corrected there and then, whenever the goods left — the same as
        # the purchase's own entry, which is replaced on every save. No
        # period is held apart: the books are corrected in place throughout
        # (services_posting.unpost), and this follows them.
        if repriced_roll_ids:
            from accounting.signals_ledger import post_bulk_stock_movements
            post_bulk_stock_movements(list(
                StockMovement.objects.filter(stock_item_id__in=repriced_roll_ids)
                .select_related("stock_item__purchase_invoice_item",
                                "product__warehouse__accounting_book")))

        # What bringing it cost, spread again over the goods as they now are.
        try:
            save_charges(invoice, charges)
            post_charges(invoice, user=user)
        except ChargeError as exc:
            raise IntakeError({"success": False, "error": str(exc)}, status=400)

    return {"invoice": invoice, "warnings": warnings, "reservations_trimmed": trimmed}


def received_purchase_products(invoice):
    """A received purchase as the goods-receipt form's products: one card per
    main product, one row per line, each row's rolls with their ids, holds
    and what has gone out of them. Returns (products, unit). What the edit
    form loads, and what undoing the receipt turns back into its plan."""
    from django.db.models import Exists, OuterRef, Prefetch
    from .catalog_sync import variant_attributes
    from .models import OrderStockReservation

    rolls_qs = (WarehouseProductItem.objects
                .select_related("product", "product__catalog_variant__product")
                .annotate(is_locked=Exists(
                    OrderStockReservation.objects.filter(stock_item=OuterRef("pk"))))
                # Oldest first, the order a shorter length trims them in
                # (_clamp_reservations_to_roll), so the page can name who
                # loses meters before the save rather than after.
                .prefetch_related(Prefetch(
                    "reservations", to_attr="live_holds",
                    queryset=(OrderStockReservation.objects.filter(consumed=False)
                              .select_related("order").order_by("created_at", "id"))))
                .order_by("id"))
    items = list(
        invoice.items.select_related("product")
        .prefetch_related(Prefetch("warehouse_stock_items", queryset=rolls_qs))
        .order_by("line_no")
    )

    from marketing.models import SupplierItem
    supplier_skus = dict(
        SupplierItem.objects.filter(current_account_id=invoice.current_account_id)
        .values_list("variant_id", "supplier_sku"))
    from .order_purchases import order_sale_prices
    sale_prices = order_sale_prices(invoice)

    groups = {}
    order = []
    for it in items:
        rolls = list(it.warehouse_stock_items.all())
        # The line's own variant first: a roll of it sent to be worked on
        # since stands on another variant now (accounting.processing),
        # which says nothing about what this line bought.
        wp = next((r.product for r in rolls
                   if it.variant_id and r.product.catalog_variant_id == it.variant_id),
                  rolls[0].product if rolls else None)
        # A line saved before it had a product still has a variant that
        # does — without it the card would come back as a NEW product,
        # and saving would mint one.
        product = it.product or (wp.catalog_variant.product
                                 if wp is not None and wp.catalog_variant_id else None)
        key = product.pk if product else f"item{it.pk}"
        if key not in groups:
            groups[key] = {
                "main_product": ({"mode": "existing", "id": product.pk,
                                  "title": product.title, "sku": product.sku or ""}
                                 if product else
                                 {"mode": "new", "name": it.description, "sku": ""}),
                "category_id": product.category_id if product else None,
                "unit": it.unit,
                **(_product_facts(product, invoice) if product else {}),
                "has_variants": True,
                "variants": [],
            }
            order.append(key)
        title = product.title if product else it.description
        uses = (_variant_uses(wp.catalog_variant, it)
                if wp is not None and wp.catalog_variant_id else [])
        groups[key]["variants"].append({
            "invoice_item_id": it.pk,
            "name": _purchase_variant_label(wp, title) if wp is not None else it.description,
            "attributes": [{"name": n, "value": val} for n, val in variant_attributes(
                wp.catalog_variant if wp is not None and wp.catalog_variant_id else None)],
            "sku": (wp.sku or "") if wp is not None else "",
            # The variant is this line's alone, so a change to its
            # values may rename it (see _rename_own_variants).
            "sku_follows": (wp is not None and wp.catalog_variant_id is not None
                            and len({r.product_id for r in rolls}) == 1 and not uses),
            # What else carries it, for the row to list when its values
            # change and it asks whether to rename it for all of them.
            "sku_uses": uses,
            "supplier_sku": supplier_skus.get(
                wp.catalog_variant_id if wp is not None else None, ""),
            # Goods sold by count: the code on every piece of the variant.
            "barcode": ((wp.catalog_variant.variant_barcode or "")
                        if wp is not None and wp.catalog_variant_id
                        and product is not None and product.sold_by_count else ""),
            "price": _plain_decimal(it.unit_price),
            "sale_price": (_plain_decimal(sale_prices[wp.catalog_variant_id])
                           if wp is not None and wp.catalog_variant_id in sale_prices else ""),
            "currency": invoice.currency.code,
            "tops": [
                {"stock_item_id": r.pk, "qty": _plain_decimal(r.quantity),
                 "weight_kg": (_plain_decimal(r.weight_kg)
                               if r.weight_kg is not None else None),
                 "barcode": r.barcode or "", "locked": bool(r.is_locked),
                 "out": float(_roll_meters_out(r)),
                 "holds": [{"label": str(h.order) if h.order_id else "",
                            "qty": float(h.quantity or 0)} for h in r.live_holds]}
                for r in rolls
            ],
        })

    # Every card is rows of variants: one received as "the product itself",
    # before every variant needed a value, comes back as its one row.
    return [groups[k] for k in order], (items[0].unit if items else "m")


@method_decorator(login_required, name='dispatch')
class WarehousePurchaseEdit(View):
    """Edit a RECEIVED purchase (Invoice(type="purchase")) from the same
    goods-receipt form a draft order is edited with
    (accounts:goods_receipt_edit).

    GET  → the purchase as that form's payload, with the id of every line
           and roll it already has, for the page to rebuild itself from.
    POST → perform_purchase_edit. All-or-nothing.
    """

    def get(self, request, pk, invoice_id):
        from accounting.models import Invoice

        get_object_or_404(Warehouse, pk=pk)
        invoice = get_object_or_404(
            Invoice.objects.select_related("current_account", "currency"),
            pk=invoice_id, type="purchase",
        )
        # The warehouse is checked in the URLconf; the purchase is named
        # by its own id and is its book's.
        from accounting.services_accounts import member_can_use_book
        if not member_can_use_book(getattr(request.user, "member", None), invoice.book):
            raise Http404("No such record.")
        if invoice.status == "cancelled":
            return JsonResponse({"success": False, "error": _gettext("A cancelled purchase can't be edited.")}, status=400)

        products, unit = received_purchase_products(invoice)
        return JsonResponse({
            "success": True,
            "invoice_id": invoice.pk,
            "number": invoice.display_number,
            # The account itself — the panel's picker is keyed on current
            # accounts, and may not list this one (another book, or since
            # deactivated), so its name and prefix come along.
            "current_account_id": invoice.current_account_id,
            "current_account_name": invoice.current_account.name,
            "current_account_prefix": _consonant_prefix(invoice.current_account.name),
            "currency": invoice.currency.code,
            "unit": unit,
            "products": products,
        })

    def post(self, request, pk, invoice_id):
        from accounting.views_purchase import can_confirm_purchase

        # Editing a received purchase adds and removes real stock items and moves
        # what we owe — same permission as receiving one.
        if not can_confirm_purchase(request.user):
            return JsonResponse(
                {"success": False,
                 "error": _gettext("You don't have goods-receipt permission — this purchase can't be edited.")}, status=403)

        # As in get(): the purchase is its book's, whichever warehouse
        # id it is posted under.
        from accounting.models import Invoice
        from accounting.services_accounts import member_can_use_book
        purchase = get_object_or_404(Invoice, pk=invoice_id, type="purchase")
        if not member_can_use_book(getattr(request.user, "member", None), purchase.book):
            raise Http404("No such record.")

        warehouse = get_object_or_404(Warehouse, pk=pk)
        if warehouse.is_combined:
            # Virtual view — receiving goods must target a real member depot.
            return JsonResponse({"success": False,
                                 "error": _gettext("A combined warehouse is virtual — goods must be received into one of its member warehouses.")}, status=400)
        try:
            data = json.loads((request.body or b"").decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"success": False, "error": _gettext("Invalid data.")}, status=400)

        user = request.user if request.user.is_authenticated else None
        try:
            result = perform_purchase_edit(
                invoice_id, warehouse, data,
                user=user, member=getattr(request.user, "member", None),
            )
        except IntakeError as exc:
            return JsonResponse(exc.payload, status=exc.status)
        except Exception as exc:
            # Rolled back with the transaction; said in JSON, as intake says
            # it, because the page can only report what it can parse.
            import traceback
            traceback.print_exc()
            return JsonResponse({"success": False, "error": _gettext("Save error: %(error)s") % {"error": exc}}, status=500)

        invoice = result["invoice"]
        return JsonResponse({
            "success": True,
            "invoice_id": invoice.pk,
            "total": float(invoice.total or 0),
            "warnings": result["warnings"],
            # Named, not counted: an order's reserved figure moving because a
            # purchase was corrected is exactly what has to be told.
            "reservations_trimmed": result["reservations_trimmed"],
        })


@method_decorator(login_required, name='dispatch')
class WarehouseDelete(View):
    def post(self, request, pk):
        warehouse = get_object_or_404(Warehouse, pk=pk)
        if not _is_admin(request.user):
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": _gettext("Only an admin can delete warehouses.")}, status=403)
            messages.error(request, _gettext("Only an admin can delete warehouses."))
            return redirect("operating:warehouse_detail", warehouse.pk)
        name = warehouse.name
        warehouse.delete()
        messages.success(request, f"Warehouse '{name}' deleted")
        return redirect(reverse('operating:warehouse_list'))


# ────────────────────────────────────────────────────────────────────
# Roll scanning — camera-driven OCR of fabric roll labels
# ────────────────────────────────────────────────────────────────────

_LABEL_PROMPT = (
    "This is a photo of a Turkish fabric roll label. Extract these "
    "fields and return ONLY a single JSON object — no commentary, "
    "no markdown fences:\n\n"
    '{"sku": "...", "name": "...", "quantity": 48.5, "barcode": "...", "color": "...", "coupon": "..."}\n\n'
    "Field rules:\n"
    "- sku: the product CODE. Usually an uppercase prefix + zeros + digits "
    "(e.g. 'İPK0000174', 'K24614', 'RK48060RW9', 'K48083İ.G93'). It is "
    "printed on the label, NOT the long number under the barcode.\n"
    "- name: the product/fabric name as printed — typically a model "
    "name + colour (e.g. 'S-LINE 1106 EKRU', 'GREK TÜL'). Do NOT include "
    "the brand name (KARVEN, etc.).\n"
    "- quantity: roll length as a decimal number. Turkish labels write "
    "'25,00 Metre' or '48,5 m' — interpret comma as decimal point, so "
    "'25,00' → 25.0, '48,5' → 48.5. Do not include the unit.\n"
    "- color: the colour/variant text if printed on its own line "
    "(e.g. 'AÇIK KREM', 'EKRU', 'GÜMÜŞ'); else null.\n"
    "- coupon: the value after 'Kupon No' / 'Kupon' if present; else null.\n\n"
    "CRITICAL — Turkish dotted 'İ' vs plain 'I': these are TURKISH labels and "
    "the SKU very often contains the dotted capital 'İ' (a capital I WITH a "
    "dot above it). Real examples: 'K24620İ.G52', 'K25318İ.G38', 'K24828İT', "
    "'K48083İ'. Inspect EVERY I-shaped letter in the SKU: if it has a dot "
    "above it you MUST output 'İ' (Unicode U+0130), NEVER the plain dotless "
    "'I'. Output plain 'I' only when there is clearly no dot. Zoom in mentally "
    "on the top of each vertical stroke. Likewise keep Ş Ğ Ü Ö Ç and the "
    "dotless lowercase 'ı' exactly as printed. Do NOT transliterate or drop "
    "any diacritic.\n"
    "If a field is illegible or absent in THIS image, set it to null. "
    "Do not invent values."
)


# The models that read a label, most accurate first. A scan the first can't
# serve (overloaded, an API error, a refusal, unreadable JSON) is retried on
# the next. Running out of credit stops every Claude model alike, so it is
# not retried here: the dispatcher moves on to the next provider (Gemini).
_CLAUDE_LABEL_MODELS = ("claude-opus-5-5", "claude-haiku-5-5")


def _ocr_label_claude(image_file):
    """Send the label image to Claude and ask it to extract the label's
    fields as JSON (see _LABEL_PROMPT). Returns (raw_text, parsed_dict);
    on error the parsed dict has an "error" key.

    Requires ANTHROPIC_API_KEY env var.
    """
    import base64

    try:
        import anthropic
    except ImportError:
        return "", {"error": "Anthropic SDK not installed (pip install anthropic)"}

    api_key = _env("ANTHROPIC_API_KEY")
    if not api_key:
        return "", {"error": "ANTHROPIC_API_KEY env var not set"}

    try:
        image_file.seek(0)
    except Exception:
        pass
    raw_bytes = image_file.read()
    if not raw_bytes:
        return "", {"error": "Empty image"}

    # Detect media type from the first few bytes.
    media_type = "image/jpeg"
    if raw_bytes[:3] == b"\x89PN" or raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        media_type = "image/png"
    elif raw_bytes[:6] in (b"GIF87a", b"GIF89a"):
        media_type = "image/gif"
    elif raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        media_type = "image/webp"

    content = [
        {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                     "data": base64.b64encode(raw_bytes).decode("ascii")}},
        {"type": "text", "text": _LABEL_PROMPT},
    ]
    client = anthropic.Anthropic(api_key=api_key)
    failures = []
    for model in _CLAUDE_LABEL_MODELS:
        try:
            resp = client.messages.create(
                model=model,
                # Thinking is always on for these models and counts against
                # max_tokens, so leave it room; the answer itself is short.
                max_tokens=16000,
                output_config={"effort": "medium"},
                messages=[{"role": "user", "content": content}],
            )
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            # The key itself is refused: no other Claude model will do better.
            return "", {"error": f"Claude key refused: {e.message}"}
        except anthropic.BadRequestError as e:
            if "credit balance" in str(e.message).lower():
                return "", {"error": f"Claude out of credit: {e.message}"}
            failures.append(f"{model}: {e.message}")
            continue
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            failures.append(f"{model}: {e}")
            continue

        if resp.stop_reason == "refusal":
            failures.append(f"{model}: declined")
            continue
        text_out = "".join(b.text for b in resp.content if b.type == "text")
        parsed = _parse_label_json(text_out)
        if parsed.get("error"):
            failures.append(f"{model}: {parsed['error']}")
            continue
        print(f"[OCR]   claude model={model} tokens in={resp.usage.input_tokens} "
              f"out={resp.usage.output_tokens}", flush=True)
        return text_out, parsed

    return "", {"error": "Claude: " + "; ".join(failures)}


def _parse_label_json(text_out):
    """The label fields from a model's JSON answer, cleaned; an "error" key
    when there is no JSON object in it."""
    import json as _json
    import re as _re

    json_str = text_out.strip()
    if "```" in json_str:
        # Take the first fenced block that holds an object.
        for p in json_str.split("```"):
            if "{" in p:
                json_str = p[4:] if p.startswith("json") else p
                break
    start = json_str.find("{")
    end = json_str.rfind("}")
    if start == -1 or end == -1:
        return {"error": "no JSON in the answer", "sku": None, "name": None, "quantity": None}
    try:
        data = _json.loads(json_str[start:end + 1])
    except Exception:
        return {"error": "malformed JSON in the answer", "sku": None, "name": None, "quantity": None}

    sku = data.get("sku") or None
    if sku:
        sku = _tr_upper(str(sku).strip()) or None
    name = data.get("name") or None
    if name:
        name = str(name).strip() or None
    meters = data.get("quantity")
    try:
        meters = float(meters) if meters is not None else None
    except (TypeError, ValueError):
        meters = None
    barcode = data.get("barcode") or None
    if barcode:
        # Digits only — strip whitespace / punctuation the model may add.
        barcode = _re.sub(r"\D", "", str(barcode)) or None
    color = data.get("color") or None
    if color:
        color = str(color).strip() or None
    coupon = data.get("coupon") or None
    if coupon:
        coupon = str(coupon).strip() or None
    return {"sku": sku, "name": name, "quantity": meters,
            "barcode": barcode, "color": color, "coupon": coupon}


def _ocr_label_gemini(image_file):
    """Send the label image to Gemini Vision and ask it to extract
    {sku, name, meters} as structured JSON. Cheap + fast option.

    Requires GOOGLE_AI_API_KEY env var (the name the storefront uses too);
    asked through marketing.gemini's REST call.
    """
    import json as _json

    from marketing.gemini import GeminiUnavailable, ask_gemini

    if not _env("GOOGLE_AI_API_KEY"):
        return "", {"error": "GOOGLE_AI_API_KEY env var not set"}

    try:
        image_file.seek(0)
    except Exception:
        pass
    raw_bytes = image_file.read()
    if not raw_bytes:
        return "", {"error": "Empty image"}

    media_type = "image/jpeg"
    if raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        media_type = "image/png"
    elif raw_bytes[:6] in (b"GIF87a", b"GIF89a"):
        media_type = "image/gif"
    elif raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        media_type = "image/webp"

    prompt = (
        "This is a photo of a Turkish fabric roll label. Read EXACTLY "
        "what is printed in THIS image — do not invent, do not "
        "remember anything from previous images. Return ONLY a single "
        "JSON object — no commentary, no markdown fences:\n\n"
        '{"sku": "...", "name": "...", "quantity": 48.5, "barcode": "...", "color": "...", "coupon": "..."}\n\n'
        "LABEL STRUCTURE (stock item → bottom):\n"
        "  1. BRAND   (e.g. KARVEN, DEMFIRAT)  ← IGNORE, never extract\n"
        "  2. SKU     (short alphanumeric code)        → goes in 'sku'\n"
        "  3. MODEL   (descriptive product/model name) → goes in 'name'\n"
        "  4. METERS  (length in meters)               → goes in 'quantity'\n"
        "  5. BARCODE (the code under the barcode bars) → goes in 'barcode'\n\n"
        "Field rules:\n"
        "- sku: the short product CODE on the second line (e.g. "
        "'İPK0000174', 'K24614', 'RK48060RW9'). Preserve Turkish "
        "letters (İ, Ş, Ğ, Ç, Ö, Ü). NOT the long barcode, NOT the "
        "brand.\n"
        "- name: the MODEL NAME printed DIRECTLY UNDER the sku. "
        "Examples: 'S-LINE 1106 EKRU', 'KADİFE KREM', 'PANAMA 4500 "
        "GRİ', 'YAĞMUR DAMLASI ANTRASİT', 'POLO-203 / KIRIK BEYAZ'. "
        "Read VERBATIM, exactly as printed. INCLUDE special "
        "characters (- / + & . ' Turkish letters İŞĞÇÖÜ) and any "
        "numbers that are part of the name. DO NOT return the brand "
        "(KARVEN/DEMFIRAT etc.) here — the brand is the FIRST "
        "line and must be skipped. Only return null if there really "
        "is no model line between the sku and the meters/barcode.\n"
        "- quantity: roll length as a decimal number. Turkish labels "
        "write '25,00 Metre' or '48,5 m' — interpret comma as decimal "
        "point ('25,00' → 25.0). No unit.\n"
        "- barcode: the code printed directly under the barcode strip. "
        "ALPHANUMERIC — may have a letter prefix like 'KL055555' or be "
        "all digits like '017400000228'. Copy EXACTLY what is printed, "
        "including any letters at the start. Typically 8 to 16 chars.\n"
        "- color: a colour/variant printed on its own line if present "
        "(e.g. 'AÇIK KREM', 'EKRU', 'GÜMÜŞ'); else null.\n"
        "- coupon: the value after 'Kupon No' / 'Kupon' if present; else null.\n\n"
        "If a field is illegible or absent in THIS image, set it to "
        "null. Do not invent values."
    )

    # The model is marketing.gemini's to pick (GEMINI_MODEL, then its
    # list); a JSON answer is short, but newer models think first and
    # that counts against the output budget.
    try:
        text_out = ask_gemini([(raw_bytes, media_type), prompt], max_output_tokens=2000, timeout=40)
    except GeminiUnavailable as e:
        return "", {"error": f"Gemini call failed: {e}"}

    json_str = text_out.strip()
    if "```" in json_str:
        parts = json_str.split("```")
        for p in parts:
            if "{" in p:
                if p.startswith("json"):
                    p = p[4:]
                json_str = p
                break
    start = json_str.find("{")
    end = json_str.rfind("}")
    if start == -1 or end == -1:
        return text_out, {"error": "Gemini did not return JSON", "sku": None, "name": None, "quantity": None}
    try:
        data = _json.loads(json_str[start:end + 1])
    except Exception:
        return text_out, {"error": "Gemini returned malformed JSON", "sku": None, "name": None, "quantity": None}

    sku = (data.get("sku") or None)
    if sku:
        sku = _tr_upper(str(sku).strip()) or None
    name = (data.get("name") or None)
    if name:
        name = str(name).strip() or None
    meters = data.get("quantity")
    try:
        meters = float(meters) if meters is not None else None
    except (TypeError, ValueError):
        meters = None
    barcode = (data.get("barcode") or None)
    if barcode:
        # Keep alphanumeric (letter prefixes like 'KL055555' are valid).
        import re as _re
        cleaned = _re.sub(r"[^A-Za-z0-9]", "", str(barcode)).upper()
        barcode = cleaned or None
    color = (data.get("color") or None)
    if color:
        color = str(color).strip() or None
    coupon = (data.get("coupon") or None)
    if coupon:
        coupon = str(coupon).strip() or None

    return text_out, {"sku": sku, "name": name, "quantity": meters,
                      "barcode": barcode, "color": color, "coupon": coupon}


def _ocr_label_tesseract(image_file):
    """Tesseract fallback — same return shape as _ocr_label_claude."""
    import os
    import re
    try:
        from PIL import Image, ImageOps
        import pytesseract
    except ImportError as e:
        return "", {"error": f"OCR libraries missing: {e}"}

    custom_cmd = os.environ.get("TESSERACT_CMD")
    if custom_cmd:
        pytesseract.pytesseract.tesseract_cmd = custom_cmd
    else:
        default_win = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        if os.path.exists(default_win):
            pytesseract.pytesseract.tesseract_cmd = default_win

    try:
        img = Image.open(image_file)
        img = ImageOps.exif_transpose(img)
        if max(img.size) < 1200:
            ratio = 1600 / max(img.size)
            img = img.resize(
                (int(img.size[0] * ratio), int(img.size[1] * ratio)),
                Image.LANCZOS,
            )
        img = ImageOps.grayscale(img)
        img = ImageOps.autocontrast(img, cutoff=2)
        try:
            installed_langs = pytesseract.get_languages(config="")
        except Exception:
            installed_langs = []
        lang = "eng+tur" if "tur" in installed_langs else "eng"
        raw = pytesseract.image_to_string(img, lang=lang, config="--psm 6")
    except FileNotFoundError:
        return "", {"error": "Tesseract binary not found"}
    except Exception as e:
        return "", {"error": f"OCR failed: {e}"}

    # ── Parsing ─────────────────────────────────────────────────
    # 1) SKU: alphanumeric, typically 5-15 chars, sometimes with hyphens or dots.
    # 2) Meters: a number followed by 'm' or 'mt' or 'meter' etc.
    # 3) Name: a line that's pure letters + spaces with no digits, longer than 3 chars.
    text = raw or ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    sku = None
    meters = None
    name = None

    # Meters: 48.5 m / 48,5m / 48 meter / LEN 48.5
    meter_pat = re.compile(
        r"(\d{1,3}[.,]?\d{0,2})\s*(m|mt|metre|meters)\b",
        re.IGNORECASE,
    )

    # Pass 1 — explicit SKU/LEN labels
    for ln in lines:
        if not sku:
            m = re.search(r"\b(sku|kod|code|cod)\s*[:.\-]?\s*([A-Z0-9._-]{4,20})", ln, re.IGNORECASE)
            if m:
                sku = m.group(2).upper()
        if not meters:
            m = re.search(r"\b(len|length|metre|metraj|m)\s*[:.\-]?\s*(\d{1,3}[.,]?\d{0,2})", ln, re.IGNORECASE)
            if m:
                try:
                    meters = float(m.group(2).replace(",", "."))
                except ValueError:
                    pass

    # Pass 2 — bare-pattern fallbacks
    if not meters:
        for ln in lines:
            m = meter_pat.search(ln)
            if m:
                try:
                    meters = float(m.group(1).replace(",", "."))
                    break
                except ValueError:
                    pass
    if not sku:
        for ln in lines:
            # Heuristic: an upper-case alphanumeric token mixing letters AND digits
            for tok in re.findall(r"\b[A-Z0-9._-]{4,20}\b", ln.upper()):
                if any(c.isalpha() for c in tok) and any(c.isdigit() for c in tok):
                    sku = tok
                    break
            if sku:
                break
    if not name:
        for ln in lines:
            stripped = re.sub(r"[^A-Za-zÇĞİÖŞÜçğıöşü\s]", "", ln).strip()
            if len(stripped) >= 4 and any(c.isalpha() for c in stripped):
                # Avoid grabbing single-letter tokens by ensuring multi-word
                if len(stripped.split()) >= 1:
                    name = stripped
                    break

    # Tesseract fallback doesn't try to extract barcode reliably.
    parsed = {"sku": sku, "name": name, "quantity": meters, "barcode": None}
    return raw, parsed


def _ocr_label(image_file):
    """Dispatcher — picks the best OCR backend available.

    Selection order:
      1. OCR_BACKEND env var ('claude' | 'gemini' | 'tesseract') wins if set.
      2. ANTHROPIC_API_KEY → Claude (Opus 5.5, retried on Haiku 5.5).
      3. GOOGLE_AI_API_KEY → Gemini — what reads labels when Claude is out
         of credit or down.
      4. Tesseract fallback (works offline but mediocre on real labels).

    Vision-API errors auto-fall-back to the next backend so the user
    always gets *some* result back even on a network blip. The chain
    of attempts is recorded in `_attempts` so the debug panel can
    show exactly WHY each tried backend failed (e.g. "claude: out of
    credit → falling back to gemini").
    """
    backend = (_env("OCR_BACKEND") or "").lower().strip()
    has_gemini = bool(_env("GOOGLE_AI_API_KEY"))
    has_claude = bool(_env("ANTHROPIC_API_KEY"))

    print(
        f"\n[OCR] ── new scan ── preferred={backend or 'auto'} "
        f"has_gemini={has_gemini} has_claude={has_claude}",
        flush=True,
    )

    attempts = []  # list of {backend, error} for the debug panel

    def _safe_rewind():
        try:
            image_file.seek(0)
        except Exception:
            pass

    def _try(name, fn):
        _safe_rewind()
        print(f"[OCR] → trying {name}…", flush=True)
        raw, parsed = fn(image_file)
        if parsed.get("error"):
            err = parsed["error"]
            # Truncate huge HTML/error pages to keep the terminal readable.
            short_err = str(err)[:300]
            print(f"[OCR] ✗ {name} FAILED: {short_err}", flush=True)
            attempts.append({"backend": name, "error": err})
            return None
        print(
            f"[OCR] ✓ {name} OK — sku={parsed.get('sku')!r} "
            f"quantity={parsed.get('quantity')!r} barcode={parsed.get('barcode')!r} "
            f"name={parsed.get('name')!r}",
            flush=True,
        )
        # Show first 400 chars of raw response so the user can see what
        # the model literally returned (useful when JSON parse fails).
        if raw:
            raw_str = str(raw)
            print(f"[OCR]   raw: {raw_str[:400]}{'…' if len(raw_str) > 400 else ''}", flush=True)
        parsed["_backend"] = name
        parsed["_attempts"] = attempts + [{"backend": name, "error": None}]
        return raw, parsed

    # Build the try-order. The OCR_BACKEND env var (if set) just
    # promotes its choice to the front — it does NOT mean "only this".
    # If a preferred backend fails (no key, network error, quota), we
    # still walk the remaining vision APIs before dropping to
    # Tesseract. This is what the user actually wants: never silently
    # downgrade to bad OCR while a paid API is still available.
    #
    # Auto-order preference: claude → gemini → tesseract. Claude
    # leads for accuracy; Gemini is the backstop when Claude has no credit.
    order = []
    if backend in ("claude", "gemini"):
        order.append(backend)
    if has_claude and "claude" not in order:
        order.append("claude")
    if has_gemini and "gemini" not in order:
        order.append("gemini")
    if backend == "tesseract":
        # User explicitly forces tesseract — honour it without trying APIs.
        order = ["tesseract"]
    else:
        order.append("tesseract")  # always the final fallback

    fns = {
        "gemini": _ocr_label_gemini,
        "claude": _ocr_label_claude,
        "tesseract": _ocr_label_tesseract,
    }

    for name in order:
        r = _try(name, fns[name])
        if r:
            return r

    return "", {"error": "all backends failed", "_attempts": attempts}


def reverse_consumption_for_order(order, user=None):
    """Restore stock that was previously consumed for `order`. Walks
    every StockMovement(out) whose reference matches the order's
    number/pk, returns the meters to the original roll (if still
    around), and writes a counter-balancing IN movement so the
    timeline shows both events. Used by OrderEdit + cancel flows."""
    from django.db import transaction as _tx
    if not order:
        return []

    order_ref = getattr(order, "order_number", None) or f"Order #{order.pk}"
    refs = [str(order_ref), str(order.pk), f"Order #{order.pk}"]
    if order.order_number:
        refs.append(order.order_number)

    moves = StockMovement.objects.filter(
        movement_type="out",
        reference__in=refs,
    ).select_related("product", "stock_item")

    restored = []
    with _tx.atomic():
        for mv in moves:
            wp = mv.product
            roll = mv.stock_item
            qty = mv.quantity or Decimal("0")
            if qty <= 0:
                continue
            # Return meters to the original roll, if it's still around.
            if roll and roll.product_id == wp.id:
                curr = roll.quantity_remaining if roll.quantity_remaining is not None else Decimal("0")
                roll.quantity_remaining = curr + qty
                # Re-evaluate status.
                if roll.quantity_remaining >= (roll.quantity or Decimal("0")):
                    roll.status = "in_stock"
                else:
                    roll.status = "partial"
                roll.save(update_fields=["quantity_remaining", "status"])
            wp.quantity = (wp.quantity or Decimal("0")) + qty
            wp.save(update_fields=["quantity", "updated_at"])

            StockMovement.objects.create(
                product=wp,
                stock_item=roll,
                movement_type="in",
                quantity=qty,
                reason=f"Order edit · reversed {order_ref}",
                reference=str(order_ref),
                order=order,
                created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
            )
            restored.append({
                "product": wp.id, "roll": roll.id if roll else None,
                "qty": float(qty),
            })
    return restored


def consume_for_order_items(order, user=None, reason_prefix="Order"):
    """Decrement warehouse stock for every OrderItem in `order`.

    Algorithm:
      1. For each OrderItem find a WarehouseProduct whose sku/barcode
         matches the item's product/variant. Search ALL warehouses;
         prefer ones already holding stock (quantity > 0).
      2. Walk that product's rolls oldest-first, taking meters from
         each until the OrderItem.quantity is satisfied.
      3. Each consumption emits a StockMovement(out) referencing the
         order (its number/pk in the `reference` field) and the
         specific roll.
      4. If no warehouse has enough stock for an item, log the gap
         on the StockMovement.reason but still consume what we can.

    Returns a list of dicts describing each consumption (for logging /
    UI feedback).
    """
    from django.db import transaction as _tx
    results = []
    if not order:
        return results

    order_ref = (
        getattr(order, "order_number", None)
        or f"Order #{order.pk}"
    )

    items = list(order.items.all().select_related("product", "product_variant"))
    if not items:
        return results

    with _tx.atomic():
        for it in items:
            qty_needed = Decimal(str(it.quantity or 0))
            if qty_needed <= 0:
                continue
            # Resolve SKU — prefer variant SKU.
            sku = None
            if it.product_variant_id and it.product_variant:
                sku = getattr(it.product_variant, "variant_sku", None)
            if not sku and it.product_id and it.product:
                sku = getattr(it.product, "sku", None)
            if not sku:
                continue

            # Find candidate WarehouseProducts (any warehouse, with stock first).
            wp_qs = (
                WarehouseProduct.objects
                .filter(sku__iexact=sku)
                .order_by("-quantity", "id")
            )
            remaining_needed = qty_needed
            for wp in wp_qs:
                if remaining_needed <= 0:
                    break
                if (wp.quantity or Decimal("0")) <= 0:
                    continue
                # Walk this warehouse's active rolls oldest first.
                roll_qs = (
                    wp.stock_items.exclude(status="consumed")
                    .order_by("scanned_at")
                )
                for roll in roll_qs:
                    if remaining_needed <= 0:
                        break
                    avail = (
                        roll.quantity_remaining
                        if roll.quantity_remaining is not None
                        else roll.quantity
                    ) or Decimal("0")
                    if avail <= 0:
                        continue
                    take = min(avail, remaining_needed)
                    roll.quantity_remaining = avail - take
                    if roll.quantity_remaining <= 0:
                        roll.status = "consumed"
                    elif roll.quantity_remaining < (roll.quantity or Decimal("0")):
                        roll.status = "partial"
                    roll.save(update_fields=["quantity_remaining", "status"])

                    wp.quantity = (wp.quantity or Decimal("0")) - take
                    wp.save(update_fields=["quantity", "updated_at"])

                    StockMovement.objects.create(
                        product=wp,
                        stock_item=roll,
                        movement_type="out",
                        quantity=take,
                        reason=f"{reason_prefix} {order_ref}",
                        reference=str(order_ref),
                        # No packing-scan hold on this path, but the cut
                        # still belongs to the order.
                        order=order,
                        created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
                    )
                    results.append({
                        "warehouse": wp.warehouse_id,
                        "product": wp.id,
                        "roll": roll.id,
                        "taken": float(take),
                        "sku": sku,
                    })
                    remaining_needed -= take
            if remaining_needed > 0:
                # Log unfulfilled — a "ghost" movement on the first matching
                # wp so the user can see it on the product timeline.
                wp = WarehouseProduct.objects.filter(sku__iexact=sku).first()
                if wp:
                    StockMovement.objects.create(
                        product=wp,
                        stock_item=None,
                        movement_type="adjustment",
                        quantity=remaining_needed,
                        reason=f"⚠️ Shortage: {reason_prefix} {order_ref} needed {remaining_needed}m more",
                        reference=str(order_ref),
                        created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
                    )
                results.append({
                    "warehouse": None, "product": None, "roll": None,
                    "taken": 0, "sku": sku,
                    "shortage": float(remaining_needed),
                })

    return results


# ────────────────────────────────────────────────────────────────────
#  Packing reservations — the order lifecycle. Rolls are scanned during
#  the packing step and RESERVED (a soft hold: no physical cut). The
#  physical stock is only cut when the order ships (cargo info entered).
# ────────────────────────────────────────────────────────────────────
def reserved_meters_for_products(product_ids):
    """Return {warehouse_product_id: reserved_meters(Decimal)} for the
    given products, summing only ACTIVE (unconsumed) reservations."""
    from django.db.models import Sum
    from .models import OrderStockReservation
    ids = [p for p in (product_ids or []) if p]
    if not ids:
        return {}
    rows = (OrderStockReservation.objects
            .filter(consumed=False, warehouse_product_id__in=ids)
            .values("warehouse_product_id")
            .annotate(s=Sum("quantity")))
    return {r["warehouse_product_id"]: (r["s"] or Decimal("0")) for r in rows}


def reserved_meters_subquery():
    """A Coalesced Subquery summing active reserved meters per
    WarehouseProduct — safe to .annotate() alongside Sum()/Count() over
    the rolls join without multiplying those aggregates."""
    from django.db.models import OuterRef, Subquery, Sum, DecimalField as _DF
    from .models import OrderStockReservation
    sq = (OrderStockReservation.objects
          .filter(warehouse_product_id=OuterRef("pk"), consumed=False)
          .values("warehouse_product_id")
          .annotate(s=Sum("quantity"))
          .values("s")[:1])
    return Coalesce(
        Subquery(sq, output_field=_DF(max_digits=18, decimal_places=2)),
        Decimal("0"), output_field=_DF(max_digits=18, decimal_places=2),
    )


def away_quantity_subquery():
    """What of each WarehouseProduct is away at a supplier being worked on
    (accounting.processing), as a Coalesced Subquery like
    reserved_meters_subquery. Still in its stock, but not on the shelf."""
    from django.db.models import OuterRef, Subquery, Sum, DecimalField as _DF
    from django.db.models.functions import Coalesce as _Coalesce
    from .models import WarehouseProductItem
    sq = (WarehouseProductItem.objects
          .filter(product_id=OuterRef("pk"), processing_line__isnull=False)
          .exclude(status="consumed")
          .order_by()
          .values("product_id")
          .annotate(s=Sum(_Coalesce("quantity_remaining", "quantity")))
          .values("s")[:1])
    return Coalesce(
        Subquery(sq, output_field=_DF(max_digits=18, decimal_places=2)),
        Decimal("0"), output_field=_DF(max_digits=18, decimal_places=2),
    )


def variant_photos_prefetch():
    """Each row's catalog variant's own photos and videos as `own_files`.
    The variant_gallery filter puts them in the storefront's order; the
    row's thumbnail is the first. A variant without one of its own shows
    none, never its parent product's."""
    from django.db.models import Prefetch
    from marketing.models import ProductFile
    return Prefetch(
        "catalog_variant__files",
        queryset=ProductFile.objects.order_by("sequence", "id"),
        to_attr="own_files")


def stock_item_count_subquery():
    """Live stock items per WarehouseProduct, as a correlated subquery.

    Count("stock_items") would say the same thing, and did — but it is a
    JOIN, so Django groups the whole row by every other selected column.
    On the warehouse list those other columns include the correlated
    subqueries behind stock_value, stock_quantity and reserved, and each
    one then runs once per JOINED STOCK ITEM rather than once per product.
    With 2,011 products standing over 8,343 stock items, the combined
    warehouse's first page took 2,294 ms; as a subquery it takes 102 ms
    and returns identical counts.

    The same trap is documented in warehouse_search_q, where a stock-item
    barcode match is a subquery for exactly this reason.
    """
    from django.db.models import Count as _Count, IntegerField, OuterRef, Subquery
    from .models import WarehouseProductItem
    sq = (WarehouseProductItem.objects
          .filter(product=OuterRef("pk"))
          .exclude(status="consumed")
          # order_by() clears the model's Meta ordering, which would
          # otherwise be added to the GROUP BY and break the aggregate.
          .order_by()
          .values("product")
          .annotate(n=_Count("pk"))
          .values("n")[:1])
    return Coalesce(Subquery(sq, output_field=IntegerField()), 0)


def consume_reservations_for_order(order, user=None, reason_prefix="Order ship"):
    """Convert every ACTIVE reservation on `order` into a real
    stock-out: cut the reserved meters from the exact scanned roll, drop
    WarehouseProduct.quantity, write StockMovement(out), and mark the
    reservation consumed. Idempotent — already-consumed reservations are
    skipped, so re-saving 'shipped' never double-cuts. Returns a list
    describing each cut."""
    from django.db import transaction as _tx
    from django.utils import timezone as _tz
    from .models import OrderStockReservation
    results = []
    if not order:
        return results
    order_ref = getattr(order, "order_number", None) or f"Order #{order.pk}"
    with _tx.atomic():
        resv = list(OrderStockReservation.objects
                    .select_for_update()
                    .filter(order=order, consumed=False))
        # Fetch each distinct roll / product ONCE (locked) and share the
        # instances across the loop. With select_related, every
        # reservation row carried its OWN pre-loop copy of the roll and
        # product, so two reservations on the same roll each subtracted
        # from the ORIGINAL remaining and the last save won — under-
        # cutting stock exactly when one order line is covered by
        # several rolls (which the coverage gate now requires).
        _roll_ids = {r.stock_item_id for r in resv if r.stock_item_id}
        _wp_ids = {r.warehouse_product_id for r in resv if r.warehouse_product_id}
        _rolls = {x.pk: x for x in WarehouseProductItem.objects
                  .select_for_update().filter(pk__in=_roll_ids)}
        _wps = {x.pk: x for x in WarehouseProduct.objects
                .select_for_update().filter(pk__in=_wp_ids)}
        # Written in bulk once the loop has worked everything out: one
        # query per roll, product, movement and reservation each timed out
        # an order of 400 rolls before it could ship.
        now = _tz.now()
        cut_rolls, cut_wps, movements = {}, {}, []
        for r in resv:
            roll = _rolls.get(r.stock_item_id)
            wp = _wps.get(r.warehouse_product_id)
            take = Decimal(str(r.quantity or 0))
            if take <= 0 or roll is None or wp is None:
                r.consumed = True
                r.consumed_at = now
                continue
            avail = (roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity) or Decimal("0")
            actual = take if take <= avail else avail  # clamp — never negative
            roll.quantity_remaining = avail - actual
            if roll.quantity_remaining <= 0:
                roll.status = "consumed"
            elif roll.quantity_remaining < (roll.quantity or Decimal("0")):
                roll.status = "partial"
            cut_rolls[roll.pk] = roll

            wp.quantity = (wp.quantity or Decimal("0")) - actual
            cut_wps[wp.pk] = wp

            movements.append(StockMovement(
                product=wp, stock_item=roll, movement_type="out",
                quantity=actual, reason=f"{reason_prefix} {order_ref}",
                reference=str(order_ref),
                # This ledger row and the hold it realises are the same
                # event — recorded, so nothing downstream has to infer it.
                order=order, reservation=r,
                created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
            ))
            # If the roll physically had less than was reserved (it got cut
            # elsewhere after reservation), record the shortfall so it's
            # visible on the timeline instead of silently swallowed.
            if actual < take:
                movements.append(StockMovement(
                    product=wp, stock_item=None, movement_type="adjustment",
                    quantity=(take - actual),
                    reason=f"⚠️ Shortage: {reason_prefix} {order_ref} reserved {take}m but only {actual}m was available",
                    reference=str(order_ref),
                    created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
                ))
            # Pin the reservation to what was ACTUALLY cut so an un-ship
            # restores exactly that amount (never inflating the roll).
            r.quantity = actual
            r.consumed = True
            r.consumed_at = now
            results.append({"product": wp.id, "roll": roll.id, "taken": float(actual)})
        _write_stock_changes(cut_rolls, cut_wps, movements, resv,
                             ["quantity", "consumed", "consumed_at"])
    return results


def _write_stock_changes(rolls, wps, movements, reservations, reservation_fields):
    """Save what consume/restore_reservations_for_order worked out, in a
    fixed number of queries whatever the roll count. bulk_create sends no
    post_save, so the movements are posted to the ledger here instead."""
    from accounting.signals_ledger import post_bulk_stock_movements
    from .models import OrderStockReservation

    WarehouseProductItem.objects.bulk_update(
        list(rolls.values()), ["quantity_remaining", "status"], batch_size=500)
    for wp in wps.values():
        wp.save(update_fields=["quantity", "updated_at"])
    movements = StockMovement.objects.bulk_create(movements, batch_size=500)
    OrderStockReservation.objects.bulk_update(
        reservations, reservation_fields, batch_size=500)
    post_bulk_stock_movements(movements)


def restore_reservations_for_order(order, user=None, reason_prefix="Order un-ship"):
    """Reverse a shipped order's stock-out: add the consumed meters back
    to each roll + WarehouseProduct, write StockMovement(in), and flip
    the reservation back to active (unconsumed). Used when an order
    moves OUT of 'shipped' (e.g. reverted to packing / cancelled)."""
    from django.db import transaction as _tx
    from .models import OrderStockReservation
    restored = []
    if not order:
        return restored
    order_ref = getattr(order, "order_number", None) or f"Order #{order.pk}"
    with _tx.atomic():
        resv = list(OrderStockReservation.objects
                    .select_for_update()
                    .filter(order=order, consumed=True))
        # Shared locked instances per roll/product — same stale-copy fix
        # as consume_reservations_for_order (see comment there).
        _roll_ids = {r.stock_item_id for r in resv if r.stock_item_id}
        _wp_ids = {r.warehouse_product_id for r in resv if r.warehouse_product_id}
        _rolls = {x.pk: x for x in WarehouseProductItem.objects
                  .select_for_update().filter(pk__in=_roll_ids)}
        _wps = {x.pk: x for x in WarehouseProduct.objects
                .select_for_update().filter(pk__in=_wp_ids)}
        # In bulk, for the same reason as consume_reservations_for_order.
        back_rolls, back_wps, movements = {}, {}, []
        for r in resv:
            roll = _rolls.get(r.stock_item_id)
            wp = _wps.get(r.warehouse_product_id)
            qty = Decimal(str(r.quantity or 0))
            if qty > 0 and roll is not None and wp is not None:
                curr = roll.quantity_remaining if roll.quantity_remaining is not None else Decimal("0")
                new_remaining = curr + qty
                # Never restore a roll above its original length.
                cap = roll.quantity if roll.quantity is not None else new_remaining
                if new_remaining > cap:
                    new_remaining = cap
                roll.quantity_remaining = new_remaining
                if roll.quantity_remaining >= (roll.quantity or Decimal("0")):
                    roll.status = "in_stock"
                else:
                    roll.status = "partial"
                back_rolls[roll.pk] = roll
                wp.quantity = (wp.quantity or Decimal("0")) + qty
                back_wps[wp.pk] = wp
                movements.append(StockMovement(
                    product=wp, stock_item=roll, movement_type="in",
                    quantity=qty, reason=f"{reason_prefix} {order_ref}",
                    reference=str(order_ref),
                    # Linked, or the ledger cannot tell goods coming back
                    # from goods arriving, and their cost stays in 5000
                    # (services_posting.lines_for_stock_movement).
                    order=order, reservation=r,
                    created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
                ))
            r.consumed = False
            r.consumed_at = None
            restored.append({"product": wp.id if wp else None, "roll": roll.id if roll else None, "qty": float(qty)})
        _write_stock_changes(back_rolls, back_wps, movements, resv,
                             ["consumed", "consumed_at"])
    return restored


SHIPPED_CLASS = frozenset({"shipped", "in_transit", "out_for_delivery", "delivered"})

# Shown by every caller of apply_order_status_change that gets
# 'cancel_requires_reopen' back.
CANCEL_REQUIRES_REOPEN_MSG = gettext_lazy(
    "A completed order can't be cancelled directly. Use 'Re-open & Fix' "
    "first, then cancel it.")

# Shown by every caller of apply_order_status_change that gets
# 'goods_not_received' back.
GOODS_NOT_RECEIVED_MSG = gettext_lazy(
    "This order can't be completed yet — goods bought for it from a supplier "
    "haven't been received. Receive the purchase first, or cancel it.")

# Shown by every caller of apply_order_status_change that gets
# 'needs_all_books' back, and on the order page before anyone tries.
SPLIT_NEEDS_ALL_BOOKS_MSG = gettext_lazy(
    "This order is split across books. Only someone with access to every "
    "book it is in can complete, re-open or cancel it.")

# Shown by every caller of apply_order_status_change that gets
# 'needs_cancel_approval' or 'cancel_pending' back.
NEEDS_CANCEL_APPROVAL_MSG = gettext_lazy(
    "Cancelling this order cancels supplier purchases still on their way in, "
    "so only an admin of its book can do it. Ask from the order page.")
CANCEL_PENDING_MSG = gettext_lazy(
    "A cancellation of this order is waiting for a book admin's approval — "
    "it can't be changed until it is decided.")


def order_reservation_shortfalls(order):
    """Items whose ACTIVE (unconsumed) roll reservations do NOT cover
    the ordered quantity. Returns [{item_id, name, required, reserved}]
    — an empty list means the order is fully covered and may complete
    packing / ship.

    Rules:
      * required meters = item.quantity, except custom-curtain lines,
        which use their fabric-used meters when set (their quantity
        counts curtains, not meters);
      * items whose product has NO warehouse presence at all (nothing
        that could ever be scanned) are skipped, so catalog-only lines
        can't dead-end an order. Presence is checked at the level the
        pack scan matches at: a line naming a specific variant needs
        THAT variant (or its SKU) in a warehouse — a sibling variant
        of the same parent doesn't count;
      * reservations count per order line (order_item FK)."""
    from functools import reduce
    import operator as _op
    from django.db.models import Sum, Q as _Q
    from .models import OrderStockReservation, WarehouseProduct

    items = list(order.items.all().select_related("product", "product_variant"))
    if not items:
        return []

    reserved = {
        r["order_item_id"]: (r["s"] or Decimal("0"))
        for r in (OrderStockReservation.objects
                  .filter(order=order, consumed=False, order_item__isnull=False)
                  .values("order_item_id").annotate(s=Sum("quantity")))
    }

    variant_ids = {it.product_variant_id for it in items if it.product_variant_id}
    product_ids = {it.product_id for it in items if it.product_id}
    skus = set()
    for it in items:
        for s in ((getattr(it.product_variant, "variant_sku", None) if it.product_variant_id else None),
                  (getattr(it.product, "sku", None) if it.product_id else None)):
            if s and s.strip():
                skus.add(s.strip().lower())

    wq = _Q(pk__in=[])
    if variant_ids:
        wq |= _Q(catalog_variant_id__in=variant_ids)
    if product_ids:
        wq |= _Q(catalog_variant__product_id__in=product_ids)
    if skus:
        wq |= reduce(_op.or_, (_Q(sku__iexact=s) for s in skus))
    tracked_variants, tracked_products, tracked_skus = set(), set(), set()
    for cv, cvp, wsku in (WarehouseProduct.objects.filter(wq)
                          .values_list("catalog_variant_id",
                                       "catalog_variant__product_id", "sku")):
        if cv:
            tracked_variants.add(cv)
        if cvp:
            tracked_products.add(cvp)
        if wsku and wsku.strip():
            tracked_skus.add(wsku.strip().lower())

    shortfalls = []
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
        if not tracked:
            continue
        required = it.quantity or Decimal("0")
        if getattr(it, "is_custom_curtain", False) and it.custom_fabric_used_meters:
            required = it.custom_fabric_used_meters
        if required <= 0:
            continue
        got = reserved.get(it.pk, Decimal("0"))
        if got < required:
            name = ((it.product.title if it.product_id else None)
                    or it.description or _gettext("Line #%(n)s") % {"n": it.pk})
            if it.product_variant_id and vsku:
                name = f"{name} ({vsku.upper()})"
            shortfalls.append({"item_id": it.pk, "name": name,
                               "required": required, "reserved": got})
    return shortfalls


def reservation_shortfall_message(order):
    """User-facing summary of what's still missing — shared by
    every path that blocks on incomplete coverage."""
    rows = order_reservation_shortfalls(order)
    if not rows:
        return ""
    det = " · ".join(
        f"{r['name']}: {float(r['reserved']):g}/{float(r['required']):g} m"
        for r in rows[:4]
    )
    more = (" " + _gettext("(+%(count)s lines)") % {"count": len(rows) - 4}
            if len(rows) > 4 else "")
    return (_gettext("The scanned rolls don't cover the order — %(details)s. "
                     "Scan the remaining meters from the packing page.")
            % {"details": det + more})


def apply_order_status_change(order, new_status, carrier=None, tracking=None,
                             user=None, require_cargo_for_ship=True):
    """THE single funnel for changing an order's status. Every
    write path (order detail page, JSON API, web-order edit) must go
    through here so the lifecycle rules can't diverge:

      * a sales rep may raise an order but never move it on. Because
        every transition lands here, this one check covers packaging,
        shipping, delivery and cancellation across all six call sites —
        including the auto-advance to "packaging" that OrderCreate does
        when rolls are picked on the create form, which is why the
        order she raises stays "Açık". `user` arrives here as a Member
        from that call site and as a User from the rest; is_sales_rep
        accepts either;

      * cargo info (carrier + tracking) is OPTIONAL — completing an
        order without it is allowed for every order type; whatever the
        caller supplies is stored. (require_cargo_for_ship is kept in
        the signature for caller compatibility but no longer enforced —
        the user explicitly wants cargo-less completion.);
      * entering 'packaging'/a shipped status does NOT require the
        scanned reservations to cover the ordered meters — a mismatch
        between ordered and scanned quantity is allowed; the current account/
        invoice bill only the actually-scanned amount regardless (see
        Order.billable_value), so under/over-scanning can never
        mis-charge the customer;
      * entering 'cancelled' drops every roll reservation row — they're
        all soft holds, since only a non-completed order can be
        cancelled — so a cancelled order never keeps warehouse capacity
        falsely held for stock that'll never ship;
      * a completed (shipped-class) order can't be cancelled directly —
        undoing a finished sale takes two deliberate steps: "Re-open &
        Fix" back to packaging (the cut stock returns), then cancel. Refused with 'cancel_requires_reopen';
      * an order with a supplier purchase still on its way (a draft
        purchase bought for it — Order.unreceived_purchases) can't be
        completed: the goods it sells aren't in yet. Refused with
        'goods_not_received'; receive or cancel the purchase first;
      * 'cancelled' is TERMINAL — once an order is cancelled it can
        never move to any other status again (mirrors purchase invoices
        after PurchaseCancel). Its current account posting was reversed;
        silently re-posting it on an un-cancel was the bug this closes,
        not a feature to preserve.
        A mis-cancelled order needs a brand-new order, not a reopen;
      * the status change, its catalog-stock signal, AND the warehouse
        reservation → stock-out conversion all happen inside ONE
        transaction, so a roll-cut failure rolls the whole thing back
        (no half-shipped, catalog-cut-but-warehouse-not state).

      * an order split across books is one order with one status: its
        halves move together, in one transaction, and take the same cargo
        info — whichever half the change was asked on, and the customer
        is told once, for the whole order. Completing,
        re-opening or cancelling posts to every half's book, so it takes
        someone who holds all of them ('needs_all_books'); a half already
        cancelled stays where it is. Every half is checked before any is
        touched, so a refusal leaves them all as they were.

    Returns (ok: bool, code: str|None). code is a machine-readable
    reason on failure: 'forbidden_sales_rep' | 'order_cancelled_terminal' |
    'cancel_requires_reopen' | 'goods_not_received' | 'needs_all_books' |
    'cancel_pending' | 'needs_cancel_approval' | 'error:<detail>'."""
    from erp.roles import is_sales_rep, _member_and_user

    if is_sales_rep(user):
        return False, "forbidden_sales_rep"
    # A cancel that would cancel supplier purchases is a book admin's to
    # make; anyone else asks (operating.cancel_approval), and nothing moves
    # while the question is open.
    from .cancel_approval import needs_approval, pending_request
    if pending_request(order) is not None:
        return False, "cancel_pending"
    if (user is not None and new_status == "cancelled" and order.status != "cancelled"
            and needs_approval(user, order)):
        return False, "needs_cancel_approval"
    if not order.split_group:
        return _apply_status_to_one(order, new_status, carrier=carrier, tracking=tracking,
                                    user=user, require_cargo_for_ship=require_cargo_for_ship)

    from django.db import transaction as _tx
    from accounting.services_accounts import member_can_use_book
    from .models import Order
    from .split_orders import order_book

    halves = [order] + list(
        Order.objects.filter(split_group=order.split_group)
        .exclude(pk=order.pk).exclude(status="cancelled")
        .select_related("current_account__book").order_by("pk"))
    # One status for the whole order: every half is brought to where this
    # one stands once the change is made — so even a save that leaves this
    # half's status alone (cargo info only) pulls along a half that stands
    # elsewhere. Not from a cancelled half, though: it is the one left
    # behind, and saving on it must not cancel the rest.
    moving = _is_status_change(order, new_status)
    was = order.status
    target = new_status if moving else (None if was == "cancelled" else was)

    def touches_the_books(half):
        if not _is_status_change(half, target):
            return False
        return (target == "cancelled"
                or (target in SHIPPED_CLASS) != (half.status in SHIPPED_CLASS))

    # `user` is None for the system's own changes, which answer to no book.
    if user is not None and any(touches_the_books(h) for h in halves):
        member, _user = _member_and_user(user)
        for half in halves:
            book = order_book(half)
            if book is not None and not member_can_use_book(member, book):
                return False, "needs_all_books"
    for half in halves:
        code = _status_change_refusal(half, new_status if half is order else target)
        if code:
            return False, code

    class _HalfRefused(Exception):
        pass

    try:
        with _tx.atomic():
            for half in halves:
                # The customer hears once, below — not as each half is saved.
                half._one_notice_for_split = True
                ok, code = _apply_status_to_one(
                    half, new_status if half is order else target,
                    carrier=carrier, tracking=tracking, user=user,
                    require_cargo_for_ship=require_cargo_for_ship)
                if not ok:
                    raise _HalfRefused(code)
    except _HalfRefused as refused:
        # The halves saved before this one went back with it; so does
        # what the caller still holds in memory.
        order.refresh_from_db()
        return False, refused.args[0]
    if moving and not getattr(order, "_no_status_notice", False):
        # One notice for the whole order, from a half that asks for one,
        # and only once the change is really in the database.
        teller = next((h for h in halves if h.notify_customer), None)
        if teller is not None:
            from .signals import notify_customer_of_status
            _tx.on_commit(lambda: notify_customer_of_status(teller, new_status))
    return True, None


def cancel_order(order, user):
    """Cancel `order` wherever it stands — the "Cancel order" button.

    An open order is cancelled through apply_order_status_change as it
    always was. A completed one can't be cancelled there directly
    ('cancel_requires_reopen'), so it takes both of the steps that rule
    asks for, in one transaction: re-opened to packaging (the stock it
    took goes back and its sale is taken back), then cancelled. If
    either is refused, neither happens and the refusal's code comes
    back. The re-open in between is no news to the customer: they hear
    only that the order was cancelled.

    Returns (ok, code) as apply_order_status_change does."""
    if order.status not in SHIPPED_CLASS:
        return apply_order_status_change(order, "cancelled", user=user)

    from django.db import transaction as _tx

    class _Refused(Exception):
        pass

    try:
        with _tx.atomic():
            order._no_status_notice = True
            try:
                ok, code = apply_order_status_change(order, "packaging", user=user)
            finally:
                order._no_status_notice = False
            if not ok:
                raise _Refused(code)
            ok, code = apply_order_status_change(order, "cancelled", user=user)
            if not ok:
                raise _Refused(code)
    except _Refused as refused:
        order.refresh_from_db()
        return False, refused.args[0]
    return True, None


def _is_status_change(order, new_status):
    from .models import ORDER_STATUS_CHOICES
    return (bool(new_status) and new_status in {k for k, _ in ORDER_STATUS_CHOICES}
            and new_status != order.status)


def _status_change_refusal(order, new_status):
    """Why this order may not take `new_status`, as apply_order_status_change's
    code — or None. Reads only: asked of every half of a split order
    before any of them is written."""
    if not _is_status_change(order, new_status):
        return None
    old_status = order.status
    if old_status == "cancelled":
        return "order_cancelled_terminal"
    if new_status == "cancelled" and old_status in SHIPPED_CLASS:
        return "cancel_requires_reopen"
    if (new_status in SHIPPED_CLASS and old_status not in SHIPPED_CLASS
            and order.unreceived_purchases().exists()):
        return "goods_not_received"
    return None


def _apply_status_to_one(order, new_status, carrier=None, tracking=None,
                         user=None, require_cargo_for_ship=True):
    """One order through apply_order_status_change's rules — the whole of
    it for an ordinary order, each half in turn for a split one."""
    from erp.roles import is_sales_rep

    # Read the role before anything else: a refusal must leave the order
    # exactly as it was found.
    if is_sales_rep(user):
        return False, "forbidden_sales_rep"

    from django.db import transaction as _tx
    from django.utils import timezone as _tz
    from .models import ORDER_STATUS_CHOICES, CARRIER_CHOICES

    valid_statuses = {k for k, _ in ORDER_STATUS_CHOICES}
    old_status = order.status

    changing = bool(new_status) and new_status in valid_statuses and new_status != old_status
    refusal = _status_change_refusal(order, new_status)
    if refusal:
        return False, refusal

    # Stash any cargo info the caller carried. None means the caller sent
    # no such field and the order keeps its own; a blank one clears it —
    # every form posting these fields starts from the saved values.
    if carrier is not None:
        c = carrier.strip()
        if c:
            # A code picked from the list, or a name typed in — which
            # joins the list if it's a carrier we haven't seen.
            from .models import Carrier
            order.carrier = Carrier.resolve(c, user=user)
        else:
            order.carrier = None
    if tracking is not None:
        order.tracking_number = tracking.strip() or None

    entering_ship = changing and new_status in SHIPPED_CLASS and old_status not in SHIPPED_CLASS
    leaving_ship = (old_status in SHIPPED_CLASS and new_status in valid_statuses
                    and new_status not in SHIPPED_CLASS and new_status != old_status)
    entering_cancelled = changing and new_status == "cancelled" and old_status != "cancelled"

    # NOTE: the "shipping needs cargo info" gate used to live here —
    # deliberately removed. Cargo is optional for every order; whatever
    # carrier/tracking the caller supplied was stored above and the
    # completion proceeds either way.

    # NOTE: entering 'packaging'/a shipped status used to require the
    # scanned reservations to fully COVER every line's ordered meters
    # (order_reservation_shortfalls) — deliberately removed. Ordered vs.
    # actually-scanned quantity are allowed to disagree; the current account/invoice
    # already bill only what was really scanned (Order.billable_value),
    # so under- or over-scanning can never mis-charge the customer, and
    # staff no longer get blocked from shipping over a meter mismatch.

    try:
        with _tx.atomic():
            if changing:
                order.status = new_status
                if new_status == "shipped" and not order.shipped_at:
                    order.shipped_at = _tz.now()
                if new_status == "delivered" and not order.delivered_at:
                    order.delivered_at = _tz.now()
            order.save(update_fields=["status", "carrier", "tracking_number",
                                      "shipped_at", "delivered_at", "updated_at"])
            if entering_ship:
                consume_reservations_for_order(order, user=user)
                # Freeze what each line bills BEFORE anything reads it —
                # after consumption (so it records the meters physically
                # cut) and before post_order_movement below. From here on
                # this order's value is history, immune to warehouse
                # stock arriving for its SKUs later. See
                # Order.billed_line_quantities.
                order.freeze_billable_quantities()
                # A roll can have had less on it than was reserved by the
                # time it's actually cut (consume_reservations_for_order
                # clamps r.quantity down to what was really available) — the
                # current account must reflect that final, physically-true amount,
                # not whatever was scanned/reserved a moment earlier.
                if order.current_account_id:
                    from accounting.services_accounts import post_order_movement
                    post_order_movement(order, member=getattr(user, "member", None))
            elif leaving_ship:
                restore_reservations_for_order(order, user=user)
                # Back on the packing floor — the lines are live again,
                # so the ship-time freeze no longer describes anything.
                # Re-shipping takes a fresh one.
                order.release_billable_freeze()
                # Reopened or returned: the sale is taken back, by a
                # reversal dated today (post_order_movement). Retail does
                # the same below, with its own clean-up.
                if order.current_account_id and not getattr(order, "is_retail_order", False):
                    from accounting.services_accounts import post_order_movement
                    post_order_movement(order, member=getattr(user, "member", None))
            if entering_cancelled:
                # Never any physical stock to restore here: a completed
                # order is refused above, and a non-shipped order's
                # reservations were never consumed — they're plain soft
                # holds, safe to drop.
                order.stock_reservations.filter(consumed=False).delete()
                # A cancelled order owes nothing. A shipped one can't get
                # here (reopened first), so this only ever takes back a
                # sale a returned order still somehow stands on — and
                # leaves a returned order's sale and return as history.
                # Its invoice is a printout of the order, so there is
                # nothing else to undo.
                if order.current_account_id:
                    from accounting.services_accounts import post_order_movement
                    post_order_movement(order, member=getattr(user, "member", None))
                # Stock ordered in for this order is not wanted either:
                # its draft purchases are cancelled with it (received
                # ones are stock on the shelf and stay).
                from .order_purchases import cancel_purchases_for_cancelled_order
                cancel_purchases_for_cancelled_order(order, user=user)
            # Retail money leg — completion posts the sale + auto
            # collection to the shared "Perakende Satışları" account and
            # mirrors it into the Perakende defter; un-ship reverses
            # all of it. Inside the SAME transaction so status, stock
            # and money can never diverge.
            if getattr(order, "is_retail_order", False):
                from accounting.services_accounts import (
                    post_retail_order_financials,
                    reverse_retail_order_financials,
                )
                if entering_ship:
                    post_retail_order_financials(order, user=user)
                elif leaving_ship:
                    reverse_retail_order_financials(order, user=user)
                # The counter money follows the bill: completed again after
                # an edit, cancelled or returned, the difference is collected
                # or given back through the cash account that took it
                # (operating.counter). Not while the order is reopened —
                # its lines are still being changed. A failure here never
                # holds up the status change; the order page then shows the
                # gap with "Collect it" / "Give it back".
                if entering_ship or (changing and new_status in ("cancelled", "returned")):
                    from .counter import settle_counter_gap
                    try:
                        with _tx.atomic():
                            order._counter_settled = settle_counter_gap(order, user)
                    except Exception:
                        import logging
                        logging.getLogger(__name__).exception(
                            "Counter money not settled for order %s", order.pk)
    except Exception as _e:
        return False, f"error:{_e}"
    return True, None


@method_decorator(login_required, name='dispatch')
class WarehouseProductDetail(View):
    """Product detail under a warehouse — shows the product header
    info, every roll (stock item) with its barcode + remaining meters, and
    the full stock-movement timeline (in/out/adjustments)."""

    template_name = "operating/warehouse_product_detail.html"

    def get(self, request, warehouse_pk, product_pk):
        # One fetch resolves product + warehouse + the linked catalog
        # product (the template reads it) — each avoided query is a full
        # round-trip to the remote DB.
        product = get_object_or_404(
            WarehouseProduct.with_stock_costs(
                WarehouseProduct.objects.select_related(
                    "warehouse", "catalog_variant__product")),
            pk=product_pk, warehouse_id=warehouse_pk,
        )
        warehouse = product.warehouse
        # Hide fully-consumed rolls — their stock is 0 and they only clutter
        # the list. Movement history below still preserves them.
        rolls = list(product.stock_items.exclude(status="consumed")
                     .select_related("purchase_invoice_item__invoice__currency",
                                     "processing_line__invoice")
                     .order_by("-scanned_at"))
        movements = _decorate_movements(list(
            product.movements.all().select_related("stock_item", "created_by", "order")[:200]))

        # Aggregate quick stats — in/out totals in a single query.
        from django.db.models import Sum, Q as _Q
        from decimal import Decimal as _Dec
        from .models import OrderStockReservation
        _io = product.movements.aggregate(
            i=Sum("quantity", filter=_Q(movement_type="in")),
            o=Sum("quantity", filter=_Q(movement_type="out")),
        )
        in_total = _io["i"] or _Dec("0")
        out_total = _io["o"] or _Dec("0")
        # What corrections account for. DERIVED rather than summed over the
        # adjustment movements themselves: those are written with an
        # inconsistent sign across the app (a deleted roll records +33.66, a
        # cancelled purchase −30.00), so adding them up would not reconcile.
        # This always does, by construction: in − out + corrections = stock.
        adjust_total = (product.quantity or _Dec("0")) - (in_total - out_total)

        # Active (unconsumed) reservations = packed-but-not-shipped meters
        # held against this product's rolls. Shown as a "Rezerv stok" card
        # and per-roll on the rolls list — each with the order it's held
        # for, so "Rezerv: 40 m" is traceable instead of a dead-end number.
        _resv_rows = (OrderStockReservation.objects
                      .filter(warehouse_product=product, consumed=False)
                      .select_related("order")
                      .order_by("-created_at"))
        reserved_by_roll = {}
        reservations_by_roll = {}
        for _resv in _resv_rows:
            reserved_by_roll[_resv.stock_item_id] = reserved_by_roll.get(_resv.stock_item_id, _Dec("0")) + (_resv.quantity or _Dec("0"))
            reservations_by_roll.setdefault(_resv.stock_item_id, []).append(_resv)
        reserved_total = sum(reserved_by_roll.values(), _Dec("0"))
        # The Pricing card reads product.avg_cost / product.stock_value
        # from with_stock_costs — the stock on the floor, not the SKU's
        # last-purchase price, which intake rewrites whenever a batch
        # lands dearer and which would therefore value goods bought months
        # ago at today's price. Only the per-item line below is computed
        # here, because these are already in memory.
        for r in rolls:
            r.reserved_m = reserved_by_roll.get(r.id, _Dec("0"))
            r.reservation_list = reservations_by_roll.get(r.id, [])
            # The purchase a change in this item's quantity could be the
            # supplier's doing — named in the edit box, or not offered.
            _purchase = _purchase_behind(r)
            r.purchase_number = _purchase.display_number if _purchase else ""
            # What the edit box needs to show the entry a change will post
            # before it is saved, besides the item's own cost: for a
            # supplier's correction, the price the purchase bills it at.
            r.purchase_price = r.purchase_invoice_item.unit_price if _purchase else None
            r.purchase_currency = _purchase.currency.code if _purchase else ""
            # What the quantity still on this item is worth, at what the
            # item itself cost.
            _left = r.quantity_remaining if r.quantity_remaining is not None else r.quantity
            r.line_value = (_left or _Dec("0")) * r.unit_cost_base

        return render(request, self.template_name, {
            "warehouse": warehouse,
            "product": product,
            "cost_sign": _cost_sign(product.warehouse),
            "rolls": rolls,
            "movements": movements,
            "rolls_count": len(rolls),
            "in_total": in_total,
            "out_total": out_total,
            "adjust_total": adjust_total,
            "reserved_total": reserved_total,
            # Of the stock, what is at a supplier being worked on: counted,
            # but not on the shelf (accounting.processing).
            "away_total": sum((r.quantity_remaining if r.quantity_remaining is not None
                               else r.quantity or 0) for r in rolls if r.processing_line_id),
            "active_rolls_count": len(rolls),
            "is_admin": _is_admin(request.user),
        })


# ────────────────────────────────────────────────────────────────────
#  Activity categorization — StockMovement rows carry their origin only
#  in free-text reason/reference, so the feed derives a "kind" from the
#  known prefixes each writer uses:
#    order      → ship/un-ship/edit-reversal cuts (reason "Order …" /
#                 "Web order …", or an order reference "DK…"/"Order #…")
#    in         → product intake (roll scan, manual add, import)
#    out        → manual stock-out
#    adjustment → roll delete / meters edit / manual override / edits
# ────────────────────────────────────────────────────────────────────
# Exact reason prefixes the order-lifecycle writers use. Deliberately
# NOT a bare "Order"/"DK" prefix match: manual stock-out reasons and
# roll barcodes are free-text (a "Deka" supplier mints DK-prefixed
# barcodes, a user may type "Ordered by X"), which would misclassify
# intake/adjustment rows as orders.
_ORDER_REASON_PREFIXES = ("Order ship", "Order un-ship", "Order edit")
# What an order reference looks like on a stock movement. Two shapes,
# because the numbering changed: ORD-0001 for every order numbered by
# OrderNumberSequence, and DK0000001 for the web orders the old generator
# reached. Movements already carry both, so both have to be recognised —
# dropping DK would unlink the history it is written into.
_ORDER_REF_RE = r"^(ORD-\d{4}-\d+|DK\d{7,})$"


def _reversed_pair_ids(qs):
    """Return the set of StockMovement IDs that are part of a fully-reversed
    pair — same roll, same reference, same absolute quantity, one 'in' + one
    'out'. Only looks at ORDER movements (ship/un-ship etc.) since those are
    the ones that get reversed on cancel. Pairs are matched N-to-N inside a
    group, so if 2 ships and 2 un-ships exist for the same reference they
    all get hidden (fully cancelled); if 2 ships but only 1 un-ship exists,
    only 2 IDs are hidden (1 pair) and the remaining unpaired ship stays."""
    from collections import defaultdict
    order_qs = qs.filter(_order_movement_q()).values(
        'id', 'stock_item_id', 'reference', 'quantity', 'movement_type', 'created_at'
    )
    # Bucket by (stock_item_id, reference, |quantity|)
    buckets = defaultdict(lambda: {'in': [], 'out': []})
    for row in order_qs:
        if row['movement_type'] not in ('in', 'out'):
            continue
        key = (row['stock_item_id'], row['reference'] or '', abs(row['quantity']))
        buckets[key][row['movement_type']].append((row['created_at'], row['id']))

    to_hide = set()
    for grp in buckets.values():
        ins = sorted(grp['in'])
        outs = sorted(grp['out'])
        n = min(len(ins), len(outs))
        for i in range(n):
            to_hide.add(ins[i][1])
            to_hide.add(outs[i][1])
    return to_hide


def _order_movement_q():
    from django.db.models import Q as _Q
    q = _Q(reference__regex=_ORDER_REF_RE) | _Q(reference__startswith="Order #")
    for p in _ORDER_REASON_PREFIXES:
        q |= _Q(reason__startswith=p)
    return q


def _movement_is_order(m):
    import re as _re
    r = (m.reason or "")
    ref = (m.reference or "")
    return (r.startswith(_ORDER_REASON_PREFIXES)
            or bool(_re.match(_ORDER_REF_RE, ref))
            or ref.startswith("Order #"))


# The reason prefixes a stock movement is stored with (always English in
# the DB). Each is a catalogue entry under _REASON_CONTEXT, so the page
# shows it in the reader's language. Order matters — longest/most-specific
# prefix first.
_REASON_CONTEXT = "stock movement reason"
_REASON_PREFIXES = [
    "Order edit · reversed", "Order un-ship", "Order ship", "Web order", "Order",
    "Roll scanned", "Opening stock", "Found item", "Manual add", "Manual stock-out", "Bulk roll delete",
    "Roll deleted", "Roll meters edited", "Manual adjustment", "Product edited",
    "⚠️ Shortage",
]


def _reason_display(reason):
    """Best-effort rendering of a stored English reason string in the
    active language. Unknown reasons pass through unchanged."""
    from django.utils.translation import pgettext
    if not reason:
        return reason
    for prefix in _REASON_PREFIXES:
        if reason.startswith(prefix):
            return pgettext(_REASON_CONTEXT, prefix) + reason[len(prefix):]
    return reason


def _decorate_movements(movements):
    """Attach .kind / .reason_display / .order_pk to each page row so
    the templates can render category badges, translated reasons and a
    link to the source order."""
    import re as _re
    from .models import Order
    refs = {m.reference for m in movements
            if m.reference and _re.match(_ORDER_REF_RE, m.reference)}
    order_map = dict(Order.objects.filter(order_number__in=refs)
                     .values_list("order_number", "pk")) if refs else {}

    def _ref_pk(ref):
        """The pk a bare "Order #265" reference names, if it names one."""
        tail = ref[7:].strip() if ref.startswith("Order #") else ""
        return int(tail) if tail.isdigit() else None

    # Those pks resolved in one query. An order can be deleted while the
    # ledger row recording the meters it moved stays — SET_NULL on the FK
    # says so outright — and a link to an order that is gone is worse than
    # the plain text it replaced.
    _cand = {pk for pk in (_ref_pk(m.reference or "") for m in movements) if pk}
    live = set(Order.objects.filter(pk__in=_cand)
               .values_list("pk", flat=True)) if _cand else set()

    for m in movements:
        m.kind = "order" if _movement_is_order(m) else m.movement_type
        m.reason_display = _reason_display(m.reason)
        ref = m.reference or ""
        # The FK first: it is the recorded fact, and an order reached
        # through it is known to still exist. The reference is free text
        # and only answers for rows written before the FK, or by a path
        # that never set it.
        m.order_pk = m.order_id or order_map.get(ref)
        if m.order_pk is None:
            _pk = _ref_pk(ref)
            m.order_pk = _pk if _pk in live else None
        # Every order row writes the reference into the reason too —
        # "Order ship Order #265" alongside "Order #265" — so a view that
        # prints both says the number twice for no reason.
        m.ref_redundant = bool(ref) and ref in (m.reason or "")
    return movements


@method_decorator(login_required, name='dispatch')
class WarehouseMovementsAll(View):
    """GLOBAL activity feed ("Son Hareketler") — every StockMovement
    across ALL warehouses, filterable by date range, category (order /
    intake / stock-out / adjustment), warehouse and free text.
    Query params:
      kind     : order | in | out | adjustment ('' = all)
      warehouse: Warehouse.pk ('' = all)
      from/to  : YYYY-MM-DD inclusive (timezone-aware via __date)
      q        : free text across reason/reference/product name/sku/roll
                 barcode (Turkish İ/ı-folded)
      page     : pagination
    """
    template_name = "operating/warehouse_movements_all.html"

    def get(self, request):
        from django.db.models import Q as _Q, Sum
        from datetime import datetime as _dt
        from functools import reduce
        import operator

        # Every warehouse the reader works with, not every warehouse: a
        # movement's reason names the customer a sample went to.
        in_reach = Warehouse.ids_in_reach_of(getattr(request.user, "member", None))
        qs = (StockMovement.objects
              .filter(product__warehouse_id__in=in_reach)
              .select_related("product", "product__warehouse", "stock_item", "created_by",
                              "product__catalog_variant__product"))

        wh_param = (request.GET.get("warehouse") or "").strip()
        if wh_param.isdigit():
            qs = qs.filter(product__warehouse_id=int(wh_param))

        date_from = (request.GET.get("from") or "").strip()
        date_to = (request.GET.get("to") or "").strip()
        try:
            if date_from:
                qs = qs.filter(created_at__date__gte=_dt.strptime(date_from, "%Y-%m-%d").date())
        except ValueError:
            pass
        try:
            if date_to:
                qs = qs.filter(created_at__date__lte=_dt.strptime(date_to, "%Y-%m-%d").date())
        except ValueError:
            pass

        q = (request.GET.get("q") or "").strip()
        if q:
            variants = _tr_ci_variants(q)

            def _fq(field):
                return reduce(operator.or_,
                              (_Q(**{f"{field}__icontains": v}) for v in variants))
            qs = qs.filter(_fq("reason") | _fq("reference") | _fq("product__name")
                           | _fq("product__sku") | _fq("stock_item__barcode"))

        # Stats reflect every filter EXCEPT the category, so picking
        # "Sipariş" doesn't zero the intake/out totals.
        stats_qs = qs
        in_total = stats_qs.filter(movement_type="in").aggregate(s=Sum("quantity"))["s"] or 0
        out_total = stats_qs.filter(movement_type="out").aggregate(s=Sum("quantity"))["s"] or 0
        order_count = stats_qs.filter(_order_movement_q()).count()

        kind = (request.GET.get("kind") or "").strip()
        if kind == "order":
            qs = qs.filter(_order_movement_q())
        elif kind in ("in", "out", "adjustment"):
            qs = qs.filter(movement_type=kind).exclude(_order_movement_q())

        # "Hide reversed pairs" toggle — collapses ship/un-ship that fully
        # cancel each other so the ledger isn't cluttered with noise.
        hide_reversed = (request.GET.get("hide_reversed") or "").strip() in ("1", "true", "on")
        if hide_reversed:
            hidden_ids = _reversed_pair_ids(qs)
            if hidden_ids:
                qs = qs.exclude(pk__in=hidden_ids)

        qs = qs.order_by("-created_at")

        paginator = Paginator(qs, 50)
        try:
            page = paginator.page(request.GET.get("page", 1))
        except (EmptyPage, PageNotAnInteger, ValueError):
            page = paginator.page(1)

        movements = _decorate_movements(list(page.object_list))

        qd = request.GET.copy()
        qd.pop("page", None)
        filter_qs = qd.urlencode()

        return render(request, self.template_name, {
            "page_obj": page,
            "paginator": paginator,
            "movements": movements,
            "in_total": in_total,
            "out_total": out_total,
            "net": (in_total or 0) - (out_total or 0),
            "order_count": order_count,
            "warehouses": list(Warehouse.objects.filter(pk__in=in_reach)
                               .order_by("name").values("id", "name")),
            "filter_qs": filter_qs,
            "filters": {
                "kind": kind,
                "warehouse": wh_param,
                "from": date_from,
                "to": date_to,
                "q": q,
                "hide_reversed": hide_reversed,
            },
        })


@method_decorator(login_required, name='dispatch')
class WarehouseMovements(View):
    """Filterable, paginated stock-movement ledger for a warehouse.
    Query params:
      type   : in | out | adjustment (single or comma-separated)
      from   : YYYY-MM-DD inclusive
      to     : YYYY-MM-DD inclusive
      product: WarehouseProduct.pk
      q      : free-text search across reason/reference/product name/sku
      min_qty: minimum |quantity|
      max_qty: maximum |quantity|
      page   : pagination
    """
    template_name = "operating/warehouse_movements.html"

    def get(self, request, warehouse_pk):
        from django.db.models import Q as _Q
        from datetime import datetime as _dt
        warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
        # A combined (ortak) warehouse owns no products: its ledger is its
        # members' movements, as its product list is their rows.
        scope_ids = warehouse.scope_ids()

        qs = (
            StockMovement.objects
            .filter(product__warehouse_id__in=scope_ids)
            .select_related("product", "product__warehouse", "stock_item", "created_by",
                            "product__catalog_variant__product")
        )

        types_param = (request.GET.get("type") or "").strip()

        date_from = (request.GET.get("from") or "").strip()
        date_to = (request.GET.get("to") or "").strip()
        try:
            if date_from:
                d = _dt.strptime(date_from, "%Y-%m-%d").date()
                qs = qs.filter(created_at__date__gte=d)
        except ValueError:
            pass
        try:
            if date_to:
                d = _dt.strptime(date_to, "%Y-%m-%d").date()
                qs = qs.filter(created_at__date__lte=d)
        except ValueError:
            pass

        product_pk = (request.GET.get("product") or "").strip()
        if product_pk.isdigit():
            qs = qs.filter(product_id=int(product_pk))

        q = (request.GET.get("q") or "").strip()
        if q:
            # Turkish İ/ı-aware case folding, same as the product list search.
            from functools import reduce
            import operator
            variants = _tr_ci_variants(q)

            def _fq(field):
                return reduce(operator.or_,
                              (_Q(**{f"{field}__icontains": v}) for v in variants))
            qs = qs.filter(_fq("reason") | _fq("reference") | _fq("product__name")
                           | _fq("product__sku") | _fq("stock_item__barcode"))

        from decimal import Decimal as _D
        min_qty = (request.GET.get("min_qty") or "").strip().replace(",", ".")
        max_qty = (request.GET.get("max_qty") or "").strip().replace(",", ".")
        try:
            if min_qty:
                qs = qs.filter(quantity__gte=_D(min_qty))
        except Exception:
            pass
        try:
            if max_qty:
                qs = qs.filter(quantity__lte=_D(max_qty))
        except Exception:
            pass

        # Quick stats — computed BEFORE the category/type filter so
        # picking a category doesn't zero the other cards.
        from django.db.models import Sum
        in_total = qs.filter(movement_type="in").aggregate(s=Sum("quantity"))["s"] or 0
        out_total = qs.filter(movement_type="out").aggregate(s=Sum("quantity"))["s"] or 0
        net = (in_total or 0) - (out_total or 0)
        order_count = qs.filter(_order_movement_q()).count()

        # Category filter — same semantics as the global feed: order
        # movements are isolated by their reason/reference shapes and
        # excluded from the raw in/out/adjustment buckets.
        kind = (request.GET.get("kind") or "").strip()
        if kind == "order":
            qs = qs.filter(_order_movement_q())
        elif kind in ("in", "out", "adjustment"):
            qs = qs.filter(movement_type=kind).exclude(_order_movement_q())

        # Legacy raw type filter (kept for old bookmarked URLs).
        if types_param:
            wanted = [t.strip() for t in types_param.split(",") if t.strip()]
            qs = qs.filter(movement_type__in=wanted)

        # "Hide reversed pairs" toggle — see _reversed_pair_ids for details.
        hide_reversed = (request.GET.get("hide_reversed") or "").strip() in ("1", "true", "on")
        if hide_reversed:
            hidden_ids = _reversed_pair_ids(qs)
            if hidden_ids:
                qs = qs.exclude(pk__in=hidden_ids)

        qs = qs.order_by("-created_at")

        paginator = Paginator(qs, 50)
        try:
            page = paginator.page(request.GET.get("page", 1))
        except (EmptyPage, PageNotAnInteger, ValueError):
            page = paginator.page(1)

        # Product dropdown options
        products = WarehouseProduct.objects.filter(warehouse_id__in=scope_ids).order_by("name").values("id", "name", "sku")

        # Preserve filter querystring for pagination links (without page key)
        qd = request.GET.copy()
        qd.pop("page", None)
        filter_qs = qd.urlencode()

        return render(request, self.template_name, {
            "warehouse": warehouse,
            "page_obj": page,
            "paginator": paginator,
            "movements": _decorate_movements(list(page.object_list)),
            "in_total": in_total,
            "out_total": out_total,
            "net": net,
            "order_count": order_count,
            "products": list(products),
            "filter_qs": filter_qs,
            "filters": {
                "type": types_param,
                "kind": kind,
                "from": date_from,
                "to": date_to,
                "product": product_pk,
                "q": q,
                "min_qty": min_qty,
                "max_qty": max_qty,
                "hide_reversed": hide_reversed,
            },
        })


@method_decorator(login_required, name='dispatch')
class WarehouseProductEdit(View):
    """POST endpoint that updates editable WarehouseProduct fields.
    On price change, also recomputes cost_usd / cost_try so the
    warehouse total-value rollup is accurate. Emits an "adjustment"
    movement only when quantity is manually overridden so the
    timeline reflects the change."""

    def post(self, request, warehouse_pk, product_pk):
        warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
        product = get_object_or_404(WarehouseProduct, pk=product_pk, warehouse=warehouse)

        name = (request.POST.get("name") or "").strip()
        sku = (request.POST.get("sku") or "").strip()
        barcode = (request.POST.get("barcode") or "").strip()
        model = (request.POST.get("model") or "").strip()
        purchase_price_raw = (request.POST.get("purchase_price") or "").strip().replace(",", ".")
        purchase_currency = (request.POST.get("purchase_currency") or "USD").strip().upper()
        quantity_raw = (request.POST.get("quantity") or "").strip().replace(",", ".")
        if _is_negative_price(purchase_price_raw):
            return JsonResponse(
                {"success": False, "error": _negative_price_message()}, status=400)
        # Optional: explicitly move this variant under a different catalog
        # main product (the base title typed/picked in the edit modal).
        catalog_base = (request.POST.get("catalog_base_name") or "").strip()

        # The SKU is the catalog variant's and is renamed there, never from
        # a shelf: a warehouse screen types a SKU only once, when new stock
        # creates its variant. The same goes for moving the variant under
        # another main product. Renamed here, the variant was renamed behind
        # the catalog's back, and a base code in the SKU moved it.
        if product.catalog_variant_id:
            if (sku or "") != (product.sku or ""):
                return JsonResponse({"success": False, "error": _gettext(
                    "The SKU belongs to the catalog: rename it on the "
                    "product's page in the catalog.")}, status=400)
            if catalog_base:
                return JsonResponse({"success": False, "error": _gettext(
                    "Move it to another main product on the product's page "
                    "in the catalog.")}, status=400)

        changes = []
        update_fields = ["updated_at"]

        if name and name != product.name:
            product.name = name; update_fields.append("name"); changes.append(f"name → {name}")
        # SKU / barcode can be cleared by sending empty string.
        if (sku or "") != (product.sku or ""):
            product.sku = sku or None; update_fields.append("sku"); changes.append("sku updated")
        if (barcode or "") != (product.barcode or ""):
            product.barcode = barcode or None; update_fields.append("barcode"); changes.append("barcode updated")
        if (model or "") != (product.model or ""):
            product.model = model or None; update_fields.append("model"); changes.append("model updated")

        # Purchase price + currency — recompute cost_usd / cost_try so
        # warehouse value rollup stops showing $0 for products that
        # only had purchase_price set previously.
        if purchase_price_raw:
            try:
                pp = Decimal(purchase_price_raw)
                # The edit modal always re-posts the prefilled price, so
                # only record a change when the value/currency actually
                # differ — else every no-op save spams the activity feed.
                price_changed = (
                    product.purchase_price is None
                    or pp != product.purchase_price
                    or purchase_currency != (product.purchase_currency or "").upper()
                )
                product.purchase_price = pp
                product.purchase_currency = purchase_currency
                update_fields.extend(["purchase_price", "purchase_currency"])
                product.cost_usd, product.cost_try = _PurchaseRates().costs(pp, purchase_currency)
                update_fields.extend(["cost_usd", "cost_try"])
                if price_changed:
                    changes.append(f"price → {pp} {purchase_currency}")
            except (InvalidOperation, TypeError):
                pass

        # Manual quantity override — record as adjustment movement so
        # the audit trail explains the delta.
        if quantity_raw:
            try:
                new_qty = Decimal(quantity_raw)
                old_qty = product.quantity or Decimal("0")
                if new_qty != old_qty:
                    delta = new_qty - old_qty
                    product.quantity = new_qty
                    update_fields.append("quantity")
                    StockMovement.objects.create(
                        product=product,
                        stock_item=None,
                        movement_type="adjustment",
                        quantity=abs(delta),
                        reason=f"Manual adjustment: {old_qty}m → {new_qty}m",
                        reference="Product edit",
                        created_by=request.user if request.user.is_authenticated else None,
                    )
                    changes.append(f"qty {old_qty} → {new_qty}")
            except (InvalidOperation, TypeError):
                pass

        product.save(update_fields=list(set(update_fields)))

        # Log non-quantity edits (name/SKU/barcode/model/price) as a
        # zero-meter adjustment so the activity feed shows every product
        # change. Quantity overrides already logged their own movement.
        non_qty_changes = [c for c in changes if not c.startswith("qty ")]
        if non_qty_changes:
            try:
                StockMovement.objects.create(
                    product=product,
                    stock_item=None,
                    movement_type="adjustment",
                    quantity=Decimal("0"),
                    reason=("Product edited: " + "; ".join(non_qty_changes))[:255],
                    reference="Product edit",
                    created_by=request.user if request.user.is_authenticated else None,
                )
            except Exception:
                pass  # audit logging must never block the edit itself

        # Keep the hidden catalog in sync: if the SKU/name changed (or the
        # user re-pointed the main product), re-link the catalog variant to
        # the correct main product and rename variant_sku to match.
        catalog_warning = None
        catalog_info = None
        sku_changed = "sku updated" in changes
        name_changed = any(c.startswith("name →") for c in changes)
        if (product.catalog_variant_id or catalog_base) and (sku_changed or name_changed or catalog_base):
            try:
                from .catalog_sync import resync_warehouse_product
                variant, catalog_warning = resync_warehouse_product(
                    product, base_override=catalog_base or None)
                if variant:
                    catalog_info = {
                        "variant_id": variant.id,
                        "variant_sku": variant.variant_sku,
                        "product_id": variant.product_id,
                        "product_title": variant.product.title,
                        "product_sku": variant.product.sku,
                    }
            except Exception as exc:
                import traceback
                traceback.print_exc()
                catalog_warning = _gettext("Catalogue sync error: %(error)s") % {"error": exc}

        # Same SKU = same variant: if editing made this product's SKU match
        # OTHER products in the warehouse, merge them into this one so they stop
        # appearing as duplicate rows (stock_items + movements moved here, qty re-rolled).
        merged_dupes = 0
        if product.sku:
            product, merged_dupes = _merge_warehouse_dupes_by_sku(
                warehouse, product.sku, keep=product)

        return JsonResponse({
            "success": True,
            "changes": changes,
            "merged_duplicates": merged_dupes,
            "catalog": catalog_info,
            "catalog_warning": catalog_warning,
            "product": {
                "id": product.pk,
                "name": product.name,
                "sku": product.sku,
                "barcode": product.barcode,
                "quantity": float(product.quantity or 0),
                "purchase_price": float(product.purchase_price or 0),
                "purchase_currency": product.purchase_currency,
                "cost_usd": float(product.cost_usd or 0),
            },
        })


@method_decorator(login_required, name='dispatch')
class WarehouseProductDelete(View):
    """Delete a WarehouseProduct entirely. Cascades to rolls + movements
    via the model FK delete behaviour. Before deleting we drop a final
    "adjustment" movement on the warehouse-wide ledger? — no, since
    deleting the product also deletes its movements. The user must
    confirm via POST; the warehouse total updates automatically."""

    def post(self, request, warehouse_pk, product_pk):
        warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
        product = get_object_or_404(WarehouseProduct, pk=product_pk, warehouse=warehouse)
        if not _is_admin(request.user):
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": _gettext("Only an admin can delete products.")}, status=403)
            messages.error(request, _gettext("Only an admin can delete products."))
            return redirect("operating:warehouse_product_detail", warehouse.pk, product.pk)
        name = product.name
        product.delete()  # cascades to rolls + movements
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({
                "success": True,
                "redirect_url": reverse("operating:warehouse_detail", args=[warehouse.pk]),
            })
        messages.success(request, f"Product '{name}' deleted")
        return redirect("operating:warehouse_detail", warehouse.pk)


@method_decorator(login_required, name='dispatch')
class WarehouseRollDelete(View):
    """Delete a specific roll. This is a CORRECTION, not a sale: we log an
    ADJUSTMENT movement (so the timeline still shows the roll was removed)
    and decrement the parent quantity — but it must NOT count as a stock
    OUT. Real stock-out happens later, when an order is completed."""

    def post(self, request, warehouse_pk, product_pk, roll_pk):
        warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
        product = get_object_or_404(WarehouseProduct, pk=product_pk, warehouse=warehouse)
        roll = get_object_or_404(WarehouseProductItem, pk=roll_pk, product=product)

        # Don't delete a roll that's actively reserved for an order.
        from .models import OrderStockReservation
        if OrderStockReservation.objects.filter(stock_item=roll, consumed=False).exists():
            return JsonResponse({"success": False,
                "error": _gettext("This stock item is reserved on an active order — remove it from that order's packing first.")}, status=409)

        reason = (request.POST.get("reason") or "").strip() or "Roll deleted"
        remaining = (
            roll.quantity_remaining
            if roll.quantity_remaining is not None
            else (roll.quantity or Decimal("0"))
        )

        # Decrement parent quantity for whatever was still on the roll.
        if remaining and remaining > 0:
            product.quantity = max(
                Decimal("0"), (product.quantity or Decimal("0")) - remaining
            )
            product.save(update_fields=["quantity", "updated_at"])

        # ADJUSTMENT (correction) — NOT an "out", so it never inflates the
        # Stock OUT total. Keep `stock_item=None` because the FK would dangle
        # after the delete; embed the roll's identity in the reason.
        StockMovement.objects.create(
            product=product,
            stock_item=None,
            movement_type="adjustment",
            quantity=remaining or Decimal("0"),
            reason=f"{reason} (roll #{roll.pk}"
                   + (f" · {roll.barcode}" if roll.barcode else "")
                   + ")",
            reference=roll.barcode or f"roll#{roll.pk}",
            created_by=request.user if request.user.is_authenticated else None,
        )

        roll.delete()
        # The catalog variant mirrors this row's quantity; without this it
        # keeps the pre-delete figure forever, so a variant with no stock
        # left still reads "33.66" everywhere the catalog is quoted — the
        # intake chips, the existing-variant badge, the storefront.
        _resync_wp_catalog(product)

        return JsonResponse({
            "success": True,
            "product": {
                "id": product.pk,
                "quantity": float(product.quantity or 0),
                "rolls_count": product.stock_items.count(),
                "active_rolls_count": product.stock_items.exclude(status="consumed").count(),
            },
        })


@method_decorator(login_required, name='dispatch')
class WarehouseRollBulkDelete(View):
    """Delete MANY rolls (stock_items) at once — same CORRECTION semantics as the
    single delete: each removed roll logs an ADJUSTMENT movement and decrements
    the parent quantity once, all in one transaction. Accepts `stock_item_ids` as a
    repeated form field or a JSON list."""

    def post(self, request, warehouse_pk, product_pk):
        from django.db import transaction
        warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
        product = get_object_or_404(WarehouseProduct, pk=product_pk, warehouse=warehouse)

        raw_ids = request.POST.getlist("stock_item_ids")
        # Only touch request.body for a JSON payload — reading it after the form
        # POST stream was parsed raises RawPostDataException.
        if not raw_ids and "application/json" in (request.content_type or ""):
            try:
                payload = json.loads((request.body or b"").decode("utf-8") or "{}")
                raw_ids = payload.get("stock_item_ids") or []
            except (ValueError, UnicodeDecodeError):
                raw_ids = []
        ids = []
        for x in raw_ids:
            try:
                ids.append(int(x))
            except (TypeError, ValueError):
                pass
        if not ids:
            return JsonResponse({"success": False, "error": _gettext("No stock item was selected to delete.")}, status=400)

        reason = (request.POST.get("reason") or "").strip() or "Bulk roll delete"
        rolls = list(WarehouseProductItem.objects.filter(pk__in=ids, product=product))
        if not rolls:
            return JsonResponse({"success": False, "error": _gettext("The selected rolls were not found.")}, status=404)

        # Don't delete rolls actively reserved for an order — their hold
        # would be silently lost. Skip them and report the count.
        from .models import OrderStockReservation
        reserved_ids = set(OrderStockReservation.objects
                           .filter(stock_item__in=rolls, consumed=False)
                           .values_list("stock_item_id", flat=True))
        skipped = len(reserved_ids)
        rolls = [r for r in rolls if r.id not in reserved_ids]
        if not rolls:
            return JsonResponse({"success": False, "skipped": skipped,
                "error": _gettext("The selected rolls are reserved on active orders — not deleted. Remove them from packing first.")}, status=409)

        deleted = 0
        with transaction.atomic():
            qty = product.quantity or Decimal("0")
            for roll in rolls:
                remaining = (roll.quantity_remaining if roll.quantity_remaining is not None
                             else (roll.quantity or Decimal("0")))
                if remaining and remaining > 0:
                    qty = max(Decimal("0"), qty - remaining)
                StockMovement.objects.create(
                    product=product, stock_item=None, movement_type="adjustment",
                    quantity=remaining or Decimal("0"),
                    reason=f"{reason} (roll #{roll.pk}"
                           + (f" · {roll.barcode}" if roll.barcode else "") + ")",
                    reference=roll.barcode or f"roll#{roll.pk}",
                    created_by=request.user if request.user.is_authenticated else None,
                )
                roll.delete()
                deleted += 1
            product.quantity = qty
            product.save(update_fields=["quantity", "updated_at"])
        _resync_wp_catalog(product)            # see WarehouseRollDelete

        return JsonResponse({
            "success": True, "deleted": deleted, "skipped": skipped,
            "product": {
                "id": product.pk,
                "quantity": float(product.quantity or 0),
                "rolls_count": product.stock_items.count(),
                "active_rolls_count": product.stock_items.exclude(status="consumed").count(),
            },
        })


# Why a stock item's quantity changed, as its edit box asks. The box holds
# one number, but different things can be behind it moving, and each
# belongs somewhere else in the ledger:
#   correction — re-measured: the item never held what was recorded. Ours
#                to bear, so the difference is inventory shrinkage (5120),
#                either way, and the purchase is left alone
#   supplier   — the supplier delivered a different quantity: the purchase
#                line moves by the same amount, and with it what they are owed
#   sample     — taken out for a client (5110)
#   display    — cut for the showroom or a trade show (5110)
#   loss       — lost, damaged or defective (5120)
# The first two correct what was RECEIVED. The rest take stock out of an
# item whose received quantity stays as it was.
#
# A sale is not on the list. Goods sold leave on an order, which posts
# their cost when it ships; a second way to say "sold" here would put cost
# in 5000 with no revenue beside it.
#
# Nobody but the person at the shelf can tell these apart, which is why the
# box asks rather than guesses: invoice 117 is what guessing "supplier" cost,
# and guessing nothing at all is how 1300 came to disagree with the shelves.
ROLL_CHANGE_REASONS = ("correction", "supplier", "sample", "display", "loss")
_ROLL_TAKE_OUT_PURPOSE = {"sample": "sample", "display": "display", "loss": "loss"}
# What the bare stock-out endpoint also takes: no purpose at all, which is
# the unspecified stock-out it has always recorded as cost of goods sold.
_STOCK_OUT_PURPOSES = ("", *_ROLL_TAKE_OUT_PURPOSE.values())
# The stored reason of a stock-in that no purchase brought, by its purpose
# (StockMovement.UNPURCHASED_PURPOSES). Both are _REASON_PREFIXES entries.
_UNPURCHASED_REASON = {"opening": "Opening stock", "found": "Found item"}


def _purchase_behind(roll):
    """The received purchase this stock item arrived on, or None.

    A draft is still an order and a cancelled one is nothing, so neither
    has a debt a correction could move."""
    line = roll.purchase_invoice_item
    if line is None:
        return None
    invoice = line.invoice
    if invoice.type != "purchase" or invoice.status in ("ordered", "cancelled"):
        return None
    return invoice


def _move_purchase_line(roll, delta, *, user=None, member=None):
    """Move the purchase line a stock item arrived on by `delta`, and what
    the supplier is owed with it.

    The same steps the purchase form takes for a re-measured roll
    (perform_purchase_edit), for the one line: the posted debt is refreshed
    in place, and it is that movement which carries the change to 1300 — so
    the stock row written beside this posts nothing."""
    from accounting.models_accounts import Invoice
    from accounting.purchase_audit import log_purchase
    from accounting.services_accounts import sync_purchase_invoice_items

    line = roll.purchase_invoice_item
    invoice = Invoice.objects.select_for_update().get(pk=line.invoice_id)
    was = line.quantity
    sync_purchase_invoice_items(
        invoice, [{"invoice_item_id": line.pk, "quantity": was + delta}], member=member)
    invoice.refresh_from_db()
    invoice.recompute_payment(save=True)
    invoice.resync_posted_movement(user=user)
    log_purchase(invoice, "item_updated", field="quantity", item_label=line.description,
                 old=was, new=was + delta, user=user)
    return invoice


def _sample_client(request):
    """(contact, company, name) for the client a sample is posted with.

    A sample names a CRM record, not a name typed in a box: what a client
    has been given is only worth knowing if it can be read back off their
    page, and a name cannot be joined on. All three are None when the post
    names nobody the CRM knows."""
    from .samples import sample_client

    contact, company = sample_client(request.POST.get("client_type"),
                                     request.POST.get("client_pk"))
    client = contact or company
    return contact, company, (client.name if client else None)


def _record_stock_out(product, roll, amount, *, purpose="", reference="", note="", user=None,
                      contact=None, company=None, package=None):
    """Take `amount` out of a product — off `roll`, when one is named — and
    write the stock-out. The caller has checked all of it.

    Returns the holds trimmed to fit what is left on the item."""
    trimmed = []
    if roll is not None:
        roll_rem = roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity
        roll.quantity_remaining = (roll_rem or Decimal("0")) - amount
        # Update status based on remaining.
        if roll.quantity_remaining <= Decimal("0"):
            roll.status = "consumed"
        elif roll.quantity_remaining < (roll.quantity or Decimal("0")):
            roll.status = "partial"
        roll.save(update_fields=["quantity_remaining", "status"])
        # Same rule as the roll edit: meters taken off by hand cannot
        # stay reserved for an order.
        trimmed = _clamp_reservations_to_roll(roll, user=user)

    # Drop the parent quantity.
    product.quantity = (product.quantity or Decimal("0")) - amount
    product.save(update_fields=["quantity", "updated_at"])

    if purpose == "sample":
        reason = f"Sample for {reference}" + (f" — {note}" if note else "")
    elif purpose == "display":
        reason = "Display" + (f" — {note}" if note else "")
    elif purpose == "loss":
        reason = "Lost, damaged or defective" + (f" — {note}" if note else "")
    else:
        reason = note or "Manual stock-out"
    StockMovement.objects.create(
        product=product,
        stock_item=roll,
        movement_type="out",
        purpose=purpose,
        quantity=amount,
        reason=reason[:255],
        reference=reference or None,
        contact=contact,
        company=company,
        sample_package=package,
        created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
    )
    return trimmed


@method_decorator(login_required, name='dispatch')
class WarehouseRollEdit(View):
    """Edit ONE roll: barcode, meters, lot_number. Changing meters
    re-rolls the parent product.quantity (recomputed from all rolls) and
    logs an adjustment; the linked catalog variant quantity follows.

    A changed quantity comes with `change_reason` (ROLL_CHANGE_REASONS)
    and a free `note`; a sample also names the CRM record it went to, as
    `client_type` (contact / company) and `client_pk`. A caller that sends
    no reason is correcting the item, which is what this endpoint did
    before it asked."""

    def post(self, request, warehouse_pk, product_pk, roll_pk):
        from django.db import transaction
        from django.db.models import Sum, F
        from django.db.models.functions import Coalesce
        warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
        product = get_object_or_404(WarehouseProduct, pk=product_pk, warehouse=warehouse)
        roll = get_object_or_404(WarehouseProductItem, pk=roll_pk, product=product)

        change_reason = (request.POST.get("change_reason") or "correction").strip()
        if change_reason not in ROLL_CHANGE_REASONS:
            return JsonResponse({"success": False, "error": _gettext("Unknown reason.")}, status=400)
        note = (request.POST.get("note") or "").strip()
        contact = company = reference = None

        changes = []
        roll_fields = []

        # ── Barcode (required, and unique across EVERY warehouse) ──
        barcode = (request.POST.get("barcode") or "").strip()
        if (barcode or "") != (roll.barcode or ""):
            # A stock item must keep a barcode. Editing one away used to be allowed
            # and left stock that picking cannot scan — the same state the
            # scan form now refuses to create.
            if not barcode and roll.barcode:
                return JsonResponse({"success": False,
                                     "error": _gettext("A barcode is required — a roll's barcode can't be removed.")},
                                    status=400)
            # Scoped to the whole system, matching the DB's unique constraint.
            # Checking only this warehouse passed codes that the database then
            # rejected, turning a correctable mistake into a 500.
            if barcode and _barcode_taken(barcode, exclude_roll_ids=(roll.pk,)):
                return JsonResponse({"success": False,
                                     "error": _gettext("This barcode is already used on another roll.")},
                                    status=400)
            roll.barcode = barcode or None
            roll_fields.append("barcode"); changes.append("barcode")

        # ── Lot number ──
        lot = (request.POST.get("lot_number") or "").strip()
        if (lot or "") != (roll.lot_number or ""):
            roll.lot_number = lot or None
            roll_fields.append("lot_number"); changes.append("lot")

        # ── Note ──
        # Only when the form sent one: other callers post to this view
        # without the field, and their silence must not wipe a note.
        if "item_notes" in request.POST:
            notes = (request.POST.get("item_notes") or "").strip()
            if notes != (roll.notes or ""):
                roll.notes = notes or None
                roll_fields.append("notes"); changes.append("note")

        # ── Factory-second flag ──
        # Checkbox posts "on"/"1"/"true" when ticked, absent when not.
        new_is_second = (request.POST.get("is_second") or "").strip().lower() in ("1", "true", "on")
        if new_is_second != bool(roll.is_second):
            roll.is_second = new_is_second
            roll_fields.append("is_second"); changes.append("is_second")

        # ── Meters (full length); keep any already-consumed amount ──
        meters_raw = (request.POST.get("quantity") or "").strip().replace(",", ".")
        meters_changed = False
        take_out = Decimal("0")      # what leaves, when the reason is a stock-out
        purchase = None              # the purchase to correct, when it is the supplier's
        old_full = new_full = roll.quantity or Decimal("0")
        old_remaining = roll.quantity_remaining if roll.quantity_remaining is not None else old_full
        if meters_raw:
            try:
                new_full = Decimal(meters_raw)
            except (InvalidOperation, TypeError):
                return JsonResponse({"success": False, "error": _gettext("Invalid meter value.")}, status=400)
            if new_full != old_full and change_reason in _ROLL_TAKE_OUT_PURPOSE:
                # Stock taken out: the item was received at the length it
                # has, and the difference is what left it.
                take_out = old_full - new_full
                if take_out <= 0:
                    return JsonResponse({"success": False,
                                         "error": _gettext("Only a smaller quantity can be taken out.")},
                                        status=400)
                if take_out > old_remaining:
                    return JsonResponse({"success": False,
                                         "error": _gettext("Only %(left)s is left on this item.")
                                                  % {"left": f"{old_remaining:.2f}"}},
                                        status=400)
                if change_reason == "sample":
                    contact, company, reference = _sample_client(request)
                    if reference is None:
                        return JsonResponse({"success": False,
                                             "error": _gettext("Choose the client the sample went to.")},
                                            status=400)
            else:
                if new_full != old_full and change_reason == "supplier":
                    purchase = _purchase_behind(roll)
                    if purchase is None:
                        return JsonResponse({
                            "success": False,
                            "error": _gettext("This item is not on a received purchase, so there is "
                                              "no supplier to correct it with.")}, status=400)
                    # The same line the purchase form draws: once meters
                    # have gone out, the item's length is that shipment's
                    # record too.
                    if _roll_meters_out(roll) > 0:
                        return JsonResponse({
                            "success": False,
                            "error": _gettext("Some of this item has already gone out, so its "
                                              "purchase can't be corrected by it.")}, status=400)
                    if roll.purchase_invoice_item.quantity + (new_full - old_full) <= 0:
                        return JsonResponse({
                            "success": False,
                            "error": _gettext("That would leave nothing on the purchase line. "
                                              "Correct it on the purchase instead.")}, status=400)
                try:
                    meters_changed = _set_roll_length(roll, new_full)
                except RollLengthError as exc:
                    return JsonResponse({"success": False, "error": str(exc)}, status=400)
                if meters_changed:
                    roll_fields.extend(["quantity", "quantity_remaining", "status"])
                    changes.append("quantity")

        user = request.user if request.user.is_authenticated else None
        trimmed, grown = [], []
        # One transaction: the item, its product, the stock row and — for a
        # supplier's correction — the purchase either all move or none do.
        with transaction.atomic():
            if roll_fields:
                roll.save(update_fields=list(set(roll_fields)))

            if take_out:
                trimmed = _record_stock_out(
                    product, roll, take_out,
                    purpose=_ROLL_TAKE_OUT_PURPOSE[change_reason],
                    reference=reference or "", note=note, user=user,
                    contact=contact, company=company)
                changes.append("quantity")

            if meters_changed:
                # A shortened roll cannot keep holding the meters it no longer
                # has. Without this the order goes on displaying the old reserved
                # figure and the meters stay blocked for everyone else.
                trimmed = _clamp_reservations_to_roll(roll, user=request.user)
                # ...and a roll sold whole takes its order with it when it turns
                # out longer.
                grown = _grow_whole_roll_hold(roll, old_remaining, user=request.user)

                # Recompute the parent quantity authoritatively from its rolls
                # (current stock = remaining meters, falling back to full meters).
                total = product.stock_items.aggregate(
                    s=Coalesce(Sum(Coalesce(F("quantity_remaining"), F("quantity"))),
                               Decimal("0"),
                               output_field=DecimalField(max_digits=18, decimal_places=2)))["s"]
                old_qty = product.quantity or Decimal("0")
                if total != old_qty:
                    product.quantity = total
                    product.save(update_fields=["quantity", "updated_at"])
                # No catalog mirror: the variant reads this WarehouseProduct
                # (and every other row for the same SKU) through live_quantity.

                # What is left on the item moved by this much, and that —
                # not the product total, which also absorbs whatever else
                # had drifted — is what the stock is worth less or more.
                delta = (roll.quantity_remaining or Decimal("0")) - old_remaining
                if purchase is not None:
                    StockMovement.objects.create(
                        product=product, stock_item=roll, movement_type="adjustment",
                        quantity=delta,
                        reason=(f"Roll length corrected on purchase {purchase.display_number} "
                                f"({old_full:.2f} → {new_full:.2f})"
                                + (f" — {note}" if note else ""))[:255],
                        reference=roll.barcode or f"Roll #{roll.pk}",
                        created_by=user,
                    )
                    purchase = _move_purchase_line(
                        roll, new_full - old_full, user=user,
                        member=getattr(request.user, "member", None))
                else:
                    StockMovement.objects.create(
                        product=product, stock_item=roll, movement_type="adjustment",
                        purpose="correction", quantity=delta,
                        reason=(
                            f"Roll meters edited (roll: {old_full:.2f}m → {new_full:.2f}m; "
                            f"total: {old_qty:.2f}m → {total:.2f}m)"
                            + (f" — {note}" if note else "")
                        )[:255],
                        reference=roll.barcode or f"Roll #{roll.pk}",
                        created_by=user,
                    )

        return JsonResponse({
            "success": True,
            "changes": changes,
            # The purchase a supplier's correction moved, so the page can
            # say what it now comes to.
            "purchase": ({"number": purchase.display_number,
                          "total": float(purchase.total or 0)}
                         if (purchase is not None and meters_changed) else None),
            "roll": {
                "id": roll.pk,
                "barcode": roll.barcode,
                "quantity": float(roll.quantity or 0),
                "quantity_remaining": float(roll.quantity_remaining or 0) if roll.quantity_remaining is not None else None,
                "lot_number": roll.lot_number,
                "is_second": bool(roll.is_second),
            },
            "product_quantity": float(product.quantity or 0),
            # Named, not just counted: an order's reserved figure moving
            # because of an edit made on the warehouse page is exactly the
            # kind of change that needs to be told, not discovered.
            "reservations_trimmed": trimmed,
            "reservations_grown": grown,
        })


@method_decorator(login_required, name='dispatch')
class WarehouseStockOut(View):
    """POST endpoint to record manual stock-out from a product. Body:
        amount: decimal, in the product's unit
        stock_item_id (optional): consume from a specific stock item
        purpose (optional): "sample" for a sample given to a client
        reason (optional)
        client_type, client_pk: for a sample, the CRM record it went to
        reference (optional): free reference for any other stock-out
    Returns JSON with the updated totals.

    A sample needs its stock item and its client. The item is what values
    it — its cost goes to marketing expenses, not cost of goods sold — and
    the client is what lets it be read back off that client's page."""

    def post(self, request, warehouse_pk, product_pk):
        warehouse = get_object_or_404(Warehouse, pk=warehouse_pk)
        product = get_object_or_404(
            WarehouseProduct, pk=product_pk, warehouse=warehouse,
        )
        amount_raw = (request.POST.get("amount") or "").strip().replace(",", ".")
        try:
            amount = Decimal(amount_raw)
        except (InvalidOperation, TypeError):
            return JsonResponse({"success": False, "error": "Invalid amount"}, status=400)
        if amount <= 0:
            return JsonResponse({"success": False, "error": "Amount must be positive"}, status=400)
        if amount > (product.quantity or Decimal("0")):
            return JsonResponse({
                "success": False,
                "error": f"Only {product.quantity}m available",
            }, status=400)

        purpose = (request.POST.get("purpose") or "").strip()
        if purpose not in _STOCK_OUT_PURPOSES:
            return JsonResponse({"success": False, "error": "Unknown purpose"}, status=400)
        reference = (request.POST.get("reference") or "").strip()
        contact = company = None

        roll = None
        trimmed = []
        # The form used to send the item as "roll_id" while this read
        # "stock_item_id", so picking an item did nothing: the product total
        # dropped and the item kept its quantity. Both names are read now.
        stock_item_id = request.POST.get("stock_item_id") or request.POST.get("roll_id")
        if purpose == "sample":
            if not stock_item_id:
                return JsonResponse({"success": False,
                                     "error": str(gettext_lazy("Choose the item the sample was taken from."))},
                                    status=400)
            contact, company, reference = _sample_client(request)
            if reference is None:
                return JsonResponse({"success": False,
                                     "error": _gettext("Choose the client the sample went to.")},
                                    status=400)
        if stock_item_id:
            roll = product.stock_items.filter(pk=stock_item_id).first()
            if not roll:
                return JsonResponse({"success": False, "error": "Roll not found"}, status=404)
            roll_rem = roll.quantity_remaining if roll.quantity_remaining is not None else roll.quantity
            if amount > (roll_rem or Decimal("0")):
                return JsonResponse({
                    "success": False,
                    "error": f"Only {roll_rem}m left on this roll",
                }, status=400)
        elif product.stock_items.exclude(status="consumed").exists():
            # The shelves are valued item by item. Taken off the product's
            # total alone, the stock would leave the ledger and stay on
            # every item — and the two would disagree by exactly this much.
            return JsonResponse({"success": False,
                                 "error": _gettext("Choose the item it was taken from.")},
                                status=400)

        trimmed = _record_stock_out(
            product, roll, amount, purpose=purpose, reference=reference,
            note=(request.POST.get("reason") or "").strip(), user=request.user,
            contact=contact, company=company)

        return JsonResponse({
            "success": True,
            "product": {
                "id": product.pk,
                "quantity": float(product.quantity or 0),
                "rolls_count": product.stock_items.count(),
                "active_rolls_count": product.stock_items.exclude(status="consumed").count(),
            },
            "reservations_trimmed": trimmed,
        })


def _scan_new_variant(request, sku, name, barcode):
    """File a scanned label the catalog has not got as a new variant, under
    the main product picked on the form or the one its SKU and name derive.
    Returns (catalog_info, None), or (None, why) when the catalog can't take
    it — then nothing is shelved, since stock is always a catalog variant."""
    from marketing.models import Product as _Prod
    from .catalog_sync import CatalogSyncConflict, derive_catalog, sync_roll_to_catalog

    if not sku:
        return None, _gettext("A SKU is needed: stock is always a catalog variant.")
    cp = derive_catalog(sku, name)
    base_name = (request.POST.get("catalog_base_name") or cp["base_name"] or name).strip()
    attribute_name = (request.POST.get("catalog_attribute") or cp["attribute_name"] or "").strip() or None
    attribute_value = (request.POST.get("catalog_value") or cp["attribute_value"] or "").strip() or None
    manual_pid = (request.POST.get("catalog_base_product_id") or "").strip()
    existing_base = _Prod.objects.filter(pk=int(manual_pid)).first() if manual_pid.isdigit() else None
    # The values box sends every value the variant has ([[name, value]]).
    # Without it, a SKU with a dot is read the way the box reads it — from
    # the variant it is a change of — and not as one colour made of
    # everything after the dot ("v106-320-crystal").
    attributes = None
    try:
        sent = json.loads(request.POST.get("catalog_values") or "null")
    except ValueError:
        sent = None
    if isinstance(sent, list):
        attributes = [(str(p[0]), str(p[1])) for p in sent
                      if isinstance(p, (list, tuple)) and len(p) == 2 and str(p[0]).strip() and str(p[1]).strip()]
        # What the box says is all there is: no guess from the label behind it.
        attribute_name = attribute_value = None
    elif "." in sku and not request.POST.get("catalog_value"):
        from marketing.variant_sku import read_variant_sku
        read = read_variant_sku(sku)
        if read["ask"]:
            return None, _gettext("More than one meaning: {parts}. Choose which.").format(
                parts=", ".join(read["ask"]))
        if read["values"] and not read["unread"]:
            attributes = [(v["attribute"], v["value"]) for v in read["values"]]
            if existing_base is None and read["product"]:
                existing_base = _Prod.objects.filter(pk=read["product"]["id"]).first()
    if attributes:
        attribute_name = attributes[0][0]
        attribute_value = attributes[0][1]
    from django.db import transaction
    try:
        # Its own savepoint: a refusal takes back a main product the sync
        # made before it found the clash.
        with transaction.atomic():
            cat_product, cat_variant, p_created, v_created = sync_roll_to_catalog(
                base_name=base_name, attribute_name=attribute_name, attribute_value=attribute_value,
                attributes=attributes or None,
                variant_sku=sku, variant_barcode=barcode, existing_base_product=existing_base,
            )
    except CatalogSyncConflict as exc:
        return None, str(exc)
    return {
        "product_id": cat_product.id,
        "product_title": cat_product.title,
        "product_created": p_created,
        "variant_id": cat_variant.id,
        "variant_sku": cat_variant.variant_sku,
        "variant_created": v_created,
        "attribute_name": attribute_name,
        "attribute_value": attribute_value,
    }, None


@method_decorator(login_required, name='dispatch')
class WarehouseRollScan(View):
    """POST endpoint hit by the camera scanner.

    Expects multipart form-data with:
      - image: the captured frame (JPEG/PNG)
      - sku, name, meters (optional overrides if user has already confirmed in UI)
      - commit: 'true' to actually save; otherwise just OCR + return.
      - reason: on commit, why the item is being added with no purchase
        behind it (StockMovement.UNPURCHASED_PURPOSES). REQUIRED.

    Two-phase flow so the UI can confirm OCR'd values before writing. The
    image is optional on commit: an item whose barcode was scanned in the
    lookup can be typed in without photographing its label.

    Stock added here was not bought on the way in — a purchase is received
    on the goods receipt page, which posts what is owed for it. So the item
    says which of two things it is, and that decides where its value comes
    from in the ledger (services_posting.UNPURCHASED_STOCK_CONTRA):

      opening   the warehouse's stock is being recorded for the first time
      found     that was already done, and this item was missed
    """

    def post(self, request, pk):
        from erp.roles import is_sales_rep as _is_sales_rep
        warehouse = get_object_or_404(Warehouse, pk=pk)
        image = request.FILES.get("image")
        commit = (request.POST.get("commit") or "").lower() == "true"

        # ── Phase 1: pure OCR (called with commit=false) ────────
        if not commit:
            if not image:
                return JsonResponse({"success": False, "error": "No image uploaded"}, status=400)
            raw, parsed = _ocr_label(image)
            if "error" in parsed:
                return JsonResponse({
                    "success": False,
                    "error": parsed["error"],
                    "raw": raw or "",
                    "attempts": parsed.get("_attempts", []),
                    "backend": "none",
                    "parsed": {},
                })

            # Trust the OCR'd SKU as printed — vision LLMs (Claude/
            # Gemini) read fabric-label SKUs very reliably, so the old
            # Levenshtein "auto-correct to nearest existing SKU" behaviour
            # ended up *changing* correct OCR output to a similar-but-
            # wrong DB entry (e.g. KZL000691 → KZL000131). Always show
            # the user exactly what was on the label.
            original_sku = parsed.get("sku")

            # Look up the existing product, if any. Exact match first;
            # only fall back to fuzzy when there is NO exact match — and
            # even then, we don't rewrite parsed["sku"]. Fuzzy just
            # surfaces a candidate so the UI can flag "looks similar to
            # SKU KZL000131 — same product?" without forcing it.
            match = None
            if parsed.get("sku"):
                match = WarehouseProduct.objects.filter(
                    warehouse=warehouse, sku__iexact=parsed["sku"],
                ).first()
            # Otherwise try by name as a last-resort heuristic.
            if not match and parsed.get("name"):
                match = WarehouseProduct.objects.filter(
                    warehouse=warehouse,
                    name__icontains=parsed["name"][:40],
                ).first()

            if match:
                print(
                    f"[OCR] matched existing product: #{match.pk} "
                    f"sku={match.sku!r} name={match.name!r} qty={match.quantity}",
                    flush=True,
                )
            else:
                print("[OCR] no existing product matched — UI will offer to create one", flush=True)

            backend = parsed.get("_backend") or "unknown"
            attempts = parsed.get("_attempts") or [{"backend": backend, "error": None}]
            print(f"[OCR] ── done ── final backend={backend}\n", flush=True)

            # Catalog preview: parse the scanned name into base product +
            # variant (color/model) and tell the UI whether that base
            # product already exists in the marketing catalog.
            from .catalog_sync import derive_catalog
            from marketing.models import Product as _CatProduct, ProductVariant as _CatVariant
            cp = derive_catalog(parsed.get("sku"), parsed.get("name"), parsed.get("color"))
            base_name = cp["base_name"]
            attribute_name = cp["attribute_name"]
            attribute_value = cp["attribute_value"]

            # If this EXACT variant_sku already exists in the catalog, this is
            # the SAME variant being re-scanned (a new roll/barcode of it) —
            # reuse the main product + colour/model from the FIRST time so the
            # user doesn't have to refill them (they can still edit). Only the
            # barcode differs roll-to-roll.
            variant_exists = False
            scanned_sku = (parsed.get("sku") or "").strip()
            try:
                if scanned_sku:
                    ev = (_CatVariant.objects.select_related("product")
                          .filter(variant_sku=scanned_sku).first())
                    if ev:
                        variant_exists = True
                        base_name = ev.product.title or base_name
                        av = (ev.product_variant_attribute_values
                              .select_related("product_variant_attribute")
                              .order_by("-id").first())
                        if av:
                            attribute_name = av.product_variant_attribute.name
                            # de-normalize for display ("dark_cream" → "DARK CREAM")
                            attribute_value = av.product_variant_attribute_value.replace("_", " ").upper()

                base_exists = bool(
                    base_name and _CatProduct.objects.filter(title__iexact=base_name).exists()
                )
            except Exception as exc:
                # A catalog hiccup must never break the OCR preview.
                print(f"[OCR] catalog_preview lookup failed: {exc}", flush=True)
                base_exists = False
            catalog_preview = {
                "base_name": base_name,
                "base_exists": base_exists,
                "attribute_name": attribute_name,
                "attribute_value": attribute_value,
                "original_token": cp["original_token"],
                "is_color": cp["is_color"],
                "variant_exists": variant_exists,
            }

            return JsonResponse({
                "success": True,
                "parsed": {k: v for k, v in parsed.items() if not k.startswith("_")},
                "catalog_preview": catalog_preview,
                "backend": backend,
                "attempts": attempts,  # full fallback chain for debug panel
                "raw": (raw or "")[:4000],  # OCR backend's raw response — for the debug panel
                "original_sku": original_sku,  # before fuzzy correction
                "sku_was_corrected": bool(
                    original_sku and parsed.get("sku")
                    and original_sku.upper() != (parsed.get("sku") or "").upper()
                ),
                "matched_product": (
                    {
                        "id": match.pk,
                        "name": match.name,
                        "sku": match.sku,
                        "quantity": float(match.quantity or 0),
                        "rolls_count": match.stock_items.count(),
                        "unit_short": match.unit_short,
                        # What the item will be carried at unless a price
                        # is typed — the form draws its entry from this.
                        # Not sent to a sales rep, who is shown no costs.
                        "cost": (float(match.cost_usd)
                                 if (match.cost_usd is not None
                                     and not _is_sales_rep(request.user)) else None),
                    } if match else None
                ),
            })

        # ── Phase 2: commit — write the roll to DB ──────────────
        sku = (request.POST.get("sku") or "").strip()
        name = (request.POST.get("name") or "").strip()
        meters_raw = (request.POST.get("quantity") or "").strip().replace(",", ".")
        try:
            meters = Decimal(meters_raw)
        except (InvalidOperation, TypeError):
            return JsonResponse({"success": False, "error": "Invalid meters value"}, status=400)
        if meters <= 0:
            return JsonResponse({"success": False, "error": "Meters must be positive"}, status=400)
        if not sku and not name:
            return JsonResponse({"success": False, "error": "SKU or name is required"}, status=400)
        if _is_negative_price(request.POST.get("purchase_price")):
            return JsonResponse(
                {"success": False, "error": _negative_price_message()}, status=400)
        reason = (request.POST.get("reason") or "").strip()
        if reason not in StockMovement.UNPURCHASED_PURPOSES:
            return JsonResponse({
                "success": False,
                "error": _gettext("Say why this item is being added: opening stock, or found "
                                  "after the stock was recorded."),
            }, status=400)

        # Reject a re-scan of the SAME roll: each physical roll's barcode is
        # unique, so if one already exists it's a duplicate scan — don't add
        # it again. (Same SKU with a DIFFERENT barcode is a different roll of
        # the same product and is allowed.) Checked across every warehouse,
        # as the column's unique constraint is: a code held in another
        # warehouse used to pass this and fail in the database.
        dup_barcode = (request.POST.get("barcode") or "").strip()
        if dup_barcode:
            existing_roll = (WarehouseProductItem.objects
                             .filter(barcode__iexact=dup_barcode)
                             .select_related("product", "product__warehouse").first())
            if existing_roll and existing_roll.product.warehouse_id != warehouse.pk:
                return JsonResponse({
                    "success": False,
                    "duplicate": True,
                    "error": _gettext("This barcode is already on an item in %(warehouse)s.") % {
                        "warehouse": existing_roll.product.warehouse.name},
                })
            if existing_roll:
                return JsonResponse({
                    "success": False,
                    "duplicate": True,
                    "error": _gettext("This barcode was already scanned — not added again (%s).") % (
                        existing_roll.product.name or existing_roll.product.sku or "?"),
                })

        # Barcode (per-roll) is REQUIRED. It is what picking and stock-out
        # scan, what keeps a re-scan from counting the same stock item twice, and —
        # being unique across every warehouse — what names the stock item's label
        # photo on the CDN. A stock item saved without one is stock nobody can find
        # by scanning it, so refuse rather than store it that way.
        barcode = (request.POST.get("barcode") or "").strip() or None
        if not barcode:
            return JsonResponse({
                "success": False,
                "error": _gettext("A barcode is required — this stock item can't be saved without one."),
            }, status=400)

        from django.db import transaction
        user = request.user if request.user.is_authenticated else None
        # One transaction: the product, the item and its stock-in are one
        # arrival, and the stock-in is what posts it.
        with transaction.atomic():
            # Find or create the WarehouseProduct in this warehouse.
            #
            # Match by SKU ONLY when a SKU is present. Physically different
            # products often share the same descriptive NAME — "GREK TÜL" is
            # printed on K24620İ.G52, K24620İ.G47, K24892İ.G157, K24620.G33 …
            # They are DIFFERENT products, distinguished by their SKU. The old
            # name fallback merged every "GREK TÜL" roll onto the first one
            # found (e.g. K24620.G33), so new rolls were saved under the wrong
            # product. Only use the name as the key when the label has NO SKU.
            product = None
            if sku:
                product = WarehouseProduct.objects.filter(
                    warehouse=warehouse, sku__iexact=sku,
                ).first()
            elif name:
                product = WarehouseProduct.objects.filter(
                    warehouse=warehouse, name__iexact=name,
                ).first()
            # Stock is always a catalog variant, so a new item's variant is
            # found or made BEFORE its row is written, and one the catalog
            # can't take refuses the scan — it used to be shelved anyway,
            # with a warning, as stock no catalog entry stood behind.
            catalog_info = None
            linked_existing_variant = False
            if not product:
                from marketing.models import ProductVariant as _Variant
                known = (_Variant.objects.filter(variant_sku__iexact=sku).first()
                         if sku else None)
                if known is None:
                    catalog_info, refusal = _scan_new_variant(request, sku, name, barcode)
                    if refusal:
                        return JsonResponse({"success": False, "error": refusal}, status=409)
                    known = _Variant.objects.get(pk=catalog_info["variant_id"])
                product = WarehouseProduct.objects.create(
                    warehouse=warehouse,
                    name=name or sku,
                    sku=sku,
                    catalog_variant=known,
                    quantity=Decimal("0"),
                )
                linked_existing_variant = catalog_info is None
            # A SKU the catalogue already knows IS that variant: its row
            # here takes what it is carried at from the same book's other
            # warehouses when no price is typed. The variant itself is left
            # as it is — rewritten from whatever this form held, it lost
            # details somebody had put on it.
            if linked_existing_variant and product.cost_usd is None:
                sibling = (WarehouseProduct.objects
                           .filter(catalog_variant_id=product.catalog_variant_id,
                                   cost_usd__isnull=False,
                                   warehouse__accounting_book_id=warehouse.accounting_book_id)
                           .exclude(pk=product.pk).order_by("-updated_at").first())
                if sibling is not None:
                    product.purchase_price = sibling.purchase_price
                    product.purchase_currency = sibling.purchase_currency
                    product.cost_usd = sibling.cost_usd
                    product.cost_try = sibling.cost_try

            # A price is needed unless the row already costs something.
            purchase_price_raw = (request.POST.get("purchase_price") or "").strip().replace(",", ".")
            purchase_currency = (request.POST.get("purchase_currency") or "").strip().upper() or product.purchase_currency or "USD"
            if purchase_price_raw:
                try:
                    purchase_price = Decimal(purchase_price_raw)
                    product.purchase_price = purchase_price
                    product.purchase_currency = purchase_currency
                    # ALSO populate cost_usd / cost_try so the warehouse
                    # value rollup actually reflects the price (the
                    # rollup multiplies quantity * cost_usd; if only
                    # purchase_price is set the rollup stays $0).
                    product.cost_usd, product.cost_try = _PurchaseRates().costs(
                        purchase_price, purchase_currency)
                except (InvalidOperation, TypeError):
                    pass
            # Every stock item carries what it cost. With nothing typed and
            # nothing the row (or its book's other rows) already costs, the
            # scan is refused — whatever this request created rolls back.
            if product.cost_usd is None:
                transaction.set_rollback(True)
                return JsonResponse({"success": False, "error": _gettext(
                    "Type the purchase price: %(sku)s has no cost yet."
                ) % {"sku": product.sku or product.name}}, status=400)
            # Goods sold by count share one barcode, so the first scanned
            # names the row too. A product tracked item by item keeps its
            # barcodes on its items only (WarehouseProduct.save).
            if barcode and not product.barcode and product.sold_by_count:
                product.barcode = barcode[:64]

            # Save the roll.
            cdn_url, local_image = _store_roll_label_image(image, product, barcode)
            roll = WarehouseProductItem.objects.create(
                product=product,
                quantity=meters,
                quantity_remaining=meters,
                barcode=barcode[:64] if barcode else None,
                lot_number=(request.POST.get("lot_number") or "").strip() or None,
                is_second=(request.POST.get("is_second") or "").strip().lower() in ("1", "true", "on"),
                scanned_by=user,
                image_url=cdn_url,
                source_image=local_image,
                ocr_raw=(request.POST.get("ocr_raw") or "")[:5000] or None,
                # What it is carried at, stamped like any other arrival: the
                # price typed for it, else what the product already costs (never
                # None: a scan with neither is refused above).
                unit_cost_base=product.cost_usd,
            )

            # Bump the parent quantity (denormalised cache).
            product.quantity = (product.quantity or Decimal("0")) + meters
            product.save(update_fields=[
                "quantity", "updated_at", "barcode",
                "purchase_price", "purchase_currency",
                "cost_usd", "cost_try", "catalog_variant",
            ])

            # Stock-in ledger entry — drives the product detail timeline, and
            # its purpose is what posts the item's value (post_stock_movement).
            StockMovement.objects.create(
                product=product,
                stock_item=roll,
                movement_type="in",
                purpose=reason,
                quantity=meters,
                reason=_UNPURCHASED_REASON[reason],
                reference=barcode or roll.lot_number or "",
                created_by=user,
            )

        # A variant made for this scan counts the roll just shelved towards
        # its cost, the way a receipt's does.
        catalog_warning = None
        if catalog_info and catalog_info.get("variant_created"):
            from .catalog_sync import remember_stock_cost
            remember_stock_cost(product.catalog_variant)

        return JsonResponse({
            "success": True,
            "roll": {
                "id": roll.pk,
                "quantity": float(roll.quantity),
                "barcode": roll.barcode,
                "lot_number": roll.lot_number,
                "scanned_at": roll.scanned_at.strftime("%H:%M:%S"),
            },
            "product": {
                "id": product.pk,
                "name": product.name,
                "sku": product.sku,
                "barcode": product.barcode,
                # A product barcode is asked only of goods sold by count.
                "sold_by_count": product.sold_by_count,
                "quantity": float(product.quantity or 0),
                "rolls_count": product.stock_items.count(),
                "main_product": (catalog_info["product_title"] if catalog_info else None),
            },
            "catalog": catalog_info,
            "catalog_warning": catalog_warning,
        })
