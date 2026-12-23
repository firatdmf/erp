"""
Payment views (Phase 3).

    /accounting/accounts/payments/                   → PaymentList
    /accounting/accounts/payments/new/?account=<id>  → PaymentCreate
    /accounting/accounts/payments/<id>/              → PaymentDetail
    /accounting/accounts/payments/<id>/edit/         → PaymentEdit (draft or confirmed)
    /accounting/accounts/payments/<id>/confirm/      → PaymentConfirm (POST)
    /accounting/accounts/payments/<id>/cancel/       → PaymentCancel (POST)
    /accounting/accounts/payments/<id>/delete/       → PaymentDelete (draft only, POST)

A payment settles the account, not invoices: invoices are printouts of an
order or a purchase (accounting/invoice_doc.py) and carry no balance.
"""
import json
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.html import format_html
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _, gettext as _g
from django.views import View

from accounting.models import CashAccount, CurrencyCategory
from .models import (
    CurrentAccount,
    CurrentAccountSettings,
    Payment,
)
from .services_accounts import sibling_accounts
from .services_posting import payment_preview


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _D(val, default="0"):
    try:
        return Decimal(str(val if val not in (None, "") else default))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _entered_rate(request):
    """The rate typed on the form, or None if the field was left alone.

    None means "nobody said", which is what lets the published rate for the
    date apply instead. Zero and unparseable input mean the same thing —
    they cannot be a rate, and treating them as one would convert the
    payment to nothing.
    """
    raw = (request.POST.get("exchange_rate") or "").strip()
    if not raw:
        return None
    try:
        rate = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    return rate if rate > 0 else None


def _shift_cash(cash_account_id, delta):
    """Move a cash account balance by `delta` with a raw UPDATE, the same
    way Payment.confirm() does — going through save() would run
    CashAccount.clean()."""
    if cash_account_id and delta:
        CashAccount.objects.filter(pk=cash_account_id).update(
            balance=F("balance") + delta
        )


def _next_payment_number(book, ptype):
    """Generate COL-2026-000001 / PAY-2026-000001.

    These used to be TAH (tahsilat) and OD (ödeme); the documents already
    carrying those prefixes keep them. The sequence itself is shared and
    carries straight on, so renaming the prefixes leaves no gap.
    """
    settings_obj = CurrentAccountSettings.for_book(book)
    prefix = "COL" if ptype in ("collection", "refund_out") else "PAY"
    with transaction.atomic():
        locked = CurrentAccountSettings.objects.select_for_update().get(pk=settings_obj.pk)
        year = timezone.now().year
        # A new year opens a new run — COL and PAY share this counter, so
        # they restart together and the two series stay in step.
        if locked.payment_seq_year != year:
            locked.next_payment_seq = 1
            locked.payment_seq_year = year
        number = f"{prefix}-{year}-{str(locked.next_payment_seq).zfill(6)}"
        locked.next_payment_seq += 1
        locked.save(update_fields=["next_payment_seq", "payment_seq_year"])
    return number


