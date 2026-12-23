"""Transactional customer emails for an Order.

Triggered by Order.notify_customer = True. One helper that the views and
status-transition signal call with an event identifier. The helper:

  1. Resolves the customer's email (contact / company / web_client / guest).
  2. Renders subject + HTML body from a per-event template.
  3. Optionally renders the order PDF (xhtml2pdf) and attaches it.
  4. Sends via Django's configured SMTP (settings.EMAIL_BACKEND).
  5. Best-effort — failures never block the order save; they log and move on.

Templates live under `operating/templates/operating/emails/order_<event>.html`
plus a matching `..._subject.txt`. A generic fallback template
(`order_generic.html`) handles statuses that don't have their own copy.
"""
from __future__ import annotations

import re
import traceback
from io import BytesIO
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string, TemplateDoesNotExist

from erp.branding import brand
from erp.nejum_credit import NEJUM_URL, credit_html, credit_text, draw_credit
from django.utils.html import strip_tags


# Minimal ISO-4217 → symbol map; unknown/blank falls back to "$".
_CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "TRY": "₺", "GBP": "£", "RUB": "₽"}


def _currency_symbol(order):
    code = (getattr(order, "original_currency", None)
            or getattr(order, "paid_currency", None) or "").upper().strip()
    if not code:
        return "$"
    return _CURRENCY_SYMBOLS.get(code, code + " ")


_PDF_FONTS_READY = False


PDF_FONT = "PlusJakartaSans"


def _ensure_pdf_fonts():
    """Register Plus Jakarta Sans with reportlab — the font every printed
    document shares (erp/static/erp/fonts; the HTML documents declare it in
    print/_document_fonts.html). Returns the regular face's name; its bold
    is that name + "-Bold", its medium + "-Medium". None if the files are
    missing, and the caller falls back to Helvetica.

    Never reportlab's built-in Helvetica by choice: it is Latin-1 only and
    prints ş İ ğ ı as empty boxes. Jakarta has the Turkish letters; it has
    no Cyrillic, which the HTML documents fall back to DejaVu for and
    reportlab cannot (it has no per-letter fallback)."""
    global _PDF_FONTS_READY
    if _PDF_FONTS_READY:
        return PDF_FONT
    try:
        import os
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        base = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                            "erp", "static", "erp", "fonts")
        reg = os.path.join(base, "PlusJakartaSans-Regular.ttf")
        bold = os.path.join(base, "PlusJakartaSans-Bold.ttf")
        medium = os.path.join(base, "PlusJakartaSans-Medium.ttf")
        if not (os.path.exists(reg) and os.path.exists(bold) and os.path.exists(medium)):
            return None
        if PDF_FONT not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(PDF_FONT, reg))
            pdfmetrics.registerFont(TTFont(f"{PDF_FONT}-Bold", bold))
            # The labels' captions: lighter than the bold values under
            # them, but not regular, whose strokes are a dot wide on the
            # thermal printer and break up (warehouse_label, pack_label).
            pdfmetrics.registerFont(TTFont(f"{PDF_FONT}-Medium", medium))
            pdfmetrics.registerFontFamily(
                PDF_FONT, normal=PDF_FONT, bold=f"{PDF_FONT}-Bold",
            )
        _PDF_FONTS_READY = True
        return PDF_FONT
    except Exception:
        traceback.print_exc()
        return None


# The business's name is set a little open, in every print: Jakarta's F
# leaves no room on its right and its I leaves room on both sides, so in
# DEMFIRAT the I sat against the F with a gap after it. 4% of the size
# between letters evens that out. The HTML documents say the same in CSS
# (letter-spacing: 0.04em, print/_document_styles.html); these are
# reportlab's, which has no letter-spacing in a Paragraph.
BRAND_TRACKING = 0.04
# Labels open it twice as far. A thermal printer lays the name down in
# dots (8 to a millimetre), and the F–I gap is a dot or two: rounding
# took one and the I still drifted toward the F on the sticker.
LABEL_BRAND_TRACKING = 0.08


