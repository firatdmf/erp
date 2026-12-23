"""
Current account views — Phase 1.

    /accounting/accounts/                     → CurrentAccountList
    /accounting/accounts/new/                 → CurrentAccountCreate
    /accounting/accounts/<id>/                → CurrentAccountDetail    (summary + tabs)
    /accounting/accounts/<id>/statement/      → CurrentAccountStatement (ekstre)
    /accounting/accounts/<id>/edit/           → CurrentAccountEdit
    /accounting/accounts/<id>/delete/         → CurrentAccountDelete
    /accounting/accounts/<id>/movements/new/  → CurrentAccountMovementCreate (manual entry)
    /accounting/accounts/<id>/movements/<mid>/edit/    → CurrentAccountMovementEdit
    /accounting/accounts/<id>/movements/<mid>/delete/  → CurrentAccountMovementDelete (POST)
"""
import json
import re
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import generic
from django.utils.translation import gettext_lazy as _, gettext as _g
from django.views import View

from accounting.models import Book, CurrencyCategory
from .models import (
    CurrentAccount, CurrentAccountMovement, CurrentAccountSettings, CurrentAccountTransfer, Payment, Invoice,
)
from .forms import CurrentAccountTransferForm
from .services_accounts import sibling_accounts


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _books():
    return Book.objects.all().order_by("name")


def _member_books(request):
    """The books this reader may switch to — never the full list.

    A book they cannot open has no business appearing in a picker that
    would only 404 them.
    """
    from .services_accounts import member_books
    return member_books(getattr(request.user, "member", None))


def _currencies():
    return CurrencyCategory.objects.all().order_by("code")


# Movement types we expose to the user in dropdowns. We deliberately
# strip:
# - legacy_ar / legacy_ap → internal migration markers, never user-picked
# - check_in / check_out → handled by the dedicated Check/Note form
#                          (Quick Actions → "Check / Note"), no point
#                          duplicating them in the generic dropdown
#
# - collection / payment / advance_in / advance_out → money that moved.
#   Those are recorded with Take Payment / Make Payment, the one screen that
#   knows the method, the kasa or bank, the invoices paid and the rate. Typed
#   here they were booked as cash through no cash box at all, which is how
#   the cash account came to hold money no kasa shows. This form is for the
#   other job: what the account owes changed and no money moved.
#
# - order_sale / invoice_sale / invoice_purchase / return_sale /
#   return_purchase → trade. Orders and invoices post these themselves;
#   every one on the live books came from a document. Typed here they
#   would count the same goods twice, or count goods no document names.
#
# An existing row of a hidden type still opens with its own type selected
# (_movement_choices_including), so editing its description never re-types it.
_MONEY_MOVEMENT_TYPES = frozenset({"collection", "payment", "advance_in", "advance_out"})
_DOCUMENT_MOVEMENT_TYPES = frozenset({"order_sale", "invoice_sale", "invoice_purchase",
                                      "return_sale", "return_purchase"})
_HIDDEN_MOVEMENT_TYPES = ({"legacy_ar", "legacy_ap", "check_in", "check_out", "intercompany"}
                          | _MONEY_MOVEMENT_TYPES | _DOCUMENT_MOVEMENT_TYPES)

USE_PAYMENT_SCREEN = _("Money that moved is recorded with Take Payment or Make Payment, "
                       "which ask where it went.")
USE_DOCUMENT = _("Sales, purchases and their returns come from orders and invoices, "
                 "which post them to the account themselves.")


def _elsewhere(movement_type):
    """Why this type is not entered on the movement form, or None."""
    if movement_type in _MONEY_MOVEMENT_TYPES:
        return USE_PAYMENT_SCREEN
    if movement_type in _DOCUMENT_MOVEMENT_TYPES:
        return USE_DOCUMENT
    return None

OPENING_ONLY_WHEN_EMPTY = _("An opening balance can only be added to an account with no "
                            "movements yet. To correct a balance that already has history, "
                            "use an adjustment.")


def _opening_allowed(current_account, movement=None):
    """Whether an opening balance may be entered on this account.

    Only while nothing else is on it. An opening balance is what the
    account held before its first movement here; typed onto an account
    with history it restates the past under a name that says it is the
    starting point, and it books to Opening Balance Equity rather than to
    anything that explains the change. `movement` is the row being edited,
    which does not count against itself.
    """
    others = CurrentAccountMovement.objects.filter(current_account=current_account)
    if movement is not None:
        others = others.exclude(pk=movement.pk)
    return not others.exists()


def _user_movement_choices(current_account=None, movement=None):
    choices = [(v, l) for v, l in CurrentAccountMovement.MOVEMENT_TYPES
               if v not in _HIDDEN_MOVEMENT_TYPES]
    if current_account is not None and not _opening_allowed(current_account, movement):
        choices = [(v, l) for v, l in choices if v != "opening"]
    return choices


def _movement_choices_including(current, current_account=None, movement=None):
    """The dropdown for an EXISTING row: the normal choices, plus the
    row's own type when that isn't one we offer (an opening balance, a
    legacy marker). Keeps editing a description from quietly re-typing
    the movement."""
    choices = _user_movement_choices(current_account, movement)
    if current and current not in {v for v, _l in choices}:
        label = dict(CurrentAccountMovement.MOVEMENT_TYPES).get(current, current)
        choices = [(current, label)] + choices
    return choices


# Turkish letters and the ASCII letter each one folds to.
_TR_FROM = "ıİşŞğĞüÜöÖçÇâÂîÎûÛ"
_TR_TO   = "iIsSgGuUoOcCaAiIuU"


def tr_fold(value):
    """An ASCII, upper-cased form of a string, for comparing names.

    Search has to survive two separate problems at once. SQL's ILIKE
    folds only ASCII case, so 'ı'/'I' and 'i'/'İ' never meet — typing
    'kızılırmak' misses the stored 'KIZILIRMAK'. And people type on
    whatever keyboard they have: 'gurhan' has to find 'GÜRHAN', because
    requiring the reader to produce a Ü before they can look anything up
    is not a search box, it is a quiz.

    Folding both sides to plain uppercase ASCII settles both. The DB side
    is folded in SQL by tr_fold_expr() so no extension or extra column is
    needed.
    """
    return (value or "").translate(str.maketrans(_TR_FROM, _TR_TO)).upper()


def tr_fold_expr(field):
    """The same fold as tr_fold(), applied to a column by Postgres.

    translate() is standard SQL and needs no extension. There is no index
    behind it, which is fine at this size — a book holds low thousands of
    accounts, and the alternative is a denormalised column to keep in
    sync forever.
    """
    from django.db.models import Func, Value
    from django.db.models.functions import Upper
    return Upper(Func(field, Value(_TR_FROM), Value(_TR_TO), function="translate"))


def _tr_case_variants(q):
    """Deprecated — kept so older call sites keep working.

    Superseded by tr_fold()/tr_fold_expr(), which fold both sides once
    instead of guessing at the casings the user might have typed.
    """
    tr_upper = q.replace("i", "İ").replace("ı", "I").upper()
    tr_lower = q.replace("İ", "i").replace("I", "ı").lower()
    return {q, tr_upper, tr_lower}


DEFAULT_ACCOUNT_SORT = "-balance"


def _filter_current_accounts(request, apply_type=True):
    """Filtered account queryset.

    apply_type=False leaves the type filter off so the tab counts can be
    computed against everything else the user has narrowed to. A tab needs to
    answer "how many would I get if I clicked this", which is the current
    search, book, balance and active filters — but its own type, not the one
    already selected.
    """
    qs = CurrentAccount.objects.select_related("book", "default_currency").all()

    q = (request.GET.get("q") or "").strip()
    if q:
        needle = tr_fold(q)
        qs = qs.annotate(
            _f_code=tr_fold_expr("code"),
            _f_name=tr_fold_expr("name"),
        ).filter(
            Q(_f_code__contains=needle)
            | Q(_f_name__contains=needle)
            | Q(tax_number__icontains=q)
            | Q(email__icontains=q)
            | Q(phone__icontains=q)
        )

    # The book is not a filter the reader can drop — it is which business
    # the page is about, and it comes from the path. Summing two books'
    # balances into one total was the bug this replaced.
    qs = qs.filter(book=request.book)

    type_filter = request.GET.get("type") or ""
    if apply_type and type_filter in dict(CurrentAccount.TYPE_CHOICES):
        qs = qs.filter(type=type_filter)

    balance_filter = request.GET.get("balance") or ""
    if balance_filter == "positive":      # bize borçlu
        qs = qs.filter(cached_balance__gt=0)
    elif balance_filter == "negative":    # bizden alacaklı
        qs = qs.filter(cached_balance__lt=0)
    elif balance_filter == "zero":
        qs = qs.filter(cached_balance=0)
    elif balance_filter == "over_limit":
        qs = qs.filter(cached_balance__gt=0).extra(
            where=["cached_balance > credit_limit AND credit_limit > 0"]
        )

    # Whether the account stands for a CRM record. Not a tab: it cuts
    # across every type, and the set it names is a backlog to work
    # through rather than a kind of account. Most of the Laleli book came
    # in from the legacy ledger with nothing behind it, so this is the
    # only way to see what is still waiting to be identified.
    crm_filter = request.GET.get("crm") or ""
    unlinked = Q(contact__isnull=True, company__isnull=True)
    if crm_filter == "none":
        qs = qs.filter(unlinked)
    elif crm_filter == "linked":
        qs = qs.exclude(unlinked)

    # Default (no param) = active only; "0" = inactive only; "all" = both.
    # "all" is an explicit value on purpose — an empty one is stripped from
    # the fetch URL client-side and would silently fall back to the default.
    active = request.GET.get("active") or "1"
    if active == "1":
        qs = qs.filter(is_active=True)
    elif active == "0":
        qs = qs.filter(is_active=False)

    # Default: who owes us the most first, down to whom we owe the most —
    # the list is mostly opened to chase what is due.
    sort = request.GET.get("sort") or DEFAULT_ACCOUNT_SORT
    sort_map = {
        "name":      "name",
        "-name":     "-name",
        "code":      "code",
        "-code":     "-code",
        "balance":   "cached_balance",
        "-balance":  "-cached_balance",
        "recent":    "-last_movement_at",
        "-recent":   "last_movement_at",
    }
    # "id" tiebreaker: the sort fields aren't unique (duplicate names,
    # NULL last_movement_at, equal balances), and without a total order
    # Postgres may return the SAME row on two different pages while
    # another never appears at all.
    qs = qs.order_by(sort_map.get(sort, "-cached_balance"), "id")
    return qs