def _filter_payments(request):
    # One book's payments, not every book's. The route is
    # books/<id>/payments/, so book_scoped has already resolved
    # request.book; without this filter the page listed every book's
    # payments under whichever book you opened it in and summed them
    # into that book's collected and paid totals.
    qs = (Payment.objects
          .select_related("current_account", "book", "currency", "cash_account")
          .filter(book=request.book))

    # Both free-text filters fold each side to plain uppercase ASCII —
    # current account names are stored in uppercase Turkish, ILIKE folds only ASCII
    # case, and "gurhan" has to find GÜRHAN whatever keyboard produced it.
    from .views_accounts import tr_fold, tr_fold_expr

    qs = qs.annotate(
        _f_name=tr_fold_expr("current_account__name"),
        _f_code=tr_fold_expr("current_account__code"),
    )

    q = (request.GET.get("q") or "").strip()
    if q:
        needle = tr_fold(q)
        qs = qs.filter(
            Q(_f_name__contains=needle)
            | Q(_f_code__contains=needle)
            | Q(number__icontains=q)
            | Q(description__icontains=q)
        )

    current_account_id = request.GET.get("account") or ""
    if current_account_id.isdigit():
        qs = qs.filter(current_account_id=int(current_account_id))

    # Free-text current account filter: matches against name OR code so the user
    # doesn't have to remember the exact spelling. Anchored by the
    # filter bar's "Account" input.
    current_account_q = (request.GET.get("current_account_q") or "").strip()
    if current_account_q:
        needle = tr_fold(current_account_q)
        qs = qs.filter(Q(_f_name__contains=needle) | Q(_f_code__contains=needle))

    type_ = request.GET.get("type") or ""
    if type_ in dict(Payment.PAYMENT_TYPES):
        qs = qs.filter(type=type_)

    # Direction (Giriş / Çıkış) — money flow as seen by the company.
    # Inflows = collections from customers + refunds from suppliers.
    # Outflows = payments to suppliers + refunds to customers.
    direction = (request.GET.get("direction") or "").strip()
    if direction == "in":
        qs = qs.filter(type__in=["collection", "refund_out"])
    elif direction == "out":
        qs = qs.filter(type__in=["payment", "refund_in"])

    status_ = request.GET.get("status") or ""
    if status_ in dict(Payment.STATUS_CHOICES):
        qs = qs.filter(status=status_)

    date_from = request.GET.get("date_from") or ""
    date_to   = request.GET.get("date_to")   or ""
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)

    return qs.order_by("-date", "-id")


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class PaymentList(View):
    template_name = "accounts/payment_list.html"

    def get(self, request):
        qs = _filter_payments(request)
        totals = qs.aggregate(
            n=Count("id"),
            collection_sum=Sum("amount", filter=Q(type__in=["collection", "refund_out"],
                                                   status="confirmed")),
            payment_sum=Sum("amount", filter=Q(type__in=["payment", "refund_in"],
                                                status="confirmed")),
        )
        ctx = {
            "payments":     qs[:500],
            "n":            totals["n"] or 0,
            "collection_sum": totals["collection_sum"] or Decimal("0.00"),
            "payment_sum":    totals["payment_sum"]    or Decimal("0.00"),
            "type_choices":   Payment.PAYMENT_TYPES,
            "status_choices": Payment.STATUS_CHOICES,
            "q":            request.GET.get("q", ""),
            "filter_type":  request.GET.get("type", ""),
            "filter_status":request.GET.get("status", ""),
            "filter_current_account_q":request.GET.get("current_account_q", ""),
            "filter_direction": request.GET.get("direction", ""),
            "date_from":    request.GET.get("date_from", ""),
            "date_to":      request.GET.get("date_to", ""),
        }
        # Live search — the page JS refetches with X-Requested-With and
        # swaps ONLY the results block (stats + count + table), no reload.
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return render(request, "accounts/partials/payment_list_results.html", ctx)
        return render(request, self.template_name, ctx)


# ---------------------------------------------------------------------------
@login_required
def fx_rate_lookup(request):
    """The published rate for a currency pair on a given day, as JSON.

    Used by the payment form to show what a foreign-currency amount comes to
    in the book's own currency before it is saved. The form may override the
    number it gets back — whoever is entering the payment may well know the
    rate they actually got better than any published source does.

    Always answers 200. A rate that cannot be fetched is a blank field on the
    form for the user to fill in themselves, not an error to interrupt them
    with.
    """
    from accounting.services import get_exchange_rate

    source = (request.GET.get("from") or "").upper()
    target = (request.GET.get("to") or "").upper()
    if not source or not target:
        return JsonResponse({"rate": None, "reason": "currency missing"})
    if source == target:
        # No conversion to make; the form hides the row entirely.
        return JsonResponse({"rate": None, "reason": "same currency"})

    on_date = parse_date(request.GET.get("date") or "") or timezone.localdate()
    try:
        rate = get_exchange_rate(source, target, on_date=on_date)
    except Exception:
        rate = None
    return JsonResponse({
        "rate": str(rate) if rate else None,
        "date": on_date.isoformat(),
    })