def brand_width(text, font, size, tracking=BRAND_TRACKING):
    """How wide draw_brand sets `text`."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    return stringWidth(text, font, size) + size * tracking * max(len(text) - 1, 0)


def draw_brand(c, x, y, text, font, size, tracking=BRAND_TRACKING):
    """`text` on canvas `c` with its baseline at (x, y), letters set open."""
    c.setFont(font, size)
    c.drawString(x, y, text, charSpace=size * tracking)


def brand_flowable(text, font, size, color, leading=None, space_after=0):
    """draw_brand as a platypus flowable, standing where a one-line
    Paragraph of the same size would."""
    from reportlab.platypus import Flowable

    line = leading or size * 1.3

    class BrandLine(Flowable):
        def wrap(self, avail_width, avail_height):
            return min(avail_width, brand_width(text, font, size)), line

        def getSpaceAfter(self):
            return space_after

        def draw(self):
            self.canv.setFillColor(color)
            # A Paragraph's first baseline sits one font size below its top.
            draw_brand(self.canv, 0, line - size, text, font, size)

    return BrandLine()


def _order_lines_and_total(order):
    """Return (items_with_line_total, adjustments, subtotal, total)
    computed safely (quantity is nullable, so guard the multiply).

    The adjustments come back beside the figures because the mail has to
    show them: a total that the lines above it don't add up to is the
    customer's first question, and the invoice they get later quotes the
    same net figure (Order.total_value).

    An order split across books is one order to its customer: every
    half's lines and adjustments, and one total (split_orders)."""
    from .split_orders import halves_in_step
    items, adjustments = [], []
    subtotal = Decimal("0.00")
    for half in halves_in_step(order):
        for it in half.items.all().select_related("product", "product_variant"):
            qty = it.quantity or Decimal("0")
            price = it.price or Decimal("0")
            it.line_total_calc = (qty * price).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
            items.append(it)
            subtotal += it.line_total_calc
        adjustments += list(half.adjustments.all())
    total = subtotal + sum((a.amount or Decimal("0.00") for a in adjustments),
                           Decimal("0.00"))
    if total < 0:
        total = Decimal("0.00")
    return items, adjustments, subtotal, total


def order_ref(order):
    """What the customer knows the order by: its number, or both halves'
    ("ORD-2026-000011 & ORD-2026-000012") for one split across books."""
    from .split_orders import combined_number, halves_in_step
    return combined_number(halves_in_step(order))