@method_decorator(login_required, name="dispatch")
class LegacyCollectionRedirect(generic.RedirectView):
    """Send a pre-split ledger URL to the same page in the working book.

    /accounting/accounts/ used to list every book at once. It now names a
    book, so the old address has to choose one — and the right choice is
    the same one every other book-less entry point makes: the viewer's
    working book.

    Kept rather than deleted because these URLs are in people's
    bookmarks, in old emails, and in any template not yet moved over.
    """
    permanent = False
    target = None

    def get_redirect_url(self, *args, **kwargs):
        from .services_accounts import get_default_book
        member = getattr(self.request.user, "member", None)
        book = get_default_book(member)
        url = reverse(self.target, kwargs={"book_id": book.pk})
        query = self.request.META.get("QUERY_STRING", "")
        return f"{url}?{query}" if query else url


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class CurrentAccountList(View):
    template_name = "accounts/current_account_list.html"

    def get(self, request):
        qs = _filter_current_accounts(request)

        # Aggregate totals across the filtered set (positive vs negative legs)
        totals = qs.aggregate(
            n=Count("id"),
            # Summed and filtered on the SAME column. These used to sum
            # cached_balance_base while filtering on cached_balance — two
            # columns holding one number, correct only for as long as they
            # agreed. The duplicate is gone; there is one balance now.
            owes_us=Sum("cached_balance", filter=Q(cached_balance__gt=0)),
            we_owe=Sum("cached_balance", filter=Q(cached_balance__lt=0)),
        )

        # One count per tab. Previously a single badge sat on the "All" tab and
        # the fetch handler wrote the FILTERED count into it, so selecting
        # Supplier left "All" reading the supplier count. Each tab now carries
        # its own, counted with every filter except type applied.
        untyped = _filter_current_accounts(request, apply_type=False)
        # .order_by() clears the sort before grouping. _filter_current_accounts orders by
        # name and id, and Django folds ordering fields into the GROUP BY — so
        # without this the aggregate groups by (type, name, id) and every count
        # comes back as 1.
        per_type = dict(untyped.order_by().values_list("type")
                        .annotate(n=Count("id")))
        all_count = untyped.count()
        # (value, label, count) so the template can just iterate — a template
        # cannot index a dict by a loop variable without a custom filter.
        type_tabs = [(val, label, per_type.get(val, 0))
                     for val, label in CurrentAccount.TYPE_CHOICES]
        tab_counts = {"": all_count}
        tab_counts.update({val: n for val, _l, n in type_tabs})

        # Paginate — stats above stay whole-filtered-set; only the rows page.
        from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
        # The rows show the linked record's country under the name.
        paginator = Paginator(qs.select_related("contact", "company"), 50)
        try:
            page = paginator.page(request.GET.get("page") or 1)
        except (EmptyPage, PageNotAnInteger):
            page = paginator.page(1)

        ctx = {
            "current_accounts":          page.object_list,
            "page":           page,
            "paginator":      paginator,
            "total_count":    totals["n"] or 0,
            "owes_us":        totals["owes_us"] or Decimal("0.00"),
            "we_owe":         abs(totals["we_owe"] or Decimal("0.00")),
            "net":            (totals["owes_us"] or Decimal("0.00")) + (totals["we_owe"] or Decimal("0.00")),
            "books":          _member_books(request),
            "type_choices":   CurrentAccount.TYPE_CHOICES,
            "all_count":      all_count,
            "type_tabs":      type_tabs,
            "tab_counts_json": json.dumps(tab_counts),
            "q":              request.GET.get("q", ""),
            "filter_book":    str(request.book.pk),
            "filter_type":    request.GET.get("type", ""),
            "filter_balance": request.GET.get("balance", ""),
            "filter_crm":     request.GET.get("crm", ""),
            "filter_active":  request.GET.get("active", "1"),
            "sort":           request.GET.get("sort") or DEFAULT_ACCOUNT_SORT,
        }
        # Dynamic search/filter: the page JS fetches with this header and
        # swaps ONLY the results block — no full page reload per keystroke.
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return render(request, "accounts/partials/current_account_list_results.html", ctx)
        return render(request, self.template_name, ctx)


# ---------------------------------------------------------------------------
# Create / Edit
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class CurrentAccountCreate(View):
    template_name = "accounts/current_account_form.html"

    # Who the account is in the CRM. There is no supplier kind: an account
    # we buy from is a company or contact like any other (CR14).
    ENTITY_TYPES = ("company", "contact")

    def get(self, request):
        from .services_accounts import new_customer_currency as _new_customer_currency
        return render(request, self.template_name, {
            "current_account": None,
            "books": _member_books(request),
            "currencies": _currencies(),
            # A new account starts in the currency this book opens
            # customers in (its own setting, else what it reports in), not
            # whichever currency sorts first.
            "default_currency_id": _new_customer_currency(request.book).pk,
            "type_choices": CurrentAccount.TYPE_CHOICES,
            "entity_types": self.ENTITY_TYPES,
        })

    def post(self, request):
        # A current account is never a floating record any more — creating one here
        # always creates the matching CRM company or contact alongside it,
        # so there's one job instead of two.
        from crm.models import Company, Contact
        from .services_accounts import (
            get_or_create_current_account_for_company,
            get_or_create_current_account_for_contact,
        )

        entity_type = request.POST.get("entity_type", "company")
        if entity_type not in self.ENTITY_TYPES:
            entity_type = "company"

        name = request.POST.get("name", "").strip()
        if not name:
            messages.error(request, _g("Name is required."))
            return redirect("accounts:create", book_id=request.book.pk)

        currency_id = request.POST.get("default_currency")
        if not currency_id:
            messages.error(request, _g("Currency is required."))
            return redirect("accounts:create", book_id=request.book.pk)

        email = request.POST.get("email", "").strip()
        phone = request.POST.get("phone", "").strip()
        address = request.POST.get("billing_address", "").strip()
        country = request.POST.get("billing_country", "").strip()
        member = getattr(request.user, "member", None)

        # Picked from the search on the form: the customer is already in
        # the CRM, so the account is attached to that record instead of
        # minting a second one.
        link_kind = request.POST.get("link_kind", "").strip()
        linked = None
        if link_kind:
            if link_kind not in _CRM_KINDS:
                messages.error(request, _g("Pick a contact or company."))
                return redirect("accounts:create", book_id=request.book.pk)
            linked = _crm_model(link_kind).objects.filter(
                pk=request.POST.get("link_id") or None).first()
            if linked is None:
                messages.error(request, _g("That CRM record no longer exists."))
                return redirect("accounts:create", book_id=request.book.pk)
            # A record holds one account per currency in a book: one in
            # the picked currency already is the account asked for.
            holder = CurrentAccount.objects.filter(
                book=request.book, default_currency_id=currency_id or None,
                **{link_kind: linked}).first()
            if holder is not None:
                messages.error(
                    request,
                    _g("%(name)s already has account %(code)s (%(account)s) in this book "
                       "in %(currency)s.")
                    % {"name": str(linked), "code": holder.code, "account": holder.name,
                       "currency": holder.default_currency.code},
                )
                return redirect("accounts:detail", pk=holder.pk)
            entity_type = link_kind

        try:
            if linked is not None:
                # A new account even when the record has one in another
                # currency: this is its account in the picked one.
                current_account = CurrentAccount(
                    book=request.book, type="customer", created_by=member,
                    name=name, **{link_kind: linked})
            elif entity_type == "company":
                if Company(directory=request.book.directory, name=name, country=country).name_is_taken():
                    messages.error(request, _g("A company with this name, city and country already exists."))
                    return redirect("accounts:create", book_id=request.book.pk)
                # Filed in this book's directory, not in that of the book
                # its author usually works in: the account is this book's.
                entity = Company.objects.create(
                    directory=request.book.directory,
                    name=name,
                    email=[email] if email else [],
                    phone=[phone] if phone else [],
                    address=address,
                    country=country,
                )
                current_account = get_or_create_current_account_for_company(
                    entity, member=member, book=request.book)
            else:
                entity = Contact.objects.create(
                    directory=request.book.directory,
                    name=name,
                    email=[email] if email else [],
                    phone=[phone] if phone else [],
                    address=address,
                    country=country,
                )
                current_account = get_or_create_current_account_for_contact(
                    entity, member=member, book=request.book)
        except Exception as exc:
            messages.error(request, _g("Could not create record: %(error)s") % {"error": exc})
            return redirect("accounts:create", book_id=request.book.pk)

        # Layer the current account-specific commercial/tax fields on top of the
        # row the service function just created.
        current_account.default_currency_id = int(currency_id)
        current_account.payment_term_days = int(request.POST.get("payment_term_days") or 30)
        current_account.credit_limit = Decimal(request.POST.get("credit_limit") or "0")
        current_account.discount_rate = Decimal(request.POST.get("discount_rate") or "0")
        current_account.tax_office = request.POST.get("tax_office", "")
        current_account.tax_number = request.POST.get("tax_number", "")
        current_account.identity_number = request.POST.get("identity_number", "")
        current_account.billing_address = address
        current_account.billing_city = request.POST.get("billing_city", "")
        current_account.billing_country = country
        current_account.email = email
        current_account.phone = phone
        current_account.notes = request.POST.get("notes", "")
        opening_balance = Decimal(request.POST.get("opening_balance") or "0")
        current_account.opening_balance = opening_balance
        current_account.opening_balance_date = request.POST.get("opening_balance_date") or None

        try:
            current_account.full_clean(exclude=["code"])
        except Exception as exc:
            messages.error(request, _g("Invalid data: %(error)s") % {"error": exc})
            return redirect("accounts:create", book_id=request.book.pk)
        current_account.save()

        # If opening balance non-zero, drop a single opening movement
        if opening_balance and opening_balance != Decimal("0"):
            CurrentAccountMovement.objects.create(
                current_account=current_account,
                book=current_account.book,
                date=current_account.opening_balance_date or timezone.now().date(),
                amount=opening_balance,
                currency=current_account.default_currency,
                movement_type="opening",
                description="Opening balance",
                created_by=member,
            )

        messages.success(request, _g("Account created: %(code)s") % {"code": current_account.code})
        return redirect("accounts:detail", pk=current_account.pk)