def _fx_context(book):
    """What the form's converter needs, as JSON for the script tag.

    "null" when there is no book yet — the account has not been picked — and
    the script reads that as nothing to convert to and stays out of the way.
    """
    if book is None:
        return "null"
    base = book.effective_base_currency
    return json.dumps({"id": base.pk, "code": base.code, "symbol": base.symbol})


def _fx_account_context(current_account):
    """The account's own currency for the converter, when it keeps one.

    "null" for an account kept in the book's currency, which is every
    account but the few that trade in lira — the form then converts toward
    the book, as it always has. Otherwise a payment in any other currency
    converts toward this one instead: see Payment.rate_is_toward_account.
    """
    own = current_account.own_currency if current_account else None
    if own is None:
        return "null"
    return json.dumps({"id": own.pk, "code": own.code, "symbol": own.symbol})


def _partner_of(current_account):
    """The paired account in the other book, or None."""
    if current_account and current_account.mirror_account_id and current_account.mirror_since:
        return current_account.mirror_account
    return None


def _mirror_context(current_account):
    """What the form's "in the other book" picker offers: that book's cash
    accounts. Empty for an account that is not paired, and the picker is
    then not drawn at all."""
    partner = _partner_of(current_account)
    if partner is None:
        return {"mirror_book": None, "mirror_cash_accounts": CashAccount.objects.none()}
    return {
        "mirror_book": partner.book,
        "mirror_cash_accounts": (CashAccount.objects.select_related("currency")
                                 .filter(book=partner.book).order_by("name")),
    }


def _mirror_choice(request, current_account, currency_id):
    """The other book's cash account from the form's picker, or None.

    Blank says nothing yet — confirming then waits for an answer
    (Payment.needs_mirror_choice). Refuses a cash account outside the
    paired book, or in another currency than the payment: a cash account
    holds one currency, and the money lands in it whole.
    """
    partner = _partner_of(current_account)
    raw = (request.POST.get("mirror_cash_account") or "").strip()
    if partner is None or not raw:
        return None
    cash = (CashAccount.objects.filter(pk=int(raw), book_id=partner.book_id).first()
            if raw.isdigit() else None)
    if cash is None:
        raise ValidationError(_g("Choose one of %(book)s's cash accounts.")
                              % {"book": partner.book.name})
    if currency_id and cash.currency_id != int(currency_id):
        raise ValidationError(_g("%(cash)s holds %(code)s. Choose a cash account in the payment's currency.")
                              % {"cash": cash.label, "code": cash.currency.code})
    return cash


def _refuse_mirror(request, payment):
    """The other book's half of a payment is changed through the original."""
    if payment.is_mirror:
        messages.error(request, payment.mirror_lock_message())
        return redirect("accounts:payment_detail", pk=payment.pk)
    return None


# Create
# ---------------------------------------------------------------------------
def _initial_payment_type(requested, current_account):
    """The payment type the form should open on.

    The links only say which way the money moves — "payment" for money
    going out, "collection" for money coming in. Which type that is depends
    on who the account is: money going out to a customer is a refund to
    them, not a supplier payment, and money coming in from a supplier is a
    refund from them, not a collection. A "both"/other account keeps the
    plain type since either reading is possible.
    """
    if requested not in dict(Payment.PAYMENT_TYPES):
        return "collection"
    account_type = getattr(current_account, "type", None)
    if account_type == "customer" and requested == "payment":
        return "refund_in"
    if account_type == "supplier" and requested == "collection":
        return "refund_out"
    return requested