def _html_to_text(html):
    """Best-effort plain-text rendition of an HTML email body, used only
    when no .txt template exists. A real text/plain part (never empty) is
    one of the biggest levers against spam classification."""
    if not html:
        return ""
    text = re.sub(r"(?i)</(p|div|tr|h[1-6]|table)>", "\n", html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = strip_tags(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


# Map event identifiers to a "user-friendly" label that templates can
# print. Add new events here as needed.
EVENT_LABELS = {
    "created":     "Order received",
    "confirmed":   "Order confirmed",
    "preparing":   "Order being prepared",
    "packaging":   "Order being packaged",
    "shipped":     "Order shipped",
    "in_transit":  "Order in transit",
    "out_for_delivery": "Out for delivery",
    "delivered":   "Order delivered",
    "cancelled":   "Order cancelled",
    "returned":    "Order returned",
}


def _resolve_customer_email(order):
    """Return the email address we should send to, or None if the order
    has no usable customer email. Priority: contact → company →
    web_client → guest."""
    try:
        if order.contact_id and order.contact:
            emails = list(order.contact.email or [])
            if emails:
                return (emails[0] or "").strip() or None
        if order.company_id and order.company:
            emails = list(order.company.email or [])
            if emails:
                return (emails[0] or "").strip() or None
        if order.web_client_id and order.web_client:
            email = getattr(order.web_client, "email", None)
            if email:
                return email.strip() or None
        if getattr(order, "is_guest_order", False) and getattr(order, "guest_email", None):
            return order.guest_email.strip() or None
    except Exception:
        pass
    return None


def _resolve_customer_name(order):
    """Human-friendly name for the salutation."""
    try:
        if order.contact_id and order.contact:
            return order.contact.name or ""
        if order.company_id and order.company:
            return order.company.name or ""
        if order.web_client_id and order.web_client:
            return (getattr(order.web_client, "name", "")
                    or getattr(order.web_client, "username", "")
                    or "")
        if getattr(order, "is_guest_order", False):
            parts = [order.guest_first_name or "", order.guest_last_name or ""]
            return " ".join(p for p in parts if p).strip()
    except Exception:
        pass
    return ""


def _first(v):
    """Coerce an ArrayField / list / scalar to its first non-empty string."""
    if isinstance(v, (list, tuple)):
        return (v[0] if v else "") or ""
    return v or ""


def _tr_upper(s):
    """Locale-aware uppercase. Python's str.upper() maps i→I, but Turkish
    needs i→İ (and ı→I), so labels read MÜŞTERİ / SİPARİŞ TARİHİ instead of
    MÜŞTERI / SIPARIŞ TARIHI when the active language is Turkish."""
    from django.utils.translation import get_language
    s = str(s or "")
    if (get_language() or "").lower().startswith("tr"):
        s = s.replace("ı", "I").replace("i", "İ")
    return s.upper()


def _render_order_pdf(order):
    """Return (filename, pdf_bytes) for the order, or (None, None) on failure.

    Built with reportlab/platypus — NOT xhtml2pdf. xhtml2pdf does not route
    non-Latin-1 text to embedded TTF fonts, so Turkish characters (ş İ ğ ı)
    came out as empty boxes. reportlab embeds Plus Jakarta Sans, which has
    them. Clean one-page black-and-white order document.
    """
    font = _ensure_pdf_fonts()
    if not font:
        # Without the Unicode font Turkish would box; skip rather than
        # attach a broken PDF.
        return (None, None)
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        from reportlab.lib import colors
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle,
                                        Paragraph, Spacer, HRFlowable)
        from xml.sax.saxutils import escape
        from django.utils.translation import gettext as _, get_language
        from django.utils import timezone
        from django.template.defaultfilters import date as datef, floatformat

        subtitle = _("Order Confirmation")

        REG, BOLD = font, f"{font}-Bold"
        INK = colors.HexColor("#111111")
        MUT = colors.HexColor("#555555")
        HAIR = colors.HexColor("#BBBBBB")
        cur = _currency_symbol(order)
        from accounting.services_accounts import brand_name_for
        # The order's own print header wins, else the ledger book's
        # brand name — the same name the invoice for this order signs.
        brand = brand_name_for()
        items, adjustments, _subtotal, total = _order_lines_and_total(order)
        CW = A4[0] - 30 * mm   # content width (15mm margins)

        def par(text, size=9.5, bold=False, color=INK, align=0, upper=False):
            t = str(text if text is not None else "")
            if upper:
                t = _tr_upper(t)
            style = ParagraphStyle(
                "s", fontName=(BOLD if bold else REG), fontSize=size,
                textColor=color, alignment=align, leading=size * 1.3)
            return Paragraph(escape(t), style)

        def money(v):
            return f"{cur}{floatformat(v or 0, 2)}"

        def heading(text):
            return [Spacer(1, 6), par(text, 8.5, bold=True, upper=True),
                    HRFlowable(width="100%", thickness=0.75, color=INK,
                               spaceBefore=2, spaceAfter=5)]

        story = []

        # ---- Header (brand left, order # right, bottom rule) ----
        num = order_ref(order)
        header = Table([[
            [brand_flowable(brand.upper(), BOLD, 18, INK),
             par(subtitle, 8, color=MUT, upper=True)],
            [par(f"{_('ORDER')} {num}", 14, bold=True, align=2),
             par(datef(order.order_date or order.created_at, "d M Y"), 8.5, color=MUT, align=2)],
        ]], colWidths=[CW * 0.55, CW * 0.45])
        header.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ("LINEBELOW", (0, 0), (-1, -1), 1.2, INK),
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        story += [header, Spacer(1, 8)]

        # ---- Meta row ----
        meta = Table([[
            [par(_("Status"), 8, color=MUT, upper=True),
             par(order.status_label or order.status, 10, bold=True)],
            [par(_("Order Date"), 8, color=MUT, upper=True, align=1),
             par(datef(order.order_date or order.created_at, "d M Y"), 10, bold=True, align=1)],
            [par(_("Last Update"), 8, color=MUT, upper=True, align=2),
             par(datef(order.updated_at, "d M Y"), 10, bold=True, align=2)],
        ]], colWidths=[CW / 3] * 3)
        meta.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        story += [meta]

        # ---- Customer + Delivery ----
        cust = []
        if order.contact_id and order.contact:
            ct = order.contact
            cust.append(par(ct.name or "—", 11, bold=True))
            if _first(ct.email):
                cust.append(par(_first(ct.email)))
            if _first(ct.phone):
                cust.append(par(_first(ct.phone)))
            if getattr(ct, "address", ""):
                cust.append(par(ct.address))
        elif order.company_id and order.company:
            co = order.company
            cust.append(par(co.name or "—", 11, bold=True))
            if _first(co.email):
                cust.append(par(_first(co.email)))
            if _first(co.phone):
                cust.append(par(_first(co.phone)))
            if getattr(co, "address", ""):
                cust.append(par(co.address))
        elif order.web_client_id and order.web_client:
            wc = order.web_client
            cust.append(par(getattr(wc, "name", "") or getattr(wc, "username", "") or "—", 11, bold=True))
            if getattr(wc, "email", ""):
                cust.append(par(wc.email))
            if getattr(wc, "phone", ""):
                cust.append(par(wc.phone))
        else:
            cust.append(par("—", 11, bold=True))

        deliv = []
        if order.delivery_address or order.delivery_city:
            if order.delivery_address_title:
                deliv.append(par(order.delivery_address_title, 11, bold=True))
            if order.delivery_address:
                deliv.append(par(order.delivery_address))
            loc = ", ".join([x for x in [order.delivery_city, order.delivery_country] if x])
            if loc:
                deliv.append(par(loc))
            if order.delivery_phone:
                deliv.append(par(order.delivery_phone))
        else:
            deliv.append(par(_("Same as customer"), color=MUT))

        story += heading(f"{_('Customer')} & {_('Delivery')}")
        cd = Table([[cust, deliv]], colWidths=[CW / 2] * 2)
        cd.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (0, 0), 0), ("RIGHTPADDING", (0, 0), (0, 0), 10),
            ("LEFTPADDING", (1, 0), (1, 0), 10), ("RIGHTPADDING", (1, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        story += [cd]

        # ---- Items ----
        story += heading(f"{_('Products')} ({len(items)})")
        rows = [[
            par(_("Product"), 8, bold=True, upper=True),
            par(_("SKU"), 8, bold=True, upper=True),
            par(_("Qty"), 8, bold=True, upper=True, align=2),
            par(_("Unit"), 8, bold=True, upper=True, align=2),
            par(_("Amount"), 8, bold=True, upper=True, align=2),
        ]]
        for it in items:
            title = getattr(it.product, "title", None) or str(it.product or "—")
            pcell = [par(title, 9.5, bold=True)]
            vsku = it.product_variant.variant_sku if (it.product_variant_id and it.product_variant) else None
            if vsku:
                pcell.append(par(vsku, 8, color=MUT))
            rows.append([
                pcell,
                par(getattr(it.product, "sku", "") or "—"),
                par(floatformat(it.quantity or 0, 2), align=2),
                par(money(it.price), align=2),
                par(money(it.line_total_calc), align=2),
            ])
        # Delivery, a discount — each above the total it is part of, so
        # the attached PDF reads like the invoice for the same order.
        for adj in adjustments:
            amount = adj.amount or 0
            shown = (f"−{money(abs(amount))}" if amount < 0 else money(amount))
            rows.append([par(""), par(""), par(""),
                         par(adj.label, align=2), par(shown, align=2)])
        rows.append([par(""), par(""), par(""),
                     par(_("Total"), 11, bold=True, align=2),
                     par(money(total), 11, bold=True, align=2)])
        itbl = Table(rows, colWidths=[CW * 0.40, CW * 0.22, CW * 0.12, CW * 0.13, CW * 0.13])
        itbl.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEBELOW", (0, 0), (-1, 0), 1, INK),       # header underline
            ("LINEBELOW", (0, 1), (-1, -2), 0.4, HAIR),   # row separators
            ("LINEABOVE", (0, -1), (-1, -1), 1, INK),     # total stock item rule
            ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]))
        story += [itbl]

        # ---- Notes ----
        if order.notes:
            story += heading(_("Notes"))
            story += [par(order.notes)]

        # ---- Footer ----
        story += [Spacer(1, 18),
                  HRFlowable(width="100%", thickness=0.75, color=INK, spaceAfter=4)]
        foot = Table([[
            par(f"{brand.upper()} · {_('Order')} {num}", 8, color=MUT),
            par(datef(timezone.now(), "d M Y · H:i"), 8, color=MUT, align=2),
        ]], colWidths=[CW / 2] * 2)
        foot.setStyle(TableStyle([
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        story += [foot]

        buf = BytesIO()
        doc = SimpleDocTemplate(
            buf, pagesize=A4, topMargin=16 * mm, bottomMargin=16 * mm,
            leftMargin=15 * mm, rightMargin=15 * mm, title=f"Order #{order.pk}")
        # The credit is a line of its own in the bottom margin, on every
        # page — not part of the document's own footer.
        doc.build(story, onFirstPage=draw_credit, onLaterPages=draw_credit)
    except Exception:
        traceback.print_exc()
        return (None, None)

    label = order.order_number or f"order-{order.pk}"
    return (f"{label}.pdf", buf.getvalue())


# Gmail refuses a message over 25 MB, and base64 grows a file by a third.
# Receipts past this total stay on the order page rather than sink the
# whole shipped email.
CARGO_RECEIPT_EMAIL_BUDGET = 15 * 1024 * 1024


def _cargo_receipt_attachments(order):
    """The order's cargo receipts as (filename, bytes, content type), read
    back from the CDN, for the shipped email. A receipt that can't be
    fetched, or doesn't fit the budget, is left out — never the email."""
    import os
    import requests

    out, total = [], 0
    receipts = order.shipment_receipts()
    for n, r in enumerate(receipts, start=1):
        try:
            resp = requests.get(r.file_url, timeout=20)
            resp.raise_for_status()
        except Exception as exc:
            print(f"[order_email] order #{order.pk}: cargo receipt {r.pk} not fetched: {exc}")
            continue
        data = resp.content
        if total + len(data) > CARGO_RECEIPT_EMAIL_BUDGET:
            print(f"[order_email] order #{order.pk}: cargo receipt {r.pk} left out — over the size budget")
            continue
        total += len(data)
        ext = os.path.splitext(r.file_url)[1] or ".jpg"
        # A phone camera names every shot "image.jpg"; number them so the
        # customer's mail client doesn't show three of the same name.
        name = r.file_name or f"cargo-receipt{ext}"
        if sum(1 for o in receipts if o.file_name == r.file_name) > 1:
            stem, e = os.path.splitext(name)
            name = f"{stem}-{n}{e}"
        out.append((name, data, r.content_type or "application/octet-stream"))
    return out


def send_order_event_email(order, event, attach_pdf=True, extra_context=None):
    """Send a transactional email for `event` to the order's customer.

    Returns True if the message was handed off to SMTP, False otherwise
    (no email on file, notify_customer disabled, render error, etc.).

    Never raises — caller can ignore the return value.
    """
    try:
        if not order or not getattr(order, "notify_customer", False):
            return False
        if event in {"created"}:
            # Always send the first one regardless of the notify flag —
            # this is the customer's confirmation that we received the
            # order. Callers gate this themselves; default behaviour
            # respects the flag.
            pass

        to_email = _resolve_customer_email(order)
        if not to_email:
            print(f"[order_email] order #{order.pk}: no customer email — skipped ({event})")
            return False

        # Precompute line totals + grand total safely (quantity is
        # nullable) so the templates never call order.total_value()/
        # it.subtotal() and crash on a NULL quantity.
        order_items, order_adjustments, order_subtotal, order_total = \
            _order_lines_and_total(order)
        from accounting.services_accounts import brand_name_for, house_address_lines
        brand_name = brand_name_for()
        brand_email = brand("BRAND_EMAIL")

        # The carrier's receipt goes out with the shipped email — the
        # customer's proof the parcel left, beside the tracking number.
        receipts = _cargo_receipt_attachments(order) if event == "shipped" else []

        # Render subject + HTML body. Per-event templates first, fall
        # back to a generic one so adding a new status doesn't crash.
        ctx = {
            "cargo_receipts_attached": len(receipts),
            "order": order,
            "order_ref": order_ref(order),
            "customer_name": _resolve_customer_name(order),
            "event": event,
            "event_label": EVENT_LABELS.get(event, event.replace("_", " ").title()),
            "tracking_number": order.tracking_number or "",
            "carrier": order.get_carrier_display() if order.carrier else "",
            "order_items": order_items,
            "order_total": order_total,
            "order_subtotal": order_subtotal,
            "order_adjustments": order_adjustments,
            "currency_symbol": _currency_symbol(order),
            "brand_name": brand_name,
            "BRAND_EMAIL": brand_email,
            "BRAND_PHONE": brand("BRAND_PHONE"),
            # The address of the business the email signs as (brand_name).
            "BRAND_ADDRESS": ", ".join(house_address_lines()),
            # Rendered without a request, so the context processor that
            # carries these to every page does not run here.
            "NEJUM_CREDIT": credit_text(),
            "NEJUM_CREDIT_HTML": credit_html(),
            "NEJUM_URL": NEJUM_URL,
        }
        if extra_context:
            ctx.update(extra_context)

        # Subject — short one-liner from a .txt template.
        try:
            subject = render_to_string(
                f"operating/emails/order_{event}_subject.txt", ctx
            ).strip()
        except TemplateDoesNotExist:
            subject = render_to_string(
                "operating/emails/order_generic_subject.txt", ctx
            ).strip()

        # HTML body — graceful fallback to the generic template.
        try:
            html_body = render_to_string(
                f"operating/emails/order_{event}.html", ctx
            )
        except TemplateDoesNotExist:
            html_body = render_to_string(
                "operating/emails/order_generic.html", ctx
            )

        subject = subject or "Order update"

        # Plain-text alternative — a real (never empty) text/plain part is
        # one of the biggest single levers against spam classification.
        try:
            text_body = render_to_string(
                f"operating/emails/order_{event}.txt", ctx
            ).strip()
        except TemplateDoesNotExist:
            try:
                text_body = render_to_string(
                    "operating/emails/order_generic.txt", ctx
                ).strip()
            except TemplateDoesNotExist:
                text_body = _html_to_text(html_body)
        if not text_body:
            text_body = _html_to_text(html_body)

        # Deliverability headers: branded From + working Reply-To +
        # List-Unsubscribe make this look like legitimate transactional
        # mail instead of spam.
        unsubscribe = f"<mailto:{brand_email}?subject=unsubscribe>" if brand_email else None

        # Optional PDF attachment — a clean, xhtml2pdf-friendly order PDF.
        pdf_name = pdf_bytes = None
        if attach_pdf:
            pdf_name, pdf_bytes = _render_order_pdf(order)

        # 1) Preferred path — send through the connected Gmail account
        #    (OAuth), the same mechanism the "My Mails" module uses. The
        #    project's global SMTP (EMAIL_HOST_USER/PASSWORD) is usually
        #    NOT configured, which is what caused the "530 Authentication
        #    Required" failures. The OAuth path is authenticated per
        #    EmailAccount, so it works without SMTP creds.
        if _send_via_gmail_oauth(
            to_email, subject, html_body, pdf_name, pdf_bytes,
            extra_attachments=receipts,
            text_body=text_body, from_name=brand_name,
            reply_to=brand_email or None, list_unsubscribe=unsubscribe,
        ):
            print(f"[order_email] sent {event} for order #{order.pk} to {to_email} (gmail)")
            return True

        # 2) Fallback — Django SMTP. Only works if EMAIL_HOST_USER /
        #    EMAIL_HOST_PASSWORD are set. from-addr prefers a real
        #    configured address over Django's useless "webmaster@localhost"
        #    default.
        host_user = getattr(settings, "EMAIL_HOST_USER", "") or ""
        default_from = getattr(settings, "DEFAULT_FROM_EMAIL", "") or ""
        if default_from in ("", "webmaster@localhost"):
            default_from = host_user or "no-reply@nejum.com"
        if not host_user:
            print(f"[order_email] no Gmail account connected and SMTP not configured — "
                  f"skipped {event} for order #{order.pk}. Connect a mailbox in My Mails "
                  f"or set EMAIL_HOST_USER / EMAIL_HOST_PASSWORD.")
            return False

        from email.utils import formataddr
        from_addr = formataddr((brand_name, default_from)) if brand_name else default_from
        smtp_headers = {"List-Unsubscribe": unsubscribe} if unsubscribe else None
        msg = EmailMultiAlternatives(
            subject=subject, body=text_body, from_email=from_addr,
            to=[to_email], reply_to=[brand_email] if brand_email else None,
            headers=smtp_headers,
        )
        msg.attach_alternative(html_body, "text/html")
        if pdf_bytes:
            msg.attach(pdf_name or "order.pdf", pdf_bytes, "application/pdf")
        for name, data, ctype in receipts:
            msg.attach(name, data, ctype)
        try:
            msg.send(fail_silently=False)
        except Exception as exc:
            print(f"[order_email] SMTP send failed for order #{order.pk} ({event}): {exc}")
            return False
        print(f"[order_email] sent {event} for order #{order.pk} to {to_email} (smtp)")
        return True
    except Exception as exc:
        print(f"[order_email] unexpected error for order {getattr(order, 'pk', '?')} ({event}): {exc}")
        traceback.print_exc()
        return False


def _send_via_gmail_oauth(to_email, subject, html_body, pdf_name, pdf_bytes,
                          text_body="", from_name="", reply_to=None,
                          list_unsubscribe=None, extra_attachments=None):
    """Send through a connected Google account that has the gmail.send
    scope, using OAuth.

    IMPORTANT: the tokens are minted by the ERP's Google sign-in / Chat
    OAuth client (settings.GOOGLE_OAUTH_CLIENT_ID) — NOT
    settings.GMAIL_CLIENT_ID. Refreshing with the wrong client yields
    "unauthorized_client", so the service is built from
    GoogleChatCredentials.google_credentials(), which refreshes against
    the issuing client.

    Returns True if dispatched, False to let the caller fall back to
    SMTP. Never raises."""
    try:
        from authentication.models import GoogleChatCredentials
        from marketing.gmail_utils import send_email as gmail_send
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build

        creds = (GoogleChatCredentials.objects
                 .filter(scopes__icontains="gmail.send")
                 .exclude(refresh_token__isnull=True)
                 .exclude(refresh_token="")
                 .order_by("-updated_at")
                 .first())
        if not creds:
            return False

        c = creds.google_credentials()
        # Proactively refresh — the stored access token is usually stale,
        # and refreshing with the issuing client gets a fresh one. Persist
        # it back so subsequent sends reuse it.
        if c.refresh_token:
            try:
                c.refresh(Request())
                creds.token = c.token
                creds.save(update_fields=["token", "updated_at"])
            except Exception as ref_exc:
                # If refresh fails but we still hold a (maybe-valid) token,
                # fall through and let the send attempt decide.
                print(f"[order_email] token refresh warning: {ref_exc}")

        service = build("gmail", "v1", credentials=c)

        attachments = []
        if pdf_bytes:
            attachments.append((pdf_name or "order.pdf", pdf_bytes, "application/pdf"))
        attachments.extend(extra_attachments or [])
        attachments = attachments or None

        # Branded From display name; the address stays the connected
        # mailbox, keeping DKIM/SPF aligned. Extra headers improve
        # deliverability.
        from email.utils import formataddr
        sender_addr = creds.email or "me"
        sender = formataddr((from_name, sender_addr)) if from_name and sender_addr != "me" else sender_addr
        extra_headers = {}
        if reply_to:
            extra_headers["Reply-To"] = reply_to
        if list_unsubscribe:
            extra_headers["List-Unsubscribe"] = list_unsubscribe

        gmail_send(
            service=service,
            sender=sender,
            to=to_email,
            subject=subject,
            message_text=text_body or "",   # real text/plain alternative
            html_body=html_body,
            attachments=attachments,
            headers=extra_headers or None,
        )
        return True
    except Exception as exc:
        print(f"[order_email] Gmail OAuth send failed, will try SMTP fallback: {exc}")
        return False