@method_decorator(login_required, name="dispatch")
class CurrentAccountEdit(View):
    template_name = "accounts/current_account_form.html"

    def get(self, request, pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        return render(request, self.template_name, {
            "current_account": current_account,
            "books": _member_books(request),
            "currencies": _currencies(),
            "type_choices": CurrentAccount.TYPE_CHOICES,
            "currency_locked": current_account.currency_is_locked,
        })

    def post(self, request, pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)

        current_account.name = request.POST.get("name", current_account.name).strip()
        # A linked account's name is its CRM record's: renamed here, the
        # record is renamed, and with it the party's accounts in every book.
        record = current_account.crm_link
        if record is not None and current_account.name and current_account.name != current_account.crm_name:
            refused = _rename_record(record, current_account.name)
            if refused:
                messages.error(request, refused)
                return redirect("accounts:edit", pk=current_account.pk)
        current_account.type = request.POST.get("type", current_account.type)
        current_account.payment_term_days = int(request.POST.get("payment_term_days") or current_account.payment_term_days)
        current_account.credit_limit = Decimal(request.POST.get("credit_limit") or "0")
        current_account.discount_rate = Decimal(request.POST.get("discount_rate") or "0")
        current_account.tax_office = request.POST.get("tax_office", "")
        current_account.tax_number = request.POST.get("tax_number", "")
        current_account.identity_number = request.POST.get("identity_number", "")
        current_account.billing_address = request.POST.get("billing_address", "")
        current_account.billing_city = request.POST.get("billing_city", "")
        current_account.billing_country = request.POST.get("billing_country", "")
        current_account.email = request.POST.get("email", "")
        current_account.phone = request.POST.get("phone", "")
        current_account.notes = request.POST.get("notes", "")
        current_account.is_active = request.POST.get("is_active") == "on"

        currency_id = request.POST.get("default_currency")
        if currency_id and str(current_account.default_currency_id) != str(currency_id):
            if current_account.currency_is_locked:
                # The form shows no picker once locked; this is a stale tab
                # or a hand-made POST. Refuse the whole save rather than
                # keep the other edits and drop the currency without a word.
                messages.error(request, _g(
                    "The currency of an account can't be changed once it has movements or invoices."))
                return redirect("accounts:edit", pk=current_account.pk)
            sibling = sibling_accounts(current_account).filter(
                default_currency_id=currency_id).first()
            if sibling is not None:
                messages.error(request, _g(
                    "%(name)s already has account %(code)s in %(currency)s in this book.")
                    % {"name": str(current_account.crm_link), "code": sibling.code,
                       "currency": sibling.default_currency.code})
                return redirect("accounts:edit", pk=current_account.pk)
            current_account.default_currency_id = int(currency_id)

        current_account.save()
        messages.success(request, _g("Account updated."))
        return redirect("accounts:detail", pk=current_account.pk)


# ---------------------------------------------------------------------------
# CRM link
#
# An account is meant to stand for someone the CRM already knows, and
# creating one here always mints the matching record. Nothing did that for
# the accounts carried in from the legacy Laleli ledger, and until now
# nothing could: CurrentAccountEdit never touched the three link fields, so 1,148
# accounts had no CRM record and no way to be given one short of a shell.
# Downstream code had begun working around the hole rather than closing it
# (warehouse intake reads through current account.supplier, which is empty for every
# imported account).
#
# So: a picker on the account page. Attach an existing record, mint one
# from what the account already knows about itself, or detach a wrong
# guess. One account at a time, by someone who recognises the name —
# there is no fuzzy match to be had here, the imported names ("AHMET
# ABİ", "İNNA GALA KOTOBSK 63 KARGO KOD 3325") overlap the CRM's 224
# companies in exactly zero places.
# ---------------------------------------------------------------------------
# One list, defined on the model beside the fields themselves — this used
# to be spelled out again here, and two copies of "which three FKs" is how
# a fourth would end up honoured in one place and not the other.
_CRM_KINDS = CurrentAccount.CRM_FIELDS


def _crm_subtitle(obj):
    """A second line for a picker row.

    Enough to tell two records with the same name apart without opening
    either — which is the whole job of this list.
    """
    bits = []
    from operating.cities import place_text
    place = place_text(getattr(obj, "city", ""), getattr(obj, "country", ""))
    if place:
        bits.append(place)
    email = getattr(obj, "email", None)
    if isinstance(email, list):          # Contact/Company hold an array
        email = email[0] if email else ""
    if email:
        bits.append(email)
    return " · ".join(bits)


def _crm_model(kind):
    from crm.models import Company, Contact
    return {"contact": Contact, "company": Company}[kind]


def _rename_record(record, name):
    """Give a CRM record a new name; its accounts follow (signals_accounts).

    Returns why not, or "" when done. A contact's name holds 50
    characters where an account's holds 200, and the name must be free
    in the record's directory: refused rather than cut short or doubled.
    """
    from crm.models import DuplicateName
    field = record.unique_name_field
    limit = record._meta.get_field(field).max_length
    if limit and len(name) > limit:
        return _g("%(record)s can hold a name of %(limit)s characters at most; "
                  "put the rest in a note on it.") % {"record": record, "limit": limit}
    setattr(record, field, name)
    try:
        record.save(update_fields=[field])
    except DuplicateName as exc:
        return str(exc)
    return ""


_CRM_SEARCH_LIMIT = 8


def _crm_candidates(book, q, exclude=None, currency=None):
    """CRM records matching `q`, each saying which account in `book`
    already holds it in `currency` (see CurrentAccountCrmSearch) — a
    record holds one account per currency, so one in another currency
    leaves it free. Without a currency, any account holds it."""
    from crm.models import Company, Contact

    q = (q or "").strip()
    if not q:
        return []
    needle = tr_fold(q)
    limit = _CRM_SEARCH_LIMIT

    found = {
        "contact": list(
            Contact.objects.of_book(book).annotate(_f=tr_fold_expr("name"))
            .filter(_f__contains=needle).order_by("name")[:limit]
        ),
        "company": list(
            Company.objects.of_book(book).annotate(_f=tr_fold_expr("name"))
            .filter(_f__contains=needle).order_by("name")[:limit]
        ),
    }

    results = []
    for kind in _CRM_KINDS:
        rows = found[kind]
        if not rows:
            continue
        # One query per kind, not one per row.
        holders_qs = CurrentAccount.objects.filter(book=book, **{f"{kind}__in": rows})
        if currency:
            holders_qs = holders_qs.filter(default_currency_id=currency)
        if exclude is not None:
            holders_qs = holders_qs.exclude(pk=exclude.pk)
        holders = {getattr(c, f"{kind}_id"): c for c in holders_qs}
        for obj in rows:
            held = holders.get(obj.pk)
            results.append({
                "kind": kind,
                "id": obj.pk,
                "label": str(obj),
                "sub": _crm_subtitle(obj),
                "taken": None if held is None else {
                    "code": held.code,
                    "name": held.name,
                    "url": reverse("accounts:detail", args=[held.pk]),
                },
            })
    return results


@method_decorator(login_required, name="dispatch")
class CurrentAccountCrmSearch(View):
    """Candidate CRM records for the account page's link picker (JSON).

    Matched with the same Turkish fold the account list searches by, so
    "gurhan" finds "GÜRHAN" from a keyboard that cannot type Ü.

    Every candidate says whether it is already spoken for IN THIS BOOK, in
    this account's currency. A CRM record holds at most one account per
    book per currency (the uniq_current_account_book_*_currency
    constraints), so offering a taken one could only end in an
    IntegrityError at save time. Naming the account that holds it is more
    useful than hiding it anyway: that account is usually the duplicate
    the reader was about to create by hand.
    """

    def get(self, request, pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        return JsonResponse({"results": _crm_candidates(
            current_account.book, request.GET.get("q"), exclude=current_account,
            currency=current_account.default_currency_id)})


@method_decorator(login_required, name="dispatch")
class CurrentAccountCreateCrmSearch(View):
    """The same candidates for the new-account form, which has no account
    yet — only the book it will land in and the currency picked on it."""

    def get(self, request):
        currency = request.GET.get("currency") or None
        if currency is not None and not str(currency).isdigit():
            currency = None
        return JsonResponse({"results": _crm_candidates(
            request.book, request.GET.get("q"), currency=currency)})


@method_decorator(login_required, name="dispatch")
class CurrentAccountCrmLink(View):
    """Attach the account to a CRM record, mint one for it, or detach it.

    Three actions on one route because they are one decision — who is
    this account? — and splitting them across three URLs would only make
    the redirect and the error handling three times over.
    """

    def post(self, request, pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        action = (request.POST.get("action") or "").strip()

        if action == "detach":
            if not current_account.crm_link_field:
                messages.info(request, _g("This account has no CRM link."))
                return redirect("accounts:detail", pk=current_account.pk)
            was = str(current_account.crm_link)
            current_account.contact = current_account.company = None
            current_account.save(update_fields=["contact", "company", "updated_at"])
            messages.success(
                request,
                _g("CRM link removed (%(name)s). The account and its ledger are untouched.")
                % {"name": was},
            )
            return redirect("accounts:detail", pk=current_account.pk)

        kind = (request.POST.get("kind") or "").strip()
        if kind not in _CRM_KINDS:
            messages.error(request, _g("Pick a contact or company."))
            return redirect("accounts:detail", pk=current_account.pk)

        if action == "create":
            obj = self._create(request, current_account, kind)
            if obj is None:
                return redirect("accounts:detail", pk=current_account.pk)
        elif action == "attach":
            obj = _crm_model(kind).objects.filter(pk=request.POST.get("id")).first()
            if obj is None:
                messages.error(request, _g("That CRM record no longer exists."))
                return redirect("accounts:detail", pk=current_account.pk)
        else:
            messages.error(request, _g("Unknown action."))
            return redirect("accounts:detail", pk=current_account.pk)

        # Checked before saving rather than caught afterwards: a
        # constraint violation would say "duplicate key value violates
        # uniq_current_account_book_company_currency", and the reader needs the account's
        # code, which is the thing they were actually looking for.
        holder = (CurrentAccount.objects
                  .filter(book=current_account.book,
                          default_currency_id=current_account.default_currency_id,
                          **{kind: obj})
                  .exclude(pk=current_account.pk).first())
        if holder is not None:
            messages.error(
                request,
                _g("%(name)s is already linked to account %(code)s (%(account)s) "
                   "in %(currency)s in this book. A CRM record holds one account "
                   "per currency — if these two are the same customer, the "
                   "balances belong on one of them.")
                % {"name": str(obj), "code": holder.code, "account": holder.name,
                   "currency": holder.default_currency.code},
            )
            return redirect("accounts:detail", pk=current_account.pk)

        # Exactly one of the three, always — clean() refuses two, and
        # re-pointing a link has to clear the old one to obey that.
        for field in _CRM_KINDS:
            setattr(current_account, field, obj if field == kind else None)
        # "name" too: linked, the account takes the record's name.
        current_account.save(update_fields=[*_CRM_KINDS, "name", "updated_at"])
        messages.success(request, _g("Linked to %(name)s.") % {"name": str(obj)})
        return redirect("accounts:detail", pk=current_account.pk)

    def _create(self, request, current_account, kind):
        """Mint the CRM record this account has been standing in for.

        Seeded from the account's own fields — the name, address and
        phone on an imported account are the only record of that customer
        anyone has, and retyping them into a CRM form is how they get
        retyped differently.

        Returns the object, or None after reporting why not.
        """
        from crm.models import Company, Contact

        name = (request.POST.get("name") or current_account.name or "").strip()
        if not name:
            messages.error(request, _g("Name is required."))
            return None

        email = (current_account.email or "").strip()
        phone = (current_account.phone or "").strip()
        address = (current_account.billing_address or "").strip()
        country = (current_account.billing_country or "").strip()

        if kind == "company":
            # Company.name is unique, and CurrentAccountCreate refuses a duplicate
            # rather than quietly reusing the existing row. Same here:
            # attaching to someone else's company because the names match
            # is a judgement only the reader can make, and the search box
            # above this button is how they make it.
            if Company(directory=current_account.book.directory, name=name,
                       country=country).name_is_taken():
                messages.error(
                    request,
                    _g("A company named %(name)s already exists — search for it "
                       "above and link to it instead.") % {"name": name},
                )
                return None
            obj = Company(name=name, email=[email] if email else [],
                          phone=[phone] if phone else [],
                          address=address, country=country)
        else:
            obj = Contact(name=name, email=[email] if email else [],
                          phone=[phone] if phone else [],
                          address=address, country=country)
        # Filed with the account it is made for, in that book's directory.
        obj.directory = current_account.book.directory

        try:
            # full_clean rather than a silent truncation: Contact.name
            # holds 50 characters and a phone 20, and half the imported
            # account names are longer than that. A name the CRM cannot
            # hold is worth saying out loud — cutting it in half here is
            # how a record becomes unfindable later.
            obj.full_clean()
            obj.save()
        except ValidationError as exc:
            messages.error(
                request,
                _g("Could not create the CRM record: %(error)s")
                % {"error": "; ".join(
                    f"{f}: {' '.join(m)}" for f, m in exc.message_dict.items())},
            )
            return None
        return obj


def _movement_owner(mv, linked_payment=None, linked_invoice=None, is_cancel_row=False):
    """Which document OWNS this ledger row, and where it is edited.

    A movement posted by a payment, an invoice or an order is not an
    entry anyone should edit in place: those documents recompute it
    (Payment.resync_posted_movement, Invoice.resync_posted_movement,
    post_order_movement), so a hand-edit here is overwritten the next
    time the document is touched — silently, and only sometimes. Such a
    row therefore sends the user to the document instead.

    Returns (label, url, editable_here). A manual movement — opening
    balance, adjustment, interest, discount — owns itself, and that is
    the only kind this app edits directly.
    """
    if is_cancel_row:
        # Half of a cancellation pair. Reversing a cancellation is not an
        # edit; it is a new document.
        return _("Cancellation record"), None, False
    if mv.mirror_of_id or mv.counterpart_of_id:
        # The other book's half of a paired inter-company movement — or
        # the row carrying that half's other side onto one of this book's
        # accounts. Rewritten from its original on every save, so it is
        # corrected there, in the other book.
        original = mv.mirror_of if mv.mirror_of_id else mv.counterpart_of.mirror_of
        return (_("Mirror of an entry in %(book)s") % {"book": original.book.name},
                reverse("accounts:movement_detail", args=[original.current_account_id, original.pk]),
                False)
    if linked_payment is not None:
        return (_("Collection / Payment"),
                reverse("accounts:payment_edit", args=[linked_payment.pk]), False)
    if linked_invoice is not None:
        # A purchase posts its supplier debt through its purchase record
        # (stored as an Invoice), so the row is corrected on the purchase.
        if linked_invoice.type == "purchase":
            return (_("Purchase"),
                    reverse("accounts:purchase_order_detail", args=[linked_invoice.pk]), False)
        return (_("Linked document"), None, False)
    if mv.source_id and mv.source_type_id:
        model = mv.source_type.model_class()
        if model is not None and model.__name__ == "Order":
            return (_("Order"),
                    reverse("operating:order_detail", args=[mv.source_id]), False)
        if model is not None and model.__name__ == "EquityExpense":
            # An expense somebody settled on the book's behalf. The expense
            # is what posts this row and what reposts it on every edit, so
            # it is corrected there — and now there is a page to send the
            # user to, which is why this is no longer a dead end. The
            # expense's own page, not its edit form: following a link from
            # a ledger row is asking what this is, not asking to change it.
            return (_("Expense"),
                    reverse("accounting:equity_expense_detail",
                            kwargs={"pk": mv.book_id, "expense_pk": mv.source_id}),
                    False)
        if model is not None and model.__name__ == "EquityDivident":
            # A dividend this account paid an owner for the book — corrected
            # on the dividend, for the same reason as an expense.
            return (_("Dividend"),
                    reverse("accounting:equity_dividend_detail",
                            kwargs={"pk": mv.book_id, "source_pk": mv.source_id}),
                    False)
        if model is not None and model.__name__ == "CurrentAccountTransfer":
            # One leg of a pair. Editing it alone would move a balance out
            # of one account without moving it into the other, so the row
            # is read-only here and corrected on the transfer, which
            # rewrites both legs together.
            return (_("Account transfer"),
                    reverse("accounts:transfer_edit", args=[mv.source_id]),
                    False)
        # Some other document we don't have a route for — still not ours
        # to edit, since whatever posted it can repost it.
        return _("Linked document"), None, False
    return None, None, True


def _row_description(mv, linked_payment=None, linked_invoice=None, is_cancel_row=False,
                     linked_order=None):
    """The text the Description column should print for this ledger row.

    A movement posted by a document gets an auto-generated description
    ("Tahsilat — COL-2026-000001", "Satis Faturasi FTR-2026-000004"),
    which is the Type column and the Reference column read back to the
    user a second time. So for those rows print what the *document*
    says instead: the note whoever entered the payment actually typed.
    Nothing to say is better than saying the number again, so when the
    document carries no text of its own the cell stays empty.

    Only a hand-entered movement — opening balance, adjustment, interest
    — has a description that is genuinely its own, and that one is
    printed as written.
    """
    if is_cancel_row:
        # "CANCEL — Tahsilat COL-2026-000001 (reason)". The reason is
        # the only part that isn't already on the row; without it the
        # row would read as a plain adjustment, so keep a label.
        reason = re.search(r"\(([^()]*)\)\s*$", mv.description or "")
        reason = reason.group(1).strip() if reason else ""
        return "%s — %s" % (_("Cancellation"), reason) if reason else _("Cancellation")
    if linked_payment is not None:
        return (linked_payment.description or "").strip()
    if linked_invoice is not None:
        # Invoices have no description of their own — only internal
        # notes, which are not for the statement.
        return ""
    if linked_order is not None:
        # "Order #314": the order's database id, beside the order NUMBER
        # in the Reference column — one order named twice, two ways. Its
        # lines are what describe it (statement_order_lines).
        return ""
    return (mv.description or "").strip()


# ---------------------------------------------------------------------------
# Which rows count is no longer decided here.
#
# This file used to carry _cancelled_movement_q(), which re-derived "is
# this half of a cancelled document's pair?" from the documents on every
# render. The account page did not use it, so the two printed different
# numbers for the same account whenever the excluded set failed to sum to
# zero — which a hard-deleted payment caused, because the CANCEL half was
# matched on reference text that outlived the document while its partner
# was matched on a status that did not.
#
# The answer is now stored on the row as CurrentAccountMovement.is_void, backfilled
# once by migration 0086, and read through CurrentAccountMovementQuerySet.live() by
# both the statement and recompute_balance. One rule, one answer.
# ---------------------------------------------------------------------------


def _attach_links(rows):
    """Annotate each {'mv': ..., 'balance_after': ...} row with the
    Payment/Invoice it relates to and whether it is the cancellation
    counter-movement (so the template can avoid double-stamping the
    CANCELLED badge on the original row)."""
    from django.contrib.contenttypes.models import ContentType
    pay_ct = ContentType.objects.get_for_model(Payment)
    inv_ct = ContentType.objects.get_for_model(Invoice)

    # Pre-fetch all Payment/Invoice rows referenced via the generic
    # source FK (one query each, not N).
    cancel_pay_ids = [
        r["mv"].source_id for r in rows
        if r["mv"].movement_type == "adjustment"
        and r["mv"].source_type_id == pay_ct.id and r["mv"].source_id
    ]
    cancel_inv_ids = [
        r["mv"].source_id for r in rows
        if r["mv"].movement_type == "adjustment"
        and r["mv"].source_type_id == inv_ct.id and r["mv"].source_id
    ]
    pay_map = {p.pk: p for p in Payment.objects.filter(pk__in=cancel_pay_ids)} if cancel_pay_ids else {}
    inv_map = {i.pk: i for i in Invoice.objects.filter(pk__in=cancel_inv_ids)} if cancel_inv_ids else {}

    # The order behind each sale and its reversal — one query.
    from accounting.services_accounts import ORDER_MOVEMENT_TYPES
    from operating.models import Order
    order_ct = ContentType.objects.get_for_model(Order)
    order_map = Order.objects.in_bulk({
        r["mv"].source_id for r in rows
        if r["mv"].source_type_id == order_ct.id and r["mv"].source_id
        and r["mv"].movement_type in ORDER_MOVEMENT_TYPES
    })

    for r in rows:
        mv = r["mv"]
        linked_pay = None
        linked_inv = None
        is_cancel = False

        # 1) Originals — Payment.posted_movement (OneToOne reverse).
        try:
            linked_pay = mv.payment
        except Payment.DoesNotExist:
            linked_pay = None
        if linked_pay is None:
            try:
                linked_inv = mv.invoice
            except Invoice.DoesNotExist:
                linked_inv = None

        # 2) Cancellation counter-movements — generic FK source.
        if not linked_pay and not linked_inv and mv.movement_type == "adjustment" and mv.source_id:
            if mv.source_type_id == pay_ct.id:
                linked_pay = pay_map.get(mv.source_id)
                is_cancel = bool(linked_pay)
            elif mv.source_type_id == inv_ct.id:
                linked_inv = inv_map.get(mv.source_id)
                is_cancel = bool(linked_inv)

        linked_order = (order_map.get(mv.source_id)
                        if mv.source_type_id == order_ct.id
                        and mv.movement_type in ORDER_MOVEMENT_TYPES else None)

        r["linked_payment"] = linked_pay
        r["linked_invoice"] = linked_inv
        r["linked_order"] = linked_order
        r["is_cancel_row"] = is_cancel
        r["description"] = _row_description(mv, linked_pay, linked_inv, is_cancel,
                                             linked_order)

        owner_label, owner_url, editable = _movement_owner(
            mv, linked_pay, linked_inv, is_cancel)
        r["owner_label"] = owner_label
        r["owner_edit_url"] = owner_url
        r["editable"] = editable
        r["edit_url"] = (
            reverse("accounts:movement_edit", args=[mv.current_account_id, mv.pk])
            if editable else owner_url
        )
    return rows


def _statement_line(name, sku, variant, variant_sku, quantity, unit, price, amount):
    """One line under a statement row, the same shape whichever document
    it came from, so the page and the PDF print a sale's lines and a
    purchase's with one template."""
    return {"name": name, "sku": sku or "", "variant": variant or "",
            "variant_sku": variant_sku or "", "quantity": quantity or 0,
            "unit": unit, "price": price or 0, "amount": amount}


def statement_order_lines(order):
    """What an order row of a statement opens to: its lines and the
    delivery or discount added on top, as the order sheet prints them
    (operating.views.build_order_print_rows — one rule, so the statement
    and the order sheet cannot word a line differently)."""
    from operating.views import build_order_print_rows
    items, total, _qty, _packs = build_order_print_rows(order)
    return {
        "items": [
            _statement_line(it.product.title or str(it.product), it.product.sku,
                            it.variant_label,
                            it.product_variant.variant_sku if it.product_variant_id else "",
                            it.quantity, it.unit_short, it.price, it.line_total_calc)
            for it in items],
        "adjustments": [{"label": a.label, "amount": a.amount}
                        for a in order.adjustments.order_by("position", "pk")],
        "total": total,
        "symbol": order.currency_symbol,
        "url": reverse("operating:order_detail", args=[order.pk]),
        "open_label": _("Open the order"),
    }


def statement_purchase_lines(invoice):
    """What a purchase row of a statement opens to: the lines bought, as
    the purchase stores them. A line tied to the catalogue is named by
    its product and variant like an order line; a free-text line by what
    was typed. Discount and VAT, where the purchase has any, follow the
    lines the way an order's delivery does, so the lines add up to the
    row's amount."""
    from operating.views import _variant_label
    from marketing import units
    items = []
    for it in invoice.items.select_related("product", "variant"):
        variant = _variant_label(it.variant) if it.variant_id else "-"
        items.append(_statement_line(
            it.product.title if it.product_id else it.description,
            it.product.sku if it.product_id else "",
            None if variant == "-" else variant,
            it.variant.variant_sku if it.variant_id else "",
            it.quantity, units.unit_short(it.unit), it.unit_price, it.subtotal))
    adjustments = []
    if invoice.discount_amount:
        adjustments.append({"label": _("Discount"), "amount": -invoice.discount_amount})
    if invoice.tax_amount:
        adjustments.append({"label": _("VAT"), "amount": invoice.tax_amount})
    return {
        "items": items,
        "adjustments": adjustments,
        "total": invoice.total,
        "symbol": invoice.currency.symbol,
        "url": reverse("accounts:purchase_order_detail", args=[invoice.pk]),
        "open_label": _("Open the purchase"),
    }


class CurrentAccountStatementOrderLines(View):
    """An order row's lines, fetched when its chevron is opened.

    Only an order that has a sale or its reversal on THIS account: the
    address names both, and the account is what the viewer was let into
    (see `owned`), so an order billed elsewhere is not read through it."""

    def get(self, request, pk, order_pk):
        from django.contrib.contenttypes.models import ContentType
        from accounting.services_accounts import ORDER_MOVEMENT_TYPES
        from operating.models import Order

        current_account = get_object_or_404(CurrentAccount, pk=pk)
        on_this_account = current_account.movements.filter(
            source_type=ContentType.objects.get_for_model(Order),
            source_id=order_pk, movement_type__in=ORDER_MOVEMENT_TYPES,
        ).exists()
        if not on_this_account:
            raise Http404("No such order on this account.")
        order = get_object_or_404(Order, pk=order_pk)
        return render(request, "accounts/_statement_lines.html",
                      {"lines": statement_order_lines(order)})


class CurrentAccountStatementPurchaseLines(View):
    """A purchase row's lines, fetched when its chevron is opened — only a
    purchase posted to THIS account, for the reason the order view gives."""

    def get(self, request, pk, invoice_pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        invoice = get_object_or_404(Invoice, pk=invoice_pk, type="purchase",
                                    current_account=current_account)
        return render(request, "accounts/_statement_lines.html",
                      {"lines": statement_purchase_lines(invoice)})


# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------
class RetailCurrentAccountRedirect(View):
    """Jump to the shared walk-in sales account.

    Retail used to have a defter of its own (a "Perakende" Book with its
    own till and EquityRevenue rows) alongside this current account, which recorded
    every walk-in sale twice in two places that drifted apart. The book
    is gone; the PERAKENDE current account is the single retail record, so the
    nav's "Perakende Satışları" entry lands here.

    Resolved by code rather than a hardcoded pk because each brand runs
    its own schema — current account 17 on demfirat is not current account 17 on another brand.
    """

    def get(self, request):
        from accounting.services_accounts import (
            RETAIL_CURRENT_ACCOUNT_CODE, get_or_create_retail_current_account,
        )

        current_account = CurrentAccount.objects.filter(code=RETAIL_CURRENT_ACCOUNT_CODE).first()
        if not current_account:
            # Nothing sold at the counter yet — create the account so the
            # link never dead-ends on a fresh install.
            current_account = get_or_create_retail_current_account(
                member=getattr(request.user, "member", None))
        return redirect("accounts:detail", pk=current_account.pk)


class CurrentAccountDetail(View):
    template_name = "accounts/current_account_detail.html"

    def get(self, request, pk):
        current_account = get_object_or_404(
            CurrentAccount.objects.select_related("book", "default_currency",
                                               "contact", "company"),
            pk=pk,
        )
        # A few more than the 20 shown, because cancelled pairs are
        # dropped below and would otherwise shorten the list.
        recent_movements = list(
            current_account.movements
            .select_related("currency", "created_by__user")
            .order_by("-date", "-id")[:30]
        )

        # A lira account's balance, and the column walking back from it,
        # read in lira — see CurrentAccount.own_currency_balance. Converted
        # up front so that a row with no rate drops the whole page back to
        # the base figures, rather than leaving a column that changes
        # currency halfway down.
        own_balance = current_account.own_currency_balance()
        own_values = {}
        if own_balance is not None:
            for mv in recent_movements:
                amount, rate = current_account.in_own_currency(mv)
                if amount is None:
                    own_balance = None
                    break
                own_values[mv.pk] = (amount, rate)

        movements_with_balance = []
        if own_balance is not None:
            running = own_balance
            for mv in recent_movements:
                amount, rate = own_values[mv.pk]
                movements_with_balance.append({
                    "mv": mv, "balance_after": running,
                    # Only where a conversion happened, as with conversion_facts.
                    "own_fx": {"amount": amount, "rate": rate} if rate else None,
                })
                running -= amount
        else:
            # cached_balance is a base-currency (USD) figure, so the walk back
            # through it has to use amount_base too — subtracting a raw EUR
            # `amount` from a USD balance is what made these columns disagree.
            running = current_account.cached_balance
            for mv in recent_movements:
                movements_with_balance.append({"mv": mv, "balance_after": running})
                running -= mv.amount_base
        # Old cancel pairs read as the same collection listed twice, one
        # of the halves looking live. Dropping AFTER the walk keeps every
        # surviving row's balance the one it actually had, and a pair
        # sums to zero so nothing downstream shifts.
        movements_with_balance = [
            r for r in movements_with_balance if not r["mv"].is_void
        ][:20]
        _attach_links(movements_with_balance)
        # Twenty rows with no word that more exist read as the whole
        # account. On one whose opening entries are its oldest rows, that
        # hid the very lines that explain the balance.
        movement_count = current_account.movements.live().count()

        # Orders attached to this current account — newest first. Items prefetched
        # so gross_profit() can run cheaply in the template if needed.
        from operating.models import Order

        recent_orders = Order.with_pre_order_flag(
            current_account.orders.select_related("contact", "company", "web_client")
            .prefetch_related("items__product", "items__product_variant",
                              # Each order's total is net of these.
                              "adjustments")
            .order_by("-created_at")
        )[:20]

        # Orders not completed yet are not in the balance — they are billed
        # when they ship (post_order_movement). Listed under it, per
        # currency, so what is coming is still in view.
        open_totals = {}
        open_count = 0
        for order in (current_account.orders.exclude(status__in=(
                "shipped", "in_transit", "out_for_delivery", "delivered",
                "cancelled", "returned"))
                .select_related("currency")
                .prefetch_related("items", "adjustments")):
            open_count += 1
            symbol = order.currency_symbol
            open_totals[symbol] = open_totals.get(symbol, Decimal("0")) + order.billable_value()
        open_orders = {"count": open_count,
                       "totals": [{"symbol": s, "amount": a} for s, a in open_totals.items()]}

        # What the balance is worth at today's rate, beside the figure the
        # book carries. Both lines and the FX panel under them read from the
        # one fx_position call, so they cannot quote different numbers, and
        # the second is left off where it would only repeat the first.
        from accounting.services_fx import fx_position

        fx = fx_position(current_account)
        today_balance = today_rate = None
        if fx and not fx.get("unavailable"):
            today_rate = fx["rate"]
            if fx["base_at_rate"] != current_account.cached_balance:
                today_balance = fx["base_at_rate"]

        ctx = {
            "current_account":     current_account,
            "own_balance": own_balance,
            "own_balance_label": (current_account.label_for(own_balance)
                                  if own_balance is not None else ""),
            "today_balance": today_balance,
            "today_rate": today_rate,
            "fx": fx,
            "movements": movements_with_balance,
            # The Balance column walks the own-currency figure when there
            # is one, the base figure otherwise — and says which.
            "balance_symbol": ((current_account.own_currency.symbol or current_account.own_currency.code)
                               if own_balance is not None else current_account.display_currency_symbol),
            "movement_count": movement_count,
            "movements_shown": len(movements_with_balance),
            "recent_orders": recent_orders,
            "open_orders": open_orders,
            "movement_type_choices": _user_movement_choices(),
            "currencies": _currencies(),
            # Buttons on the CRM picker, in the order the CRM itself
            # thinks about people: a person, then the firm they work for.
            "crm_new_kinds": [
                ("contact",  _("New contact")),
                ("company",  _("New company")),
            ],
        }
        return render(request, self.template_name, ctx)


# ---------------------------------------------------------------------------
# Statement (Ekstre)
# ---------------------------------------------------------------------------
def _cancelled_documents(current_account, date_from="", date_to=""):
    """This account's cancelled documents, for the statement's cancelled view.

    That view filters movements on is_void, and a cancelled PURCHASE leaves
    such rows behind. A cancelled PAYMENT does not: Payment.cancel deletes
    the movement outright rather than voiding it, deliberately, so the
    account's history is not padded with a dead line for every correction —
    the record lives on the Payment, which keeps its number and status.

    Which left the page half-answering its own question. Asking for what
    was cancelled returned the purchases and silently omitted the payments,
    with nothing to say the rest existed. The documents are listed here
    beside the rows, so the answer is complete without either of those
    cancellation policies having to change.
    """
    from django.urls import reverse as _reverse

    def _window(qs, field):
        if date_from:
            qs = qs.filter(**{f"{field}__gte": date_from})
        if date_to:
            qs = qs.filter(**{f"{field}__lte": date_to})
        return qs

    docs = []
    # Purchases are stored as Invoice rows; invoices proper are printouts
    # and are never cancelled.
    for inv in _window(
        current_account.invoices.filter(status="cancelled", type="purchase")
        .select_related("currency"), "date"
    ):
        docs.append({
            "kind": _("Purchase"), "label": inv.display_number, "date": inv.date,
            "amount": inv.total, "currency": inv.currency,
            "url": _reverse("accounts:purchase_order_detail", args=[inv.pk]),
        })
    for pay in _window(
        current_account.payments.filter(status="cancelled").select_related("currency"), "date"
    ):
        docs.append({
            "kind": pay.get_type_display(), "label": pay.number, "date": pay.date,
            "amount": pay.amount, "currency": pay.currency,
            "url": _reverse("accounts:payment_detail", args=[pay.pk]),
        })
    for chk in _window(
        current_account.checks.filter(status="cancelled").select_related("currency"), "issue_date"
    ):
        docs.append({
            "kind": chk.get_instrument_display(), "label": chk.serial_no,
            "date": chk.issue_date, "amount": chk.amount, "currency": chk.currency,
            "url": _reverse("accounts:check_detail", args=[chk.pk]),
        })
    # date can be None on nothing here, but a stable order beats three
    # queries' worth of arbitrary interleaving.
    docs.sort(key=lambda d: (d["date"], d["label"]), reverse=True)
    return docs


@method_decorator(login_required, name="dispatch")
class CurrentAccountStatement(View):
    template_name = "accounts/current_account_statement.html"

    def get(self, request, pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)

        # ── Filters from query string ──────────────────────────────
        date_from = request.GET.get("date_from") or ""
        date_to   = request.GET.get("date_to")   or ""
        direction = (request.GET.get("direction") or "").strip()   # in / out
        status_f  = (request.GET.get("status") or "").strip()      # cancelled

        # Base queryset — date range first so the prior-balance
        # calculation stays correct.
        base = current_account.movements.select_related("currency", "created_by__user").all()
        qs = base.order_by("date", "id")
        if date_from:
            qs = qs.filter(date__gte=date_from)
        if date_to:
            qs = qs.filter(date__lte=date_to)

        # Status:
        #   default / direction filters → ACTIVE only (cancelled hidden
        #     from list and totals)
        #   status=cancelled → ONLY cancelled rows
        # is_void is the SAME rule CurrentAccount.recompute_balance sums by,
        # so an unfiltered statement closes on the account's balance by
        # construction rather than by argument. See CurrentAccountMovementQuerySet.
        if status_f == "cancelled":
            qs = qs.void()
        else:
            qs = qs.live()

        # Direction (only meaningful when status != cancelled):
        if status_f != "cancelled":
            if direction == "in":
                qs = qs.filter(amount__lt=0)
            elif direction == "out":
                qs = qs.filter(amount__gt=0)

        # Walking forward → running balance per row.
        # Opening balance uses prior movements (also excluding
        # cancelled, so the live ledger stays consistent).
        rows = []
        prior_qs = base
        if date_from:
            prior_qs = prior_qs.filter(date__lt=date_from)
        else:
            prior_qs = prior_qs.none()
        if status_f != "cancelled":
            prior_qs = prior_qs.live()

        # The account's own currency when it keeps one — the figure its
        # page and its printed statement give — else base throughout (see
        # CurrentAccount.recompute_balance). One answer for the whole page:
        # a row with no rate drops it all back to base, never half.
        from accounting.services_accounts import (
            statement_currency_symbol, statement_in_own_currency)
        prior = list(prior_qs)
        movements = list(qs)
        currency, own = statement_in_own_currency([current_account], prior + movements)
        if own is None:
            currency = None

        def figure(mv):
            """(amount in the statement's currency, rate toward it)."""
            if own is None:
                return mv.amount_base, None
            # An FX revaluation counts for nothing in the account's own
            # currency, as in own_currency_balance; its row still shows.
            return own.get(mv.pk, (Decimal("0.00"), None))

        opening = sum((figure(mv)[0] for mv in prior), Decimal("0.00"))
        running = opening

        for mv in movements:
            amount, rate = figure(mv)
            running += amount
            rows.append({"mv": mv, "amount": amount, "own_rate": rate,
                         "balance_after": running})
        _attach_links(rows)

        # Reading order is a DISPLAY choice, made after the walk. The
        # query itself has to stay oldest-first whatever the user picks:
        # every row's balance is the opening balance plus everything
        # before it, so computing it backwards would print a different
        # number on every line.
        sort = "desc" if request.GET.get("sort") == "desc" else "asc"

        # Totals match the filtered rows. For cancelled-only view this
        # naturally shows the cancelled amount (debit/credit both sum
        # since each cancellation has +X and -X) and closing = 0.
        # In the statement's currency, like the balance they close on —
        # summing each row's entered amount added euros to dollars.
        debit_total = Decimal("0.00")
        credit_total = Decimal("0.00")
        for r in rows:
            if r["amount"] > 0:
                debit_total += r["amount"]
            else:
                credit_total += abs(r["amount"])

        if sort == "desc":
            rows = list(reversed(rows))

        ctx = {
            "current_account":         current_account,
            "rows":         rows,
            "cancelled_documents": (
                _cancelled_documents(current_account, date_from, date_to)
                if status_f == "cancelled" else []
            ),
            "sort":         sort,
            "opening":      opening,
            "closing":      running,
            "debit_total":  debit_total,
            "credit_total": credit_total,
            "statement_currency": currency,
            "currency_symbol": statement_currency_symbol(currency),
            "date_from":    date_from,
            "date_to":      date_to,
            "filter_direction": direction,
            "filter_status":    status_f,
        }
        # HTMX partial — when the filter bar fires, swap only the
        # results region instead of re-rendering the whole page.
        if request.headers.get("HX-Request") == "true":
            return render(request, "accounts/_current_account_statement_results.html", ctx)
        return render(request, self.template_name, ctx)


# ---------------------------------------------------------------------------
# All-accounts printable statement — every current account's CURRENT balance, split
# into who owes us (borçlular) vs who we owe (alacaklılar) so each side
# can be printed on its own.
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class CurrentAccountStatementAll(View):
    template_name = "accounts/current_account_statement_all.html"

    def get(self, request):
        # The book the URL names (book_scoped). The page predates book
        # scoping and once listed every book's accounts, so a member of
        # one business read the others' customers and balances.
        current_accounts = (
            CurrentAccount.objects.filter(is_active=True, book=request.book)
            .select_related("book", "default_currency")
            .exclude(cached_balance=0)
            .order_by("-cached_balance")
        )
        debtors = [c for c in current_accounts if c.cached_balance > 0]     # owe US
        creditors = [c for c in current_accounts if c.cached_balance < 0]   # WE owe them

        creditors_total = sum((c.cached_balance for c in creditors), Decimal("0.00"))
        return render(request, self.template_name, {
            "debtors": debtors,
            "creditors": creditors,
            "debtors_total": sum((c.cached_balance for c in debtors), Decimal("0.00")),
            "creditors_total": abs(creditors_total),
            "generated_at": timezone.now(),
        })


# ---------------------------------------------------------------------------
# Manual movement (used until Invoice/Payment phases land)
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class CurrentAccountMovementCreate(View):
    template_name = "accounts/movement_form.html"

    def get(self, request, pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        return render(request, self.template_name, {
            "current_account": current_account,
            "movement_type_choices": _user_movement_choices(current_account),
            # A new account starts with its opening balance; any other
            # starts on an adjustment, as it always has.
            "default_movement_type": ("opening" if _opening_allowed(current_account)
                                      else "adjustment"),
            "currencies": _currencies(),
            "credit_orders": _credit_orders(current_account),
            **_movement_currency_rule(current_account),
        })

    def post(self, request, pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)

        try:
            amount = Decimal(request.POST.get("amount") or "0")
        except Exception:
            messages.error(request, _g("Invalid amount."))
            return redirect("accounts:movement_create", pk=current_account.pk)

        if amount == 0:
            messages.error(request, _g("Amount cannot be zero."))
            return redirect("accounts:movement_create", pk=current_account.pk)

        # User picks "direction" — debit/credit — separately from absolute amount
        direction = request.POST.get("direction") or "debit"
        signed = abs(amount) if direction == "debit" else -abs(amount)

        currency_id = request.POST.get("currency") or current_account.default_currency_id
        movement_type = request.POST.get("movement_type") or "adjustment"

        if _elsewhere(movement_type):
            messages.error(request, _elsewhere(movement_type))
            return redirect("accounts:movement_create", pk=current_account.pk)
        if movement_type == "opening" and not _opening_allowed(current_account):
            messages.error(request, OPENING_ONLY_WHEN_EMPTY)
            return redirect("accounts:movement_create", pk=current_account.pk)

        problem = CurrentAccountMovement.direction_problem(movement_type, direction)
        if problem:
            messages.error(request, problem)
            return redirect("accounts:movement_create", pk=current_account.pk)
        problem = CurrentAccountMovement.closing_limit_problem(
            current_account, movement_type, direction, amount,
            get_object_or_404(CurrencyCategory, pk=int(currency_id)),
            request.POST.get("date") or timezone.now().date())
        if problem:
            messages.error(request, problem)
            return redirect("accounts:movement_create", pk=current_account.pk)

        try:
            mv = CurrentAccountMovement(
                current_account=current_account,
                book=current_account.book,
                date=request.POST.get("date") or timezone.now().date(),
                due_date=request.POST.get("due_date") or None,
                amount=signed,
                currency_id=int(currency_id),
                movement_type=movement_type,
                description=request.POST.get("description", ""),
                reference=request.POST.get("reference", ""),
                created_by=getattr(request.user, "member", None),
            )
            _set_credit_order(mv, request, current_account)
            mv.save()
        except ValidationError as exc:
            # A debt-changing type in another currency — see
            # CurrentAccountMovement.check_currency.
            messages.error(request, " ".join(exc.messages))
            return redirect("accounts:movement_create", pk=current_account.pk)

        # Payment mirror (collection / payment types) is handled by the
        # post_save signal on CurrentAccountMovement — see signals.py. That way
        # any code path that creates such a movement automatically
        # gets a matching Payment, not just this view.
        messages.success(request, _g("Movement added."))
        return redirect("accounts:detail", pk=current_account.pk)


# ---------------------------------------------------------------------------
# Movement edit / delete — hand-entered rows only
# ---------------------------------------------------------------------------
def _credit_orders(current_account, movement=None):
    """The account's orders, newest first: what a credit taking back a
    sale may be against, so its credit note is numbered after the order.
    Cancelled orders are left out, except the one the row being edited
    is already against, so opening it doesn't silently drop the link."""
    from django.db.models import Q
    from operating.models import Order
    hidden = Q(status="cancelled")
    if movement is not None and movement.order_id:
        hidden &= ~Q(pk=movement.order_id)
    orders = (Order.objects.filter(current_account=current_account).exclude(hidden)
              .select_related("currency")
              .prefetch_related("items__product", "adjustments")
              .order_by("-pk"))
    # Each pick shows enough to tell the orders apart: when, where it
    # stands, what it came to and what was in it.
    picks = []
    for o in orders:
        titles = []
        for item in o.items.all():
            if item.product.title not in titles:
                titles.append(item.product.title)
        picks.append({
            "pk": o.pk,
            "number": o.order_number or o.pk,
            "date": o.order_date,
            "status": o.get_status_display(),
            "total": o.total_value(),
            "currency": (o.currency.symbol or o.currency.code) if o.currency else "$",
            "products": titles[:2],
            "more": len(titles) - 2 if len(titles) > 2 else 0,
        })
    return picks


def _set_credit_order(mv, request, current_account):
    """The order picked on the form, kept only on a row that prints as a
    credit note — on any other row it would say nothing."""
    from operating.models import Order
    order_id = (request.POST.get("order") or "").strip()
    order = (Order.objects.filter(pk=int(order_id), current_account=current_account).first()
             if order_id.isdigit() else None)
    mv.order = order
    if not mv.is_credit_note:
        mv.order = None


def _movement_currency_rule(current_account, movement=None):
    """What the movement form's script needs to hold debt-changing types to
    the account's currency (CurrentAccountMovement.check_currency).

    `debt_currency_id` is the currency those types are fixed to: the
    account's — or, for an existing row that already broke the rule before
    it existed, that row's own, so opening it to fix a typo neither refuses
    to save nor silently turns its lira into dollars.
    """
    debt_currency_id = current_account.default_currency_id
    if (movement is not None
            and movement.movement_type in CurrentAccountMovement.DEBT_TYPES
            and movement.currency_id != current_account.default_currency_id):
        debt_currency_id = movement.currency_id
    from .services_posting import posting_preview
    return {
        "debt_types_json": json.dumps(sorted(CurrentAccountMovement.DEBT_TYPES)),
        "debt_currency_id": debt_currency_id,
        # The entry the row will write, drawn live under the form — see
        # services_posting.posting_preview.
        "posting_preview": posting_preview(),
        "base_currency_code": getattr(settings, "BASE_CURRENCY_CODE", "USD"),
        # Which way each one-directional type goes, so the form can set the
        # direction as the type is picked. An existing row whose direction
        # disagrees keeps its own — see direction_problem.
        "fixed_directions": {
            **{t: "debit" for t in CurrentAccountMovement.DEBIT_ONLY_TYPES},
            **{t: "credit" for t in CurrentAccountMovement.CREDIT_ONLY_TYPES},
        },
        "grandfathered": (
            {"type": movement.movement_type,
             "direction": "debit" if movement.amount >= 0 else "credit"}
            if movement is not None else None
        ),
    }


def _own_movement_or_redirect(request, current_account, mv_pk):
    """Fetch a movement of THIS account and refuse it if a document owns
    it. Enforced server-side, not just by hiding the pencil: a typed or
    bookmarked URL must not be able to edit a row that a payment,
    invoice or order will recompute anyway.

    Returns (movement, None) or (None, redirect_response).
    """
    mv = get_object_or_404(CurrentAccountMovement, pk=mv_pk, current_account=current_account)
    rows = _attach_links([{"mv": mv, "balance_after": Decimal("0")}])
    row = rows[0]
    if row["editable"]:
        return mv, None

    label = row["owner_label"]
    if row["owner_edit_url"]:
        messages.info(request,
                      _g("This row belongs to a %(doc)s — edit it there and the "
                         "statement follows.") % {"doc": label})
        return None, redirect(row["owner_edit_url"])
    messages.warning(request,
                     _g("This row belongs to a %(doc)s and can't be edited "
                        "from the statement.") % {"doc": label})
    return None, redirect("accounts:statement", pk=current_account.pk)


def _balance_as_of(current_account, mv):
    """The account's balance as of one ledger row: everything up to and
    including it, by the same rule the account page and the statement sum
    by. A base-currency figure, like cached_balance.
    """
    return current_account.movements.live().filter(
        Q(date__lt=mv.date) | Q(date=mv.date, id__lte=mv.id)
    ).aggregate(s=Sum("amount_base"))["s"] or Decimal("0.00")


@method_decorator(login_required, name="dispatch")
@method_decorator(login_required, name="dispatch")
class CurrentAccountMovementDetail(View):
    """One ledger row, in full, and the way to correct it.

    The tables print a row across a handful of columns; this is the place
    that answers what it actually is — what it converted at and came to,
    where it sits in the running balance, who entered it, and which
    document, if any, owns it.

    That last one decides what the page offers. A hand-entered row is
    edited here. A row a document posted is not: the document recomputes
    it, so an edit made in place is overwritten the next time the document
    is touched — silently, and only sometimes. Those rows get a link to
    the document instead, which is the same rule _movement_owner already
    enforces for the pencil in the tables and for a typed URL.
    """

    template_name = "accounts/movement_detail.html"

    def get(self, request, pk, mv_pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        mv = get_object_or_404(
            CurrentAccountMovement.objects.select_related(
                "currency", "current_account", "book", "created_by__user"
            ),
            pk=mv_pk, current_account=current_account,
        )

        # Rebuilt rather than passed in, so the figure is right whichever
        # page the user arrived from.
        running = _balance_as_of(current_account, mv)

        row = _attach_links([{"mv": mv, "balance_after": running}])[0]
        return render(request, self.template_name, {
            "current_account": current_account,
            "mv": mv,
            "row": row,
            "balance_after": running,
        })


class CurrentAccountMovementEdit(View):
    """Edit a hand-entered ledger row — an opening balance, an
    adjustment, interest, a discount.

    Amount, direction, date, currency, type and the free text are all
    fair game. Saving re-derives the account balance (CurrentAccountMovement.save)
    and refreshes the legacy AR/AP mirror through the same post_save
    signal that created it.
    """
    template_name = "accounts/movement_form.html"

    def get(self, request, pk, mv_pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        mv, blocked = _own_movement_or_redirect(request, current_account, mv_pk)
        if blocked:
            return blocked
        return render(request, self.template_name, {
            "current_account": current_account,
            "movement": mv,
            # The form asks for a magnitude plus a debit/credit radio;
            # the stored amount carries the sign.
            "abs_amount": abs(mv.amount),
            # The stored type can be one we never offer in the dropdown
            # (an "opening" row, a legacy marker). Add it rather than
            # silently re-typing the row on the first save.
            "movement_type_choices": _movement_choices_including(
                mv.movement_type, current_account, mv),
            "currencies": _currencies(),
            "credit_orders": _credit_orders(current_account, mv),
            **_movement_currency_rule(current_account, mv),
        })

    def post(self, request, pk, mv_pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        mv, blocked = _own_movement_or_redirect(request, current_account, mv_pk)
        if blocked:
            return blocked

        try:
            amount = Decimal(request.POST.get("amount") or "0")
        except Exception:
            messages.error(request, _g("Invalid amount."))
            return redirect("accounts:movement_edit", pk=current_account.pk, mv_pk=mv.pk)
        if amount == 0:
            messages.error(request, _g("Amount cannot be zero."))
            return redirect("accounts:movement_edit", pk=current_account.pk, mv_pk=mv.pk)

        direction = request.POST.get("direction") or "debit"
        movement_type = request.POST.get("movement_type") or mv.movement_type
        # A row that already is one keeps its type; nothing becomes one here.
        if _elsewhere(movement_type) and movement_type != mv.movement_type:
            messages.error(request, _elsewhere(movement_type))
            return redirect("accounts:movement_edit", pk=current_account.pk, mv_pk=mv.pk)
        if (movement_type == "opening" and mv.movement_type != "opening"
                and not _opening_allowed(current_account, mv)):
            messages.error(request, OPENING_ONLY_WHEN_EMPTY)
            return redirect("accounts:movement_edit", pk=current_account.pk, mv_pk=mv.pk)
        problem = CurrentAccountMovement.direction_problem(movement_type, direction, existing=mv)
        if problem:
            messages.error(request, problem)
            return redirect("accounts:movement_edit", pk=current_account.pk, mv_pk=mv.pk)
        problem = CurrentAccountMovement.closing_limit_problem(
            current_account, movement_type, direction, amount,
            get_object_or_404(CurrencyCategory,
                              pk=int(request.POST.get("currency") or mv.currency_id)),
            request.POST.get("date") or mv.date, existing=mv)
        if problem:
            messages.error(request, problem)
            return redirect("accounts:movement_edit", pk=current_account.pk, mv_pk=mv.pk)

        mv.amount = abs(amount) if direction == "debit" else -abs(amount)
        # amount_base is what the balance is summed from, and
        # CurrentAccountMovement.save() only recomputes it when it is falsy —
        # leaving it as-is would save a new amount that never reached
        # the balance.
        mv.amount_base = Decimal("0")
        mv.date = request.POST.get("date") or mv.date
        mv.due_date = request.POST.get("due_date") or None
        currency_id = request.POST.get("currency")
        if currency_id:
            mv.currency_id = int(currency_id)

        # movement_type was read and checked above.
        mv.movement_type = movement_type

        mv.description = request.POST.get("description", "")
        mv.reference = request.POST.get("reference", "")
        _set_credit_order(mv, request, current_account)
        try:
            mv.save()   # recomputes amount_base + the account balance
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("accounts:movement_edit", pk=current_account.pk, mv_pk=mv.pk)

        messages.success(request, _g("Movement updated."))
        return redirect("accounts:statement", pk=current_account.pk)


@method_decorator(login_required, name="dispatch")
class CurrentAccountMovementDelete(View):
    """Delete a hand-entered ledger row. The post_delete signal drops the
    legacy AR/AP mirror and recomputes the balance."""

    def post(self, request, pk, mv_pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        mv, blocked = _own_movement_or_redirect(request, current_account, mv_pk)
        if blocked:
            return blocked
        mv.delete()
        messages.success(request, _g("Movement deleted."))
        return redirect("accounts:statement", pk=current_account.pk)


# ---------------------------------------------------------------------------
# Account transfer (virman) — the document behind a pair of ledger legs
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class CurrentAccountTransferDetail(View):
    """One transfer, in full, and the way to correct it.

    Sits at transfers/<pk>/ with the edit form at transfers/<pk>/edit/,
    the shape every other document here already has — invoices/<pk>/ and
    invoices/<pk>/edit/, movements/<pk>/ and movements/<pk>/edit/. Landing
    here after a save is the point: the statement it used to redirect to
    answers for one of the two accounts and says nothing about what was
    just written to the other.

    Both legs are named, each linking to its own ledger row, because a
    transfer is only ever half-visible from either account's statement.
    """

    template_name = "accounts/transfer_detail.html"

    def get(self, request, pk):
        transfer = get_object_or_404(
            CurrentAccountTransfer.objects.select_related(
                "from_current_account", "to_current_account", "currency", "book", "created_by__user",
                "from_movement", "to_movement",
            ),
            pk=pk,
        )
        def balance_after(current_account, mv):
            # None where unpost() has cleared the row.
            if not mv:
                return None
            balance = _balance_as_of(current_account, mv)
            return {"amount": balance, "label": CurrentAccount.label_for(balance)}

        return render(request, self.template_name, {
            "transfer": transfer,
            # The legs, paired with the account each one lands on, so the
            # template does not have to re-derive which is which.
            # Each carries the balance its row left the account at.
            "legs": [
                (side, current_account, mv, balance_after(current_account, mv))
                for side, current_account, mv in (
                    ("from", transfer.from_current_account, transfer.from_movement),
                    ("to", transfer.to_current_account, transfer.to_movement),
                )
            ],
        })


@method_decorator(login_required, name="dispatch")
class CurrentAccountTransferEdit(View):
    """Correct a posted transfer, from either of the legs it wrote.

    A transfer owns two ledger rows in two different accounts, so neither
    is editable where it sits: moving one leg alone would take a balance
    out of one account without putting it into the other. _movement_owner
    has always said so — but it had nowhere to send the user, because a
    transfer could be made and never looked at again. This is that page.

    Saving hands the whole corrected transfer to repost(), which rewrites
    both legs in place from ONE rate on ONE date — the invariant that makes
    the pair cancel, and the reason neither leg is editable on its own. The
    rows keep their ids, so a link to a leg survives a correction.

    The save and the rewrite run in one transaction, so a rejected edit
    leaves the transfer posted exactly as it was.
    """

    template_name = "accounts/transfer_form.html"

    def _transfer(self, pk):
        return get_object_or_404(
            CurrentAccountTransfer.objects.select_related(
                "from_current_account", "to_current_account", "currency", "book", "created_by__user"
            ),
            pk=pk,
        )

    def _render(self, request, transfer, form=None):
        return render(request, self.template_name, {
            "transfer": transfer,
            "form": form or CurrentAccountTransferForm(instance=transfer, book=transfer.book),
            # Where to go back to. A transfer belongs to two accounts and
            # favours neither, so the source is where the operator most
            # likely came from — the leg that lost the balance.
            "back_current_account": transfer.from_current_account,
            # What the rate row converts INTO. Deliberately
            # settings.BASE_CURRENCY_CODE and not the book's own base, for
            # the reason MakeInTransfer.render_page spells out: the ledger
            # converts against the former, so taking the latter would let
            # the page label and convert against one currency while the
            # rows it writes used another.
            "base_currency": CurrencyCategory.objects.filter(
                code=getattr(settings, "BASE_CURRENCY_CODE", "USD")
            ).first(),
        })

    def get(self, request, pk):
        return self._render(request, self._transfer(pk))

    def post(self, request, pk):
        transfer = self._transfer(pk)
        form = CurrentAccountTransferForm(request.POST, instance=transfer, book=transfer.book)
        if not form.is_valid():
            return self._render(request, transfer, form=form)
        try:
            with transaction.atomic():
                transfer = form.save(commit=False)
                transfer.book = form.cleaned_data.get("book") or transfer.book
                transfer.save()
                transfer.repost(user=request.user)
        except ValidationError as exc:
            # The model guards the same rules the form does; this is the
            # belt to the form's braces rather than a path the UI reaches.
            form.add_error(None, exc.messages)
            return self._render(request, self._transfer(pk), form=form)

        messages.success(request, _g("Transfer updated."))
        return redirect("accounts:transfer_detail", pk=transfer.pk)


@method_decorator(login_required, name="dispatch")
class CurrentAccountTransferUndo(View):
    """Take a transfer back: both legs go, both balances re-derive.

    Deleted rather than reversed with counter-movements — see
    CurrentAccountTransfer.unpost(). The transfer row itself goes too, so an undone
    transfer leaves no document behind claiming to have moved something.
    """

    def post(self, request, pk):
        transfer = get_object_or_404(CurrentAccountTransfer, pk=pk)
        from_pk = transfer.from_current_account_id
        with transaction.atomic():
            transfer.unpost()
            transfer.delete()
        messages.success(request, _g("Transfer undone."))
        return redirect("accounts:statement", pk=from_pk)


# ---------------------------------------------------------------------------
# Delete (soft — flips is_active=False; hard delete only if no movements)
# ---------------------------------------------------------------------------
@method_decorator(login_required, name="dispatch")
class CurrentAccountDelete(View):
    def post(self, request, pk):
        current_account = get_object_or_404(CurrentAccount, pk=pk)
        book_id = current_account.book_id          # read before the row may go
        if current_account.movements.exists():
            current_account.is_active = False
            current_account.save(update_fields=["is_active"])
            messages.info(request, _g("Account %(code)s was deactivated (not deleted because it has movements).") % {"code": current_account.code})
        else:
            code = current_account.code
            current_account.delete()
            messages.success(request, _g("Account %(code)s deleted.") % {"code": code})
        return redirect("accounts:list", book_id=book_id)


# ---------------------------------------------------------------------------
# Combined statement — several of one customer's accounts on one sheet.
# ---------------------------------------------------------------------------
def select_combined_accounts(request):
    """The accounts a combined statement is being asked for, or a refusal.

    Returns (accounts, None) or (None, response). Shared by the printable
    sheet and its Excel — the two are one document in two formats, and a
    rule enforced in only one of them is not a rule. The same shape, and
    the same refusals, as operating.views.select_combined_orders:

      * nothing picked, or nothing that parses as an id;
      * an id that matches no account — footing three accounts onto a
        sheet that names two would put a wrong balance in front of a
        customer;
      * more than one customer, or an account attached to nobody: one
        statement is addressed to one customer, and the accounts are
        named by id in a URL anyone can retype;
      * a book the viewer is not assigned to. This is the rule
        book_guarded applies to a single account's statement, asked here
        per account because a combined sheet may legitimately span books.
    """
    from accounting.services_accounts import member_can_use_book

    ids, seen = [], set()
    for part in (request.GET.get("ids") or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) not in seen:
            seen.add(int(part))
            ids.append(int(part))
    if not ids:
        return None, HttpResponseBadRequest(_g("Pick at least one account."))

    accounts = list(
        CurrentAccount.objects.filter(pk__in=ids)
        .select_related("book", "default_currency", "contact", "company")
        .order_by("book__name", "pk")
    )
    if len(accounts) != len(ids):
        raise Http404("No such account.")

    who = {(a.contact_id, a.company_id) for a in accounts}
    if len(who) > 1 or who == {(None, None)}:
        return None, HttpResponseBadRequest(
            _g("A combined statement covers one customer's accounts."))

    member = getattr(request.user, "member", None)
    for a in accounts:
        if not member_can_use_book(member, a.book):
            raise Http404("No such account.")

    return accounts, None


@method_decorator(login_required, name="dispatch")
class CurrentAccountStatementPrintCombined(View):
    """Several of one customer's accounts as one printable statement.

    It records NOTHING — no document is raised and no ledger row written.
    That is what lets it cross books: an Invoice belongs to exactly one
    book because its money does; this belongs to none, so Ergene's rows
    and Laleli's can be read on one page while the two ledgers they
    belong to are left exactly as they were. Same reasoning as
    OrderPrintCombined, which is the sheet this one sits beside on the
    CRM page.

    Every row names the account it came from, and the header names each
    account's book beside its code. The merged running balance is still
    the point — one position, not two — but a reader reconciling a line
    has to be able to see which ledger it sits in without opening both.
    """
    template_name = "accounts/current_account_statement_print_combined.html"

    def get(self, request):
        from accounting.services_accounts import brand_name_for, combined_statement

        accounts, refusal = select_combined_accounts(request)
        if refusal is not None:
            return refusal

        data = combined_statement(accounts)
        rows = data["rows"]
        # Annotates each row in place with the description and the
        # document behind it — the same text the single-account statement
        # prints, so the two cannot describe one movement differently.
        _attach_links(rows)
        # Each order's lines under its sale, each purchase's under the
        # purchase. Not under a reversal or a cancellation: those are the
        # same goods taken back, and printing them twice would read as
        # two lots.
        for r in rows:
            if r["linked_order"] is not None and r["mv"].movement_type == "order_sale":
                r["lines"] = statement_order_lines(r["linked_order"])
            elif (r["linked_invoice"] is not None and not r["is_cancel_row"]
                  and r["linked_invoice"].type == "purchase"):
                r["lines"] = statement_purchase_lines(r["linked_invoice"])

        primary = accounts[0]
        customer_name = (getattr(primary.crm_link, "name", None)
                         or getattr(primary.crm_link, "company_name", None)
                         or primary.name)
        from erp.download_names import client_filename
        from erp.pdf_render import document_response
        return document_response(request, self.template_name, {
            "accounts": accounts,
            "statement_number": " & ".join(a.code for a in accounts),
            "customer": primary.crm_link or primary,
            "customer_name": customer_name,
            "brand_name": brand_name_for(),
            "rows": rows,
            "closing": data["closing"],
            "currency_symbol": data["currency_symbol"],
            "printed_at": timezone.now(),
        }, client_filename(customer_name, f"statement_{primary.code}.pdf"))