def _payment_draft(params):
    """What was typed on the form before it was reopened on another
    account (the "post it to their other-currency account" switch), so
    nothing has to be typed twice. Only well-formed values are kept;
    anything else is simply left for the form's own default."""
    draft = {}
    method = params.get("method")
    if method in dict(Payment.METHOD_CHOICES):
        draft["method"] = method
    try:
        typed_date = parse_date(params.get("date") or "")
    except ValueError:
        typed_date = None
    if typed_date:
        draft["date"] = typed_date.isoformat()
    raw_amount = params.get("amount") or ""
    try:
        amount = Decimal(raw_amount)
        if amount.is_finite() and amount > 0:
            draft["amount"] = format(amount, "f")
    except (InvalidOperation, ValueError):
        pass
    for key in ("currency", "cash_account"):
        value = params.get(key) or ""
        if value.isdigit():
            draft[key] = int(value)
    for key, limit in (("description", 300), ("notes", 5000)):
        value = (params.get(key) or "").strip()
        if value:
            draft[key] = value[:limit]
    return draft


def _sibling_context(current_account, book):
    """The same customer's accounts in other currencies in this book,
    keyed by currency id, for the form's "post it there instead" switch.
    JSON "{}" when there are none."""
    if current_account is None:
        return "{}"
    base = reverse("accounts:payment_create", kwargs={"book_id": book.pk})
    return json.dumps({
        str(a.default_currency_id): {
            "code": a.code, "name": a.name, "currency": a.default_currency.code,
            "url": f"{base}?account={a.pk}",
        }
        for a in sibling_accounts(current_account)
    })


@method_decorator(login_required, name="dispatch")
class PaymentCreate(View):
    template_name = "accounts/payment_form.html"

    def get(self, request):
        # Everything the form offers comes from the book in the path —
        # the accounts, the cash accounts, and the ?account= it opens on.
        # It used to offer every book's, so a member assigned one book
        # could read the others' customer names off the dropdown.
        prefilled_current_account = None
        current_account_id = request.GET.get("account")
        if current_account_id and current_account_id.isdigit():
            prefilled_current_account = CurrentAccount.objects.filter(
                pk=int(current_account_id), book=request.book).first()

        current_account_options = (
            CurrentAccount.objects.filter(book=request.book, is_active=True).order_by("name")
            if not prefilled_current_account else CurrentAccount.objects.none()
        )

        cash_qs = (CashAccount.objects.select_related("currency", "book")
                   .filter(book=request.book).order_by("name"))

        # "Take Payment" / "Make Payment" land here with ?type= so the
        # form opens on the right side without the user re-picking it.
        initial_type = _initial_payment_type(request.GET.get("type"), prefilled_current_account)

        return render(request, self.template_name, {
            "payment": None,
            "prefilled_current_account": prefilled_current_account,
            "current_account_options": current_account_options,
            "cash_accounts": cash_qs,
            "currencies": CurrencyCategory.objects.all().order_by("code"),
            "type_choices":   Payment.PAYMENT_TYPES,
            "method_choices": Payment.METHOD_CHOICES,
            "initial_type":   initial_type,
            "base_currency": _fx_context(prefilled_current_account.book if prefilled_current_account else None),
            "account_currency": _fx_account_context(prefilled_current_account),
            "payment_preview": payment_preview(),
            "cash_methods": sorted(Payment.CASH_METHODS),
            "draft": _payment_draft(request.GET) if prefilled_current_account else {},
            "sibling_accounts": _sibling_context(prefilled_current_account, request.book),
            **_mirror_context(prefilled_current_account),
        })

    def post(self, request):
        current_account_id = request.POST.get("account")
        if not current_account_id:
            messages.error(request, _g("An account must be selected."))
            return redirect("accounts:payment_create", book_id=request.book.pk)
        # The form only offers this book's accounts; a posted id is held
        # to the same rule, or the dropdown would be the only lock.
        current_account = get_object_or_404(
            CurrentAccount, pk=int(current_account_id), book=request.book)

        amount = _D(request.POST.get("amount"))
        if amount <= 0:
            messages.error(request, _g("Amount must be greater than zero."))
            return redirect("accounts:payment_create", book_id=request.book.pk)

        ptype = request.POST.get("type") or "collection"
        method = request.POST.get("method") or "bank_transfer"
        currency_id = int(request.POST.get("currency") or current_account.default_currency_id)
        cash_account_id = request.POST.get("cash_account") or None
        if cash_account_id:
            get_object_or_404(CashAccount, pk=int(cash_account_id), book=request.book)
        try:
            mirror_cash = _mirror_choice(request, current_account, currency_id)
        except ValidationError as ve:
            messages.error(request, " ".join(ve.messages))
            return redirect(reverse("accounts:payment_create", kwargs={"book_id": request.book.pk})
                            + f"?account={current_account.pk}&type={ptype}")

        with transaction.atomic():
            payment = Payment(
                current_account=current_account,
                book=current_account.book,
                number=_next_payment_number(current_account.book, ptype),
                type=ptype,
                method=method,
                status="draft",
                date=request.POST.get("date") or timezone.now().date(),
                amount=amount,
                currency_id=currency_id,
                cash_account_id=int(cash_account_id) if cash_account_id else None,
                mirror_cash_account=mirror_cash,
                description=request.POST.get("description", ""),
                notes=request.POST.get("notes", ""),
                created_by=getattr(request.user, "member", None),
            )
            # Toward the book or toward the account, by the currency picked.
            payment.set_stated_rate(_entered_rate(request))
            payment.save()

            # Auto-confirm if requested
            if request.POST.get("auto_confirm") == "1":
                _confirm_or_warn(request, payment)

        messages.success(request, _g("Payment created: %(number)s") % {"number": payment.number})
        _say_realised_fx(request, payment)
        return redirect("accounts:payment_detail", pk=payment.pk)


# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class PaymentDetail(View):
    template_name = "accounts/payment_detail.html"

    def get(self, request, pk):
        payment = get_object_or_404(
            Payment.objects.select_related("current_account", "book", "currency", "cash_account",
                                           "posted_movement"),
            pk=pk,
        )
        return render(request, self.template_name, {
            "payment": payment,
        })


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class PaymentEdit(View):
    """Edit a draft or a confirmed payment.

    A confirmed payment has already moved money — it posted a
    CurrentAccountMovement and shifted a cash account balance — so an edit
    has to walk both back and re-apply them: the ledger row is refreshed
    in place (resync_posted_movement), and the old cash effect is reversed
    before the new one lands.

    Cancelled payments are terminal: no edit.
    The account can't be switched either — moving a posted payment to a
    different current account is a new document, not an edit.
    """
    template_name = "accounts/payment_form.html"

    def _block_if_cancelled(self, request, payment):
        if payment.status == "cancelled":
            messages.warning(request, _g("Cancelled payments can't be edited. Create a new one if needed."))
            return redirect("accounts:payment_detail", pk=payment.pk)
        return None

    def get(self, request, pk):
        payment = get_object_or_404(
            Payment.objects.select_related("current_account", "book", "currency"), pk=pk)
        blocked = self._block_if_cancelled(request, payment) or _refuse_mirror(request, payment)
        if blocked:
            return blocked

        # Cash accounts of the account's own book — plus whichever one the
        # payment already points at, so an out-of-book pick made earlier
        # isn't silently dropped by a select that can't show it.
        cash_qs = (CashAccount.objects
                   .select_related("currency", "book")
                   .filter(Q(book=payment.current_account.book) | Q(pk=payment.cash_account_id))
                   .order_by("book", "name"))

        return render(request, self.template_name, {
            "payment": payment,
            "prefilled_current_account": payment.current_account,
            "current_account_options": CurrentAccount.objects.none(),
            "cash_accounts": cash_qs,
            "currencies": CurrencyCategory.objects.all().order_by("code"),
            "type_choices":   Payment.PAYMENT_TYPES,
            "method_choices": Payment.METHOD_CHOICES,
            "base_currency": _fx_context(payment.book or payment.current_account.book),
            "account_currency": _fx_account_context(payment.current_account),
            "payment_preview": payment_preview(),
            "cash_methods": sorted(Payment.CASH_METHODS),
            **_mirror_context(payment.current_account),
        })

    def post(self, request, pk):
        payment = get_object_or_404(Payment.objects.select_related("current_account", "currency"), pk=pk)
        blocked = self._block_if_cancelled(request, payment) or _refuse_mirror(request, payment)
        if blocked:
            return blocked

        amount = _D(request.POST.get("amount"))
        if amount <= 0:
            messages.error(request, _g("Amount must be greater than zero."))
            return redirect("accounts:payment_edit", pk=pk)

        # A confirmed payment is already in the books, so an edit must not
        # leave it moving cash through no cash box. Checked against what was
        # submitted, before anything is written.
        new_method = request.POST.get("method") or payment.method
        if (payment.status == "confirmed"
                and new_method in Payment.CASH_METHODS
                and not request.POST.get("cash_account")):
            messages.error(request, Payment.NEEDS_CASH_ACCOUNT)
            return redirect("accounts:payment_edit", pk=pk)
        try:
            mirror_cash = _mirror_choice(
                request, payment.current_account,
                request.POST.get("currency") or payment.currency_id)
        except ValidationError as ve:
            messages.error(request, " ".join(ve.messages))
            return redirect("accounts:payment_edit", pk=pk)
        if (payment.status == "confirmed" and new_method in Payment.CASH_METHODS
                and _partner_of(payment.current_account) is not None
                and mirror_cash is None):
            messages.error(request, Payment.NEEDS_MIRROR_CHOICE)
            return redirect("accounts:payment_edit", pk=pk)

        was_confirmed  = payment.status == "confirmed"
        old_cash_id    = payment.cash_account_id
        old_cash_delta = payment.amount * Decimal(payment.cash_sign)

        with transaction.atomic():
            payment.type   = request.POST.get("type")   or payment.type
            payment.method = request.POST.get("method") or payment.method
            payment.date   = request.POST.get("date")   or payment.date
            payment.amount = amount
            currency_id = request.POST.get("currency")
            if currency_id:
                payment.currency_id = int(currency_id)
            cash_account_id = request.POST.get("cash_account") or None
            # This book's cash accounts, or the one it already had — the
            # same set the form offers.
            if cash_account_id and int(cash_account_id) != old_cash_id:
                get_object_or_404(CashAccount, pk=int(cash_account_id),
                                  book=payment.current_account.book)
            payment.cash_account_id = int(cash_account_id) if cash_account_id else None
            payment.set_stated_rate(_entered_rate(request))
            payment.mirror_cash_account = mirror_cash
            payment.description = request.POST.get("description", "")
            payment.notes = request.POST.get("notes", "")
            # `number` deliberately stays as issued, prefix and all: a
            # document number is what people quote back at you, so a type
            # change must not silently renumber it.
            payment.save()

            if was_confirmed:
                # Reverse what the old figures put on the cash side (which
                # may have been a different account entirely), then apply
                # the new ones.
                _shift_cash(old_cash_id, -old_cash_delta)
                _shift_cash(payment.cash_account_id,
                            payment.amount * Decimal(payment.cash_sign))
                # ...and move the cash ledger row with it. Without this the
                # balance changed while the transactions page showed nothing,
                # which is exactly what linking an account after the fact
                # used to do: the money appeared, the row never did.
                payment.sync_cash_entry()

            payment.resync_posted_movement(user=request.user)

            if request.POST.get("auto_confirm") == "1" and payment.status == "draft":
                _confirm_or_warn(request, payment)

        messages.success(request, _g("Payment updated: %(number)s") % {"number": payment.number})
        _say_realised_fx(request, payment)
        return redirect("accounts:payment_detail", pk=payment.pk)


def _say_realised_fx(request, payment):
    """Tell the person what the rate they typed did, in the book's money.

    Said once, on the save that posted it: a typed rate settles the account
    at one figure while the money was worth another, and the gap went to
    5900 without anyone pressing a button. Nothing is said when the two
    agree, which is every payment left at the published rate.
    """
    if payment.status != "confirmed":
        return
    fx = payment.realised_fx()
    if not fx or fx["difference"] == 0:
        return
    report = reverse("accounts:fx_report", kwargs={"book_id": payment.book_id})
    words = {
        "amount": abs(fx["difference"]), "base": fx["base_code"], "number": payment.number,
        "qty": payment.amount, "currency": fx["currency"],
        "worth": fx["base_published"], "published": fx["published_rate"].normalize(),
        "settled": fx["base_stated"], "typed": fx["stated_rate"].normalize(),
    }
    if fx["difference"] > 0:
        text = _g("Exchange rate gain of %(base)s %(amount)s recorded on %(number)s: "
                  "%(qty)s %(currency)s is worth %(base)s %(worth)s at the published rate "
                  "%(published)s and settled %(base)s %(settled)s at your rate %(typed)s.") % words
    else:
        text = _g("Exchange rate loss of %(base)s %(amount)s recorded on %(number)s: "
                  "%(qty)s %(currency)s is worth %(base)s %(worth)s at the published rate "
                  "%(published)s and settled %(base)s %(settled)s at your rate %(typed)s.") % words
    messages.info(request, format_html(
        '{} <a href="{}">{}</a>', text, report,
        _g("Posted to 5900 Foreign Exchange Gain/Loss — see the exchange rate differences.")))


def _confirm_or_warn(request, payment):
    """Confirm a payment the form asked to confirm, or say why not.

    The payment is already saved as a draft by this point, so nothing typed
    is lost when confirming is refused — the draft is there to finish.
    """
    for missing, error in ((payment.needs_cash_account, Payment.NEEDS_CASH_ACCOUNT),
                           (payment.needs_mirror_choice, Payment.NEEDS_MIRROR_CHOICE)):
        if missing:
            messages.warning(request, _g("Saved as a draft, not confirmed: %(error)s")
                             % {"error": error})
            return False
    try:
        payment.confirm(user=request.user)
    except ValidationError as ve:
        messages.warning(request, _g("Saved but could not be confirmed: %(error)s") % {"error": ve})
        return False
    return True


# ---------------------------------------------------------------------------
# Confirm
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class PaymentConfirm(View):
    def post(self, request, pk):
        payment = get_object_or_404(Payment, pk=pk)
        for missing, error in ((payment.needs_cash_account, Payment.NEEDS_CASH_ACCOUNT),
                               (payment.needs_mirror_choice, Payment.NEEDS_MIRROR_CHOICE)):
            if missing:
                messages.error(request, _g("Confirmation failed: %(error)s") % {"error": error})
                return redirect("accounts:payment_detail", pk=payment.pk)
        try:
            payment.confirm(user=request.user)
            messages.success(request, _g("Payment confirmed: %(number)s") % {"number": payment.number})
            _say_realised_fx(request, payment)
        except ValidationError as ve:
            messages.error(request, _g("Confirmation failed: %(error)s") % {"error": ve})
        return redirect("accounts:payment_detail", pk=payment.pk)


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class PaymentCancel(View):
    def post(self, request, pk):
        payment = get_object_or_404(Payment, pk=pk)
        refused = _refuse_mirror(request, payment)
        if refused:
            return refused
        reason = request.POST.get("reason", "")
        payment.cancel(user=request.user, reason=reason)
        messages.success(request, _g("Payment cancelled."))
        # Cancelled from the list? Go back there (filters intact) instead
        # of bouncing to the detail page. Internal paths only.
        nxt = (request.POST.get("next") or "").strip()
        if nxt.startswith("/") and not nxt.startswith("//"):
            return redirect(nxt)
        return redirect("accounts:payment_detail", pk=payment.pk)


# ---------------------------------------------------------------------------
# Delete (draft only)
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class PaymentDelete(View):
    def post(self, request, pk):
        payment = get_object_or_404(Payment, pk=pk)
        if payment.status != "draft":
            messages.error(request, _g("Only draft payments can be deleted. Cancel confirmed payments instead."))
            return redirect("accounts:payment_detail", pk=payment.pk)
        label = payment.number
        book_id = payment.book_id       # read before the row goes
        payment.delete()
        messages.success(request, _g("Draft payment deleted: %(label)s") % {"label": label})
        return redirect("accounts:payment_list", book_id=book_id)
