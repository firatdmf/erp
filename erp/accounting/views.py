from django.conf import settings
from django.shortcuts import get_object_or_404, render, redirect
from django.http import HttpResponse, HttpResponseRedirect

# from django.views.generic import TemplateView
from django.urls import reverse_lazy, reverse
from django.views import View, generic
from django.db import transaction, IntegrityError, DatabaseError, OperationalError

# from operating.models import Product

from .models import *

# from .models import Expense, ExpenseCategory, Income, IncomeCategory
from .forms import *
from django.forms import modelformset_factory
from datetime import datetime
from django.utils.decorators import method_decorator
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.utils.translation import gettext as _g
from django.utils.translation import gettext_lazy as _l
from .templatetags.accounting_tags import format_money, format_rate
from operating.countries import country_line


from django.http import JsonResponse
from django.db.models import Q
from django.db.models import Sum, Count, Window, Case, When, F, Value, DecimalField
from django.db.models import Max, Min
from django.utils.http import urlencode
from erp.periods import month_from_request, month_param, next_month, previous_month, this_month
from django.db.models.functions import Coalesce
from django.utils import timezone
from datetime import timedelta
import decimal
import json

# import yfinance as yf
from decimal import Decimal, ROUND_HALF_UP
from types import SimpleNamespace
import math
import time
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.contrib.contenttypes.models import ContentType

# add functions here


def get_total_base_currency_balance(book_pk):
    # The book's own reporting currency, not the deployment's — two books
    # need not keep their accounts in the same one.
    book = Book.objects.filter(pk=book_pk).first()
    base_currency = book.effective_base_currency if book else get_base_currency()
    total = Decimal("0.00")

    for currency_category in CurrencyCategory.objects.all():
        # sum all accounts of this currency
        cash_accounts = CashAccount.objects.filter(
            book=book_pk,
            currency=currency_category,
        )
        balance = sum(ca.balance for ca in cash_accounts)

        if balance == 0:
            continue

        if currency_category != base_currency:
            from .services import get_exchange_rate

            rate = get_exchange_rate(currency_category.code, base_currency.code)
            if not rate:
                raise ValidationError(
                    {
                        "currency_rate": f"Failed to get rate {currency_category.code} → {base_currency.code}"
                    }
                )
            balance = Decimal(balance)
            rate = Decimal(rate)

            total += (balance * rate).quantize(Decimal("0.01"))
        else:
            balance = Decimal(balance)
            total += balance

    return total


# def get_exchange_rate(self, from_currency, to_currency):
#     ticker = f"{from_currency}{to_currency}=X"
#     data = yf.Ticker(ticker)
#     exchange_rate = data.history(period="1d")["Close"][0]
#     return Decimal(exchange_rate)


@method_decorator(login_required, name="dispatch")
class index(generic.TemplateView):
    template_name = "accounting/index.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Only the books this member works in — the same boundary the
        # ledger pages behind each card enforce. Listing the rest told an
        # unassigned member which other businesses run on this install.
        from .services_accounts import member_books
        books = member_books(getattr(self.request.user, "member", None))
        context["books"] = books
        return context


@method_decorator(login_required, name="dispatch")
class CreateBook(generic.edit.CreateView):
    model = Book
    form_class = BookForm
    template_name = "accounting/create_book.html"

    def get_template_names(self):
        if self.request.headers.get('HX-Request') or self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return ["accounting/partials/book_form.html"]
        return [self.template_name]

    def form_valid(self, form):
        self.object = form.save()
        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'redirect_url': self.get_success_url()
            })
        return super().form_valid(form)

    def form_invalid(self, form):
        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': False,
                'errors': form.errors.as_json()
            }, status=400)
        return super().form_invalid(form)

    # Takes you to the newly created book's detail page
    def get_success_url(self) -> str:
        return reverse_lazy("accounting:book_detail", kwargs={"pk": self.object.pk})


@method_decorator(login_required, name="dispatch")
class BookShares(View):
    """Manage a book's cap table on a page of its own.

    Holdings used to be editable in place in the book header, which was
    convenient and wrong twice over: it overwrote ownership with no
    record of who changed it or why, and it put a legally significant
    number behind a click on a summary. Changes are recorded here, as
    dated rows.
    """

    template_name = "accounting/book_shares.html"

    def get_book(self):
        return get_object_or_404(Book, pk=self.kwargs.get("pk"))

    def rows(self, book):
        pool = book.total_shares or 0
        out = []
        for sb in book.stakeholders.select_related("member__user").order_by("-shares", "pk"):
            out.append({
                "sb": sb,
                "member": sb.member,
                "shares": sb.shares,
                "pct": (
                    (Decimal(sb.shares) / Decimal(pool) * 100).quantize(Decimal("0.01"))
                    if pool else None
                ),
                "issuances": list(
                    sb.issuances.select_related("created_by__user", "capital")
                ),
            })
        return out

    def context(self, book, **extra):
        rows = self.rows(book)
        issued = sum(r["shares"] for r in rows)
        pool = book.total_shares or 0
        context = {
            "book": book,
            "rows": rows,
            "shares_issued": issued,
            "shares_pool": pool,
            "shares_unissued": max(pool - issued, 0),
            "reasons": ShareIssuance.REASONS,
            "today": timezone.now().date().isoformat(),
            # Offered so an issuance can name the money that bought it.
            # Optional: most movements are transfers or corrections and
            # have no contribution behind them at all.
            "capital_entries": (
                EquityCapital.objects.filter(book=book)
                .select_related("currency", "member__user", "cash_account", "warehouse")
                .order_by("-date_invested", "-id")
            ),
        }
        context.update(extra)
        return context

    def get(self, request, pk):
        book = self.get_book()
        return render(request, self.template_name, self.context(book))

    def post(self, request, pk):
        book = self.get_book()
        action = request.POST.get("action")
        if action == "pool":
            return self._set_pool(request, book)
        return self._record_issuance(request, book)

    def _set_pool(self, request, book):
        raw = (request.POST.get("total_shares") or "").replace(",", "").strip()
        try:
            total = int(raw)
        except ValueError:
            return self._fail(request, book, "Enter a whole number of shares.")
        if total < 1:
            return self._fail(request, book, "A book needs at least one share.")

        issued = sum(sb.shares for sb in book.stakeholders.all())
        if total < issued:
            return self._fail(
                request, book,
                "%s shares are already allocated — the pool cannot be smaller."
                % f"{issued:,}",
            )

        book.total_shares = total
        book.save(update_fields=["total_shares"])
        messages.success(request, _g("Share pool set to %s.") % f"{total:,}")
        return redirect("accounting:book_shares", pk=book.pk)

    def _record_issuance(self, request, book):
        sb = StakeholderBook.objects.filter(
            pk=request.POST.get("stakeholder"), book=book
        ).first()
        if sb is None:
            return self._fail(request, book, "Pick a stakeholder.")

        raw = (request.POST.get("shares") or "").replace(",", "").strip()
        try:
            shares = int(raw)
        except ValueError:
            return self._fail(request, book, "Enter a whole number of shares.")
        if shares == 0:
            return self._fail(request, book, "Nothing to record — enter a non-zero number.")

        # Negative rows take shares back, so the floor is the holder's own
        # position: you cannot claw back more than they hold.
        if sb.shares + shares < 0:
            return self._fail(
                request, book,
                "%s holds %s shares — you cannot take back more than that."
                % (sb.member, f"{sb.shares:,}"),
            )
        if shares > 0:
            error = validate_share_allocation(book, sb.shares + shares, exclude_pk=sb.pk)
            if error:
                return self._fail(request, book, error)

        # A contribution from another book would tie this issuance to
        # money that never entered it.
        capital = EquityCapital.objects.filter(
            pk=request.POST.get("capital") or 0, book=book
        ).first()

        ShareIssuance.objects.create(
            stakeholder=sb,
            shares=shares,
            date=request.POST.get("date") or timezone.now().date(),
            reason=request.POST.get("reason") or "capital",
            note=(request.POST.get("note") or "").strip(),
            capital=capital,
            created_by=getattr(request.user, "member", None),
        )
        messages.success(
            request,
            _g("Recorded %(n)s shares for %(who)s.")
            % {"n": f"{shares:+,}", "who": sb.member},
        )
        return redirect("accounting:book_shares", pk=book.pk)

    def _fail(self, request, book, message):
        return render(
            request, self.template_name,
            self.context(book, error=message, form_data=request.POST),
            status=400,
        )


@method_decorator(login_required, name="dispatch")
class AddCashAccount(generic.edit.CreateView):
    """Create a cash account on a book.

    The book comes from the URL rather than a form field, so an account
    can only ever be created onto the book whose page you started from.
    """

    model = CashAccount
    form_class = CashAccountForm
    template_name = "accounting/cash_account_form.html"

    def get_book(self):
        return get_object_or_404(Book, pk=self.kwargs.get("pk"))

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["book"] = self.get_book()
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["book"] = self.get_book()
        return context

    def get_success_url(self):
        return reverse("accounting:book_detail", kwargs={"pk": self.kwargs.get("pk")})


@method_decorator(login_required, name="dispatch")
class EditCashAccount(generic.edit.UpdateView):
    """Edit one of a book's cash accounts.

    Reached from the Cash Accounts card on the book detail page, and
    scoped to that book: an account belongs to exactly one book, so
    /books/3/cash_accounts/9/edit/ must 404 when account 9 lives in
    another book rather than quietly editing it.
    """

    model = CashAccount
    form_class = CashAccountForm
    template_name = "accounting/cash_account_form.html"
    pk_url_kwarg = "account_pk"
    context_object_name = "cash_account"

    def get_queryset(self):
        return CashAccount.objects.filter(
            book=self.kwargs.get("pk")
        ).select_related("book", "currency")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["book"] = self.object.book
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["book"] = self.object.book
        return context

    def get_success_url(self):
        return reverse("accounting:book_detail", kwargs={"pk": self.kwargs.get("pk")})


@method_decorator(login_required, name="dispatch")
class RenameBook(generic.edit.UpdateView):
    """Rename a book in place from its detail page header.

    POST-only and JSON-only — the page swaps the <h1> for an input and
    posts here, so there is no GET form to render and no redirect to
    follow. Uniqueness and length come from the model field, so a
    clashing or empty name comes back as a 400 the header can show
    without leaving the page.
    """

    model = Book
    form_class = BookNameForm
    http_method_names = ["post"]

    def form_valid(self, form):
        self.object = form.save()
        return JsonResponse({"success": True, "name": self.object.name})

    def form_invalid(self, form):
        return JsonResponse(
            {"success": False, "errors": form.errors.get_json_data()}, status=400
        )


class SetBookBrandName(generic.edit.UpdateView):
    """Set the name this book's documents print with.

    Same POST-only, JSON-only shape as RenameBook — the detail page
    edits the value in place. Blank is a legitimate value here (unlike
    `name`): it means "fall back to the brand default", so the response
    returns the EFFECTIVE name for the page to show.
    """

    model = Book
    form_class = BookBrandNameForm
    http_method_names = ["post"]

    def form_valid(self, form):
        self.object = form.save()
        return JsonResponse({
            "success": True,
            "brand_name": self.object.brand_name,
            "effective": self.object.effective_brand_name,
        })

    def form_invalid(self, form):
        return JsonResponse(
            {"success": False, "errors": form.errors.get_json_data()}, status=400
        )


@method_decorator(login_required, name="dispatch")
class SetBookCurrencies(generic.View):
    """Save a book's two currencies from its page (BookCurrenciesForm).

    For whoever manages the book — erp.ownership.is_admin, which a
    branch's Middle manager is — and nobody else: which currency a
    business charges in decides what every new customer owes in.
    """

    def post(self, request, pk):
        from erp.ownership import is_admin
        from .forms import BookCurrenciesForm

        book = get_object_or_404(Book, pk=pk)
        if not is_admin(request.user):
            messages.error(request, _g("Only someone who manages this book can change its currencies."))
            return redirect("accounting:book_detail", pk=book.pk)
        form = BookCurrenciesForm(request.POST, book=book)
        if form.is_valid():
            form.save()
            messages.success(request, _g("Currencies saved."))
        else:
            messages.error(request, _g("The currencies could not be saved: %(error)s")
                           % {"error": "; ".join(e for errs in form.errors.values() for e in errs)})
        return redirect("accounting:book_detail", pk=book.pk)


@method_decorator(login_required, name="dispatch")
class SetBookCountry(generic.View):
    """Save where a book's business is (BookCountryForm). Changed by
    whoever manages the book, as its currencies are."""

    def post(self, request, pk):
        from erp.ownership import is_admin
        from .forms import BookCountryForm

        book = get_object_or_404(Book, pk=pk)
        if not is_admin(request.user):
            messages.error(request, _g("Only someone who manages this book can change its country."))
            return redirect("accounting:book_detail", pk=book.pk)
        form = BookCountryForm(request.POST, instance=book)
        if form.is_valid():
            form.save()
            messages.success(request, _g("Country saved."))
        else:
            messages.error(request, _g("The country could not be saved: %(error)s")
                           % {"error": "; ".join(e for errs in form.errors.values() for e in errs)})
        return redirect("accounting:book_detail", pk=book.pk)


@method_decorator(login_required, name="dispatch")
class SetMyWorkingBook(generic.detail.SingleObjectMixin, generic.View):
    """Make this the book the logged-in member's work is booked into.

    Per member, not per app: several businesses run on one install and
    which one a record belongs to follows the person entering it.

    Only a book the member is actually assigned may be picked — this is
    the same boundary the ledger views enforce, and refusing here keeps a
    stale bookmark from parking somebody in a book they cannot open.

    There is no unsetting it. Work always lands in some book, so a member
    with no pick did not stop booking anywhere — get_default_book simply
    chose the first book they happen to be assigned, which is the same
    silent guess this field exists to replace. The way out of a book is to
    pick another one.
    """

    model = Book
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        book = self.get_object()
        member = getattr(request.user, "member", None)
        if member is None:
            return JsonResponse(
                {"success": False, "error": "No member profile."}, status=400)
        if request.POST.get("clear") == "1":
            return JsonResponse(
                {"success": False,
                 "error": "You must work in a book. Pick another instead."},
                status=400)
        from accounting.services_accounts import member_can_use_book
        if not member_can_use_book(member, book):
            return JsonResponse(
                {"success": False,
                 "error": f"You are not assigned to {book.name}."}, status=403)
        member.default_book = book
        member.save(update_fields=["default_book"])
        # Say so on the page the caller lands on next. Both callers move
        # immediately — the sidebar switcher reloads the page it is on in the
        # book it just picked, the book page reloads itself — so the app's own flash
        # carries this, rather than a second toast the JSON would have to
        # raise on its own.
        messages.success(
            request,
            _g('Working book set to "%(name)s".') % {"name": book.name})
        return JsonResponse({
            "success": True,
            "book": book.pk,
            "name": book.name,
        })


@method_decorator(login_required, name="dispatch")
class WorkingBookRedirect(generic.RedirectView):
    """Send a book-scoped view the member's working book.

    The sidebar is built from erp/nav.py, a module-level list with no
    request behind it, so `{% url it.url %}` can take no arguments. Every
    action moved off the book page needs a book id, so the menu points
    here instead and the book is resolved per request from
    Member.default_book — the same "working book" the book page's own
    toggle sets.

    A member who has not picked one lands on the ledger index rather than
    a 404 or somebody else's book: choosing the book is the step they are
    missing, so send them where that choice is made.
    """
    permanent = False
    target = None

    def get_redirect_url(self, *args, **kwargs):
        member = getattr(self.request.user, "member", None)
        book = getattr(member, "default_book", None)
        if not book:
            return reverse("accounting:index")
        return reverse(self.target, args=[book.pk])


def _sum_in_base(model, book, field):
    """Total `field` across a book's rows, each converted at its own rate.

    These tables carry a currency FK per row, so a plain Sum() adds TRY to
    USD and returns a number that is not money — the same trap
    CurrentAccountMovement.amount_base exists to avoid. Book 2's three capital rows
    are one USD, one EUR and one TRY, so the naive total was wrong by
    whatever the non-USD pair happened to be worth.

    A row whose currency has no published rate is skipped rather than
    guessed at, and the caller shows the equation as unbalanced — which is
    the truthful outcome, since the money really is unaccounted for.
    """
    from .services import get_exchange_rate

    base = get_base_currency()
    total = Decimal("0.00")

    for row in model.objects.filter(book=book).select_related("currency"):
        amount = getattr(row, field) or Decimal("0.00")
        if not amount:
            continue
        if row.currency_id == base.pk:
            total += Decimal(amount)
            continue
        rate = get_exchange_rate(row.currency.code, base.code)
        if not rate:
            continue
        total += (Decimal(amount) * Decimal(rate)).quantize(Decimal("0.01"))

    return total


@method_decorator(login_required, name="dispatch")
class BookDetail(generic.DetailView):
    model = Book
    template_name = "accounting/book_detail.html"
    context_object_name = "book"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        book = self.object
        # Is this the logged-in member's own working book? Drives the
        # header toggle — per member, so it cannot be read off the row.
        member = getattr(self.request.user, "member", None)
        context["is_my_working_book"] = bool(
            member and member.default_book_id == book.pk)
        context["my_working_book"] = getattr(member, "default_book", None)
        # The book's two currencies, explained where they are set.
        from erp.ownership import is_admin
        from .forms import BookCurrenciesForm
        currencies_form = BookCurrenciesForm(book=self.object)
        context["may_set_currencies"] = is_admin(self.request.user)
        if not context["may_set_currencies"]:
            # Shown to everyone, so nobody has to guess what the book
            # charges in; changed only by whoever manages it.
            for field in currencies_form.fields.values():
                field.disabled = True
        context["currencies_form"] = currencies_form
        from .forms import BookCountryForm
        country_form = BookCountryForm(instance=self.object)
        country_form.fields["country"].widget.attrs["class"] = "form-input"
        context["country_form"] = country_form
        context["cash_accounts"] = (
            CashAccount.objects.filter(book=book)
            .select_related("currency")
            # The book's own currency leads; the rest follow by code.
            .order_by(
                Case(When(currency=book.effective_base_currency, then=0), default=1),
                "currency__code", "name",
            )
        )

        # Who owes the book money and who it owes, read off the current account cards
        # rather than the AR/AP mirror tables the block above still holds.
        # Those mirrors are written per-movement by signals_accounts and
        # skip the movement types _mirror_to_legacy has no side for, so the
        # payable table lists ten rows against three hundred real ones.
        # Showing them would contradict the equation directly above, which
        # is built from the netted cached_balance.
        current_account_qs = CurrentAccount.objects.filter(book=book)
        context["top_receivables"] = (
            current_account_qs.filter(cached_balance__gt=0)
            .order_by("-cached_balance")[:10]
        )
        context["top_payables"] = (
            current_account_qs.filter(cached_balance__lt=0)
            .order_by("cached_balance")[:10]
        )
        context["receivable_count"] = current_account_qs.filter(cached_balance__gt=0).count()
        context["payable_count"] = current_account_qs.filter(cached_balance__lt=0).count()

        # Stakeholders, with the stake each one's shares actually buy.
        # Book.total_shares is the pool every holding is measured against
        # ("used to calculate stake of each owner based on their shares"),
        # so an unissued book leaves everyone at 0% rather than dividing
        # by nothing.
        pool = book.total_shares or 0
        context["stakeholders"] = [
            {
                "pk": sb.pk,
                "member": sb.member,
                "shares": sb.shares,
                "pct": (
                    (Decimal(sb.shares) / Decimal(pool) * 100).quantize(Decimal("0.1"))
                    if pool
                    else None
                ),
            }
            for sb in book.stakeholders.select_related("member__user").order_by(
                "-shares", "pk"
            )
        ]
        context["shares_pool"] = pool
        context["shares_issued"] = sum(sb.shares for sb in book.stakeholders.all())

        context.update(self._accounting_equation(book))

        # Amounts parked in Suspense until somebody says what they were —
        # shown here so they are seen, not only on the balance sheet report.
        from .services_ledger import suspense_report
        context["suspense"] = suspense_report(book)

        return context

    # ------------------------------------------------------------------
    @staticmethod
    def _accounting_equation(book):
        """Assets = Liabilities + Equity, read from the general ledger.

        This card used to build its own equation from the working records:
        cash boxes, customer balances and shelf value on one side, and on
        the other only the capital, revenue, expense and dividend figures
        typed in on the equity screens. Nothing a sale, a cost or an
        opening balance posted ever reached that equity, so the card showed
        Ergene 1.4M out of balance while its ledger balanced to the cent.

        It now shows the ledger — the same trial balance the balance-sheet
        report and audit_ledger read — which balances whenever every entry
        did. What the old card was really after, whether the books match
        the cash boxes, customer accounts and shelves, is answered by the
        control-account checks shown under it (services_ledger.reconcile).
        """
        from .services_ledger import balance_sheet, cash_by_currency, reconcile

        sheet = balance_sheet(book)
        groups = sheet["groups"]

        def lines(kind):
            return [{"label": f"{row['name']} ({row['code']})",
                     "code": row["code"],
                     "amount": row["balance"]}
                    for row in groups[kind] if row["balance"]]

        # Equity the way it is said aloud: what the owners put in, plus
        # what was earned, less what it cost, less what they took out. It
        # used to end in one line, "This period's result", which is revenue
        # less expenses already netted — a figure nobody could check
        # against anything on the page. Dividends (3300) goes last, after
        # the trading figures, because that is where it comes in the sum.
        DIVIDENDS = "3300"
        capital = [l for l in lines("equity") if l["code"] != DIVIDENDS]
        dividends = [l for l in lines("equity") if l["code"] == DIVIDENDS]
        equity_lines = list(capital)
        if sheet["revenue"] or groups["revenue"]:
            equity_lines.append({"label": _g("Revenue"), "amount": sheet["revenue"],
                                 "sign": "+", "parts": lines("revenue")})
        if sheet["expenses"] or groups["expense"]:
            equity_lines.append({"label": _g("Expenses"), "amount": -sheet["expenses"],
                                 "sign": "−",
                                 "parts": [dict(l, amount=-l["amount"]) for l in lines("expense")]})
        for l in dividends:
            equity_lines.append(dict(l, sign="−"))
        # `amount` stays signed so the lines add up to the total; `shown`
        # is what is printed beside a "−", where a second minus sign would
        # read as a double negative.
        for l in equity_lines:
            l["shown"] = abs(l["amount"]) if l.get("sign") == "−" else l["amount"]
            for part in l.get("parts") or []:
                part["shown"] = abs(part["amount"]) if l.get("sign") == "−" else part["amount"]

        # Cash and Bank is one figure in base currency; what is actually in
        # the tills is so many dollars, so many euros, so many lira. Listed
        # under it, each with what the ledger carries it at.
        asset_lines = lines("asset")
        for l in asset_lines:
            if l["code"] == "1000":
                l["parts"] = [{"native": c["native"], "currency": c["currency"],
                               "amount": c["base"]}
                              for c in cash_by_currency(book)]

        checks = reconcile(book)["rows"]
        return {
            "eq_assets_lines": asset_lines,
            "eq_liabilities_lines": lines("liability"),
            "eq_equity_lines": equity_lines,
            "eq_assets": sheet["assets"],
            "eq_liabilities": sheet["liabilities"],
            "eq_equity": sheet["equity"],
            "eq_right_side": sheet["liabilities_plus_equity"],
            "eq_imbalance": sheet["difference"],
            "eq_balanced": sheet["balanced"],
            "eq_checks": checks,
            "eq_checks_ok": all(c["reconciled"] for c in checks),
        }

    def get_object(self):
        # Get the primary key from the URL
        pk = self.kwargs.get("pk")
        # Retrieve the Book object

        return get_object_or_404(Book, pk=pk)

    # def get_exchange_rate(self, from_currency, to_currency):
    #     ticker = f"{from_currency}{to_currency}=X"
    #     data = yf.Ticker(ticker)
    #     exchange_rate = data.history(period="1d")["Close"][0]
    #     return Decimal(exchange_rate)

    # def get_monthly_revenue_in_usd(self, start_date, end_date):
    #     book = self.get_object()
    #     revenues = EquityRevenue.objects.filter(
    #         book=book, date__gte=start_date, date__lt=end_date
    #     )
    #     total_revenue_usd = 0
    #     for revenue in revenues:
    #         if revenue.currency.code == "USD":
    #             amount_in_usd = revenue.amount
    #         else:
    #             exchange_rate = self.get_exchange_rate(revenue.currency.code, "USD")
    #             amount_in_usd = revenue.amount * exchange_rate
    #         total_revenue_usd += amount_in_usd
    #     return round(total_revenue_usd, 2)

    # def get_revenue_for_previous_months(self):
    #     now = timezone.now()
    #     first_day_of_current_month = datetime(now.year, now.month, 1)
    #     first_day_of_last_month = first_day_of_current_month - timedelta(days=1)
    #     first_day_of_last_month = datetime(
    #         first_day_of_last_month.year, first_day_of_last_month.month, 1
    #     )
    #     first_day_of_two_months_ago = first_day_of_last_month - timedelta(days=1)
    #     first_day_of_two_months_ago = datetime(
    #         first_day_of_two_months_ago.year, first_day_of_two_months_ago.month, 1
    #     )

    #     revenue_last_month = self.get_monthly_revenue_in_usd(
    #         first_day_of_last_month, first_day_of_current_month
    #     )
    #     revenue_two_months_ago = self.get_monthly_revenue_in_usd(
    #         first_day_of_two_months_ago, first_day_of_last_month
    #     )

    #     return revenue_two_months_ago, revenue_last_month

    # def calculate_growth_rate(self):
    #     revenue_two_months_ago, revenue_last_month = (
    #         self.get_revenue_for_previous_months()
    #     )
    #     if revenue_last_month == 0:
    #         return 0  # Avoid division by zero
    #     growth_rate = (
    #         (revenue_last_month - revenue_two_months_ago) / revenue_last_month
    #     ) * 100
    #     return round(growth_rate, 2)

    # def get_monthly_expenses_in_usd(self):
    #     book = self.get_object()
    #     # Get the first day of the current month
    #     now = timezone.now()
    #     first_day_of_month = datetime(now.year, now.month, 1)

    #     # Fetch all expenses from the beginning of the month until now
    #     expenses = EquityExpense.objects.filter(book=book, date__gte=first_day_of_month)

    #     total_expense_usd = 0
    #     for expense in expenses:
    #         if expense.currency.code == "USD":
    #             amount_in_usd = expense.amount
    #         else:
    #             exchange_rate = self.get_exchange_rate(expense.currency.code, "USD")
    #             amount_in_usd = expense.amount * exchange_rate
    #         total_expense_usd += amount_in_usd

    #     return round(total_expense_usd, 2)

    # def get_context_data(self, **kwargs):
    #     start_time = time.time()
    #     context = super().get_context_data(**kwargs)
    #     book = self.get_object()
    #     # ----------------------------
    #     # Below is for the total balance in cash accounts
    #     balance_usd = Decimal(
    #         CashAccount.objects.filter(book=book, currency=1).aggregate(Sum("balance"))[
    #             "balance__sum"
    #         ]
    #         or 0
    #     )
    #     balance_eur = Decimal(
    #         CashAccount.objects.filter(book=book, currency=2).aggregate(Sum("balance"))[
    #             "balance__sum"
    #         ]
    #         or 0
    #     )
    #     balance_try = Decimal(
    #         CashAccount.objects.filter(book=book, currency=3).aggregate(Sum("balance"))[
    #             "balance__sum"
    #         ]
    #         or 0
    #     )
    #     eur_to_usd = self.get_exchange_rate("EUR", "USD")
    #     try_to_usd = self.get_exchange_rate("TRY", "USD")

    #     balance_eur_in_usd = Decimal(balance_eur) * Decimal(eur_to_usd)
    #     balance_try_in_usd = Decimal(balance_try) * Decimal(try_to_usd)

    #     balance = (
    #         Decimal(balance_usd)
    #         + Decimal(balance_eur_in_usd)
    #         + Decimal(balance_try_in_usd)
    #     )
    #     balance = round(balance, 2)

    #     context["balance"] = balance

    #     print(
    #         f"this is how long the balance equation takes: {(time.time() - start_time)}"
    #     )

    #     # ----------------------------
    #     now = timezone.now()
    #     first_day_of_month = datetime(now.year, now.month, 1)
    #     day_of_today = datetime(now.year, now.month, now.day)
    #     context["revenue"] = self.get_monthly_revenue_in_usd(
    #         first_day_of_month, day_of_today
    #     )
    #     context["expense"] = self.get_monthly_expenses_in_usd()
    #     context["burn"] = context["revenue"] - context["expense"]
    #     # Below is number of months you can survive, rounds it down to 2 decimals
    #     avg_burn = -1000
    #     context["runway"] = round((context["balance"] / abs(avg_burn)), 1)
    #     context["growth_rate"] = self.calculate_growth_rate()
    #     context["default_alive"] = ""
    #     book = self.get_object()
    #     stakeholders = StakeholderBook.objects.filter(book_id=book.pk)
    #     context["Stakeholders"] = stakeholders
    #     print(f"this is how long the execution takes: {(time.time() - start_time)}")
    #     return context


@method_decorator(login_required, name="dispatch")
class AddStakeholderBook(generic.edit.CreateView):
    model = StakeholderBook
    form_class = StakeholderBookForm
    template_name = "accounting/add_stakeholderbook.html"

    # below preselected the book field of the capital model
    def get_initial(self):
        # Get the book by primary key from the URL
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        # Set the initial value of the book field to the book retrieved
        return {"book": book}

    def get_success_url(self) -> str:
        return reverse_lazy(
            "accounting:book_detail", kwargs={"pk": self.kwargs.get("pk")}
        )


# ------------------------------------------------------------------------------------------------
# equity functions:
@transaction.atomic
def handle_equity_transaction(
    book, amount, currency, equity_instance, equity_pk, cash_account
):
    import time

    # 1 Add Transaction
    # 2 Adjust Asset Cash
    # 3 adjust cashaccount balance
    start_time = time.time()
    is_amount_positive = True
    # 1
    cash_account = CashAccount.objects.get(pk=cash_account.pk)
    if isinstance(equity_instance, (EquityCapital, EquityRevenue)):
        cash_account.balance += amount
        is_amount_positive = True
    elif isinstance(equity_instance, (EquityExpense, EquityDivident)):
        cash_account.balance -= amount
        is_amount_positive = False
    else:
        raise ValidationError({"cash_account": "cash_account balance failed to update"})
    cash_account.save(update_fields=["balance"])

    print("the time it took:", "--- %s seconds ---" % (time.time() - start_time))

    # # 2
    # asset_cash, created = AssetCash.objects.get_or_create(book=book, currency=currency)
    # if created:
    #     asset_cash.balance = 0
    # asset_cash.balance += amount
    # asset_cash.save(update_fields=["balance"])

    # 3
    content_type = ContentType.objects.get_for_model(equity_instance)
    cash_transaction_entry = CashTransactionEntry.objects.create(
        book=book,
        content_type=content_type,
        content_pk=equity_pk,
        amount=amount,
        is_amount_positive=is_amount_positive,
        currency=currency,
        cash_account=cash_account,
    )
    print("the time2 it took:", "--- %s seconds ---" % (time.time() - start_time))
    print("all done")
    return True


def handle_expense_on_account(book, expense, member=None):
    """Post the credit for an expense somebody else settled.

    The cash path (handle_equity_transaction) credits a cash account and
    writes a CashTransactionEntry. There is nothing to credit here: the
    money left somebody's own pocket, not the book's. What the book gained
    is a debt to them, so the credit goes to their current account and the
    cash ledger is left alone — which is the whole point, since a cash
    entry would report money leaving an account it never sat in.

    Typed `adjustment` rather than `collection`, deliberately. A collection
    means money came in, and signals_accounts mirrors one into a Payment
    row that then shows in the tahsilat list; nothing was collected here,
    so nothing should appear there. `adjustment` is mirrored to no Payment
    at all.

    The movement points back at the expense through the generic source FK,
    so the two halves are one document rather than two rows that happen to
    agree — and so CurrentAccountMovement.entered_rate can ask the expense what rate
    it was recorded at, via EquityExpense.ledger_exchange_rate.
    """
    return _post_paid_by_account(
        book, expense, member,
        expense.description
        or (expense.category.name if expense.category else "")
        or "Expense paid on the book's behalf",
    )


def _post_paid_by_account(book, source, member, description):
    """The current account movement for an equity row somebody else paid.

    Shared by expenses and dividends: either way the money left their
    pocket rather than a kasa of the book's, and what changes is what the
    book and they owe each other. The ledger reads the contra off the
    source's model (services_posting.CASH_CONTRA_BY_SOURCE), so the same
    `adjustment` lands on 5100 for an expense and 3300 for a dividend.
    """
    content_type = ContentType.objects.get_for_model(source.__class__)
    terms = dict(
        current_account=source.paid_by_current_account,
        book=book,
        date=source.date,
        # Negative: in the book's favour no longer. Same sign convention the
        # current account detail page reads, where a negative balance is a
        # payable.
        amount=-abs(source.amount),
        currency=source.currency,
        description=description[:300],
    )
    # An edit that keeps the same account changes the row in place
    # (unpost_* with keep_account_movement): on an inter-company account
    # the other book's payment stands on its mirror and keeps its number.
    movement = CurrentAccountMovement.objects.filter(
        source_type=content_type, source_id=source.pk).first()
    if movement is not None and movement.current_account_id == source.paid_by_current_account_id:
        for field, value in terms.items():
            setattr(movement, field, value)
        # Derived again from the new amount and rate on save.
        movement.amount_base = Decimal("0.00")
        movement.save()
        return movement
    if movement is not None:
        movement.delete()
    return CurrentAccountMovement.objects.create(
        movement_type="adjustment", source_type=content_type, source_id=source.pk,
        created_by=member, **terms,
    )


def _drop_paid_by_account(source):
    """The current account movement an equity row somebody else paid left
    behind — when an edit moved it to a cash account."""
    CurrentAccountMovement.objects.filter(
        source_type=ContentType.objects.get_for_model(source.__class__), source_id=source.pk,
    ).delete()


def post_expense(book, expense, member=None):
    """Apply an expense's effect on the ledger, whichever funded it.

    One definition, so creating and editing cannot drift: an edit unposts
    and re-posts through this same pair rather than working out the
    difference between two states. Reversing and re-applying is more work
    for the database and far less work to be sure of — a diff has to be
    right about every field that moved, while this only has to be right
    about one entry at a time.
    """
    if expense.cash_account_id:
        _drop_paid_by_account(expense)
        return handle_equity_transaction(
            book, expense.amount, expense.currency,
            expense, expense.pk, expense.cash_account,
        )
    return handle_expense_on_account(book, expense, member)


def unpost_expense(expense, keep_account_movement=False):
    """Undo what post_expense did, reading the funding off the row given.

    Call it with the expense AS STORED, not as edited: it is the old cash
    account that has to be given the money back, and the old movement that
    has to go. An edit keeps the movement (keep_account_movement) for
    post_expense to change in place or drop.
    """
    content_type = ContentType.objects.get_for_model(EquityExpense)
    if expense.cash_account_id:
        # F() rather than read-modify-write: two people editing two
        # expenses out of one account must not overwrite each other's
        # balance. Giving money back cannot go negative, so nothing here
        # needs the validation CashAccount.save() would run.
        _reverse_cash_rows(expense)
    elif not keep_account_movement:
        # post_delete recomputes the account's balance — see
        # signals_accounts.recompute_after_delete.
        CurrentAccountMovement.objects.filter(
            source_type=content_type, source_id=expense.pk
        ).delete()


# -------


@method_decorator(login_required, name="dispatch")
class AddEquityCapital(generic.edit.CreateView):
    model = EquityCapital
    form_class = EquityCapitalForm
    template_name = "accounting/add_equity_capital.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        book = Book.objects.filter(pk=self.kwargs.get("pk")).first()
        context["base_currency"] = fx_context_json(book)
        from .services_shares import share_note
        context["share_note"] = share_note(book) if book else ""
        return context

    def get_template_names(self):
        if self.request.headers.get('HX-Request') or self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return ["accounting/partials/capital_form.html"]
        return [self.template_name]

    # # This sends to the form data the book we are in. We need this so we can show the cash accounts only associated with this book.
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        kwargs["book"] = book
        return kwargs

    # below pre-selects the book field of the capital model in the form
    # below is available in CreateView and UpdateViews
    # Usage: It returns a dictionary where the keys are the form field names and the values are the initial data for those fields.
    def get_initial(self):
        # Get the book by primary key from the URL
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        return {
            "book": book,
        }

    # revert back all db changes if any errors while in form_valid
    @transaction.atomic
    def form_valid(self, form):

        # get the book pk from the url:
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)

        # get the capital amount from form post data
        amount = form.cleaned_data.get("amount")
        cash_account = form.cleaned_data.get("cash_account")
        in_goods = form.cleaned_data.get("paid_in") == EquityCapital.PAID_IN_GOODS
        if not cash_account and not in_goods:
            form.add_error("cash_account", "Please select a valid cash account.")
            return self.form_invalid(form)

        # Set the currency to the deposited_cash_account's currency; goods
        # are valued in the book's own.
        currency = book.effective_base_currency if in_goods else cash_account.currency

        # The contributor must be a stakeholder of this book. Their holding
        # is not touched here: in a book with a share price the
        # contribution's shares are issued as a ShareIssuance of their own
        # once it is posted (services_shares), and a bare += here would be
        # wiped by the next recompute anyway.
        member = form.cleaned_data["member"]
        if not StakeholderBook.objects.filter(member=member, book=book).exists():
            form.add_error("member", "Couldn't fetch the member properly")
            return self.form_invalid(form)

        # get the new created object (EquityCapital)
        # form.save(commit=False) creates a model instance before saving it to the database
        self.object = form.save(commit=False)
        self.object.currency = currency
        # now save to the database
        self.object.save()
        equity_pk = self.object.pk
        equity_instance = self.object
        if in_goods:
            # No cash moves. The goods are already on the shelf; what is
            # recorded is that they are the owner's capital.
            from .services_posting import post_capital_in_goods
            post_capital_in_goods(self.object)
        else:
            result = handle_equity_transaction(
                book, amount, currency, equity_instance, equity_pk, cash_account
            )
            if result is not True:
                form.add_error(None, "Form error: in handle_equity_transaction function")
                return self.form_invalid(form)

        from .services_shares import sync_capital_shares
        issue = sync_capital_shares(self.object, by=getattr(self.request.user, "member", None))
        if issue is not None:
            messages.success(self.request, _g("Issued %(n)s shares to %(who)s.")
                             % {"n": f"{issue.shares:,}", "who": issue.stakeholder.member})

        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'message': 'Capital added successfully!',
                'redirect_url': self.get_success_url()
            })

        # This method saves the form instance to the database and then redirects the user to a success URL.
        return super().form_valid(form)

    def get_success_url(self) -> str:
        return reverse(
            "accounting:book_detail", kwargs={"pk": self.kwargs.get("pk")}
        )

    # what happens when form validation fails
    def form_invalid(self, form):
        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': False,
                'errors': form.errors.as_json()
            }, status=400)
            
        # Optionally log errors here
        for field in form:
            for error in field.errors:
                print(f"Error in field {field.name}: {error}")
        for error in form.non_field_errors():
            print(f"Form error: {error}")
        return super().form_invalid(form)


@method_decorator(login_required, name="dispatch")
class AddEquityRevenue(generic.edit.CreateView):
    model = EquityRevenue
    form_class = EquityRevenueForm
    template_name = "accounting/add_equity_revenue.html"

    def get_template_names(self):
        if self.request.headers.get('HX-Request') or self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return ["accounting/partials/revenue_form.html"]
        return [self.template_name]

    # below gets the book value from the url and puts it into keyword arguments (it is important because in the forms.py file we use it to filter possible cash accounts for that book)
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        kwargs["book"] = book
        return kwargs

    # below preselected the book field of the capital model (independent of the above function)
    def get_initial(self):
        # Get the book by primary key from the URL
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        # Set the initial value of the book field to the book retrieved
        return {
            "book": book,
        }

    # revert back all db changes if any errors while in form_valid
    @transaction.atomic
    def form_valid(self, form):

        # get the book pk from the url:
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        # revenue amount
        amount = form.cleaned_data.get("amount")

        # Get the selected cash account from the form
        cash_account = form.cleaned_data.get("cash_account")
        if not cash_account:
            form.add_error("cash_account", "Please select a valid cash account.")
            return self.form_invalid(form)
        # Set the currency to the deposited_cash_account's currency
        currency = cash_account.currency
        self.object = form.save(commit=False)
        self.object.currency = currency
        self.object.save()
        equity_pk = self.object.pk
        equity_instance = self.object
        result = handle_equity_transaction(
            book, amount, currency, equity_instance, equity_pk, cash_account
        )
        if result is not True:
            form.add_error(None, "Form error: in handle_equity_transaction function")
            return self.form_invalid(form)

        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'message': 'Revenue added successfully!',
                'redirect_url': self.get_success_url()
            })

        # This method saves the form instance to the database and then redirects the user to a success URL.
        return super().form_valid(form)

    def get_success_url(self) -> str:
        return reverse(
            "accounting:book_detail", kwargs={"pk": self.kwargs.get("pk")}
        )

    # what happens when form validation fails
    def form_invalid(self, form):
        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': False,
                'errors': form.errors.as_json()
            }, status=400)

        # Optionally log errors here
        for field in form:
            for error in field.errors:
                print(f"Error in field {field.name}: {error}")
        for error in form.non_field_errors():
            print(f"Form error: {error}")
        return super().form_invalid(form)


class CashOverdrawn(Exception):
    """Undoing an entry would take a cash account below zero.

    Raised inside the atomic block so everything already done in it rolls
    back, and caught outside it so the answer reaches the person rather
    than a 500.
    """

    def __init__(self, account):
        super().__init__(account.name)
        self.account = account


def _overdrawn_message(exc):
    return _g(
        "%(account)s does not hold enough for this — the money has already "
        "left it."
    ) % {"account": exc.account.label}


def assert_not_overdrawn(*cash_account_ids):
    for account in CashAccount.objects.filter(pk__in=set(cash_account_ids)):
        if account.balance < 0:
            raise CashOverdrawn(account)


def _delete_cash_rows(obj):
    # Deleting a revenue's or a capital deposit's row takes its journal
    # entry with it — see signals_ledger.unpost_cash_entry_from_ledger.
    CashTransactionEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(obj), content_pk=obj.pk,
    ).delete()


def _reverse_cash_rows(obj):
    """Take back what obj's cash rows moved, then delete the rows.

    Read off the rows, not off obj.amount: the rows are what actually
    moved the balance. An entry whose posting never landed has no row, and
    reversing its typed amount anyway handed the drawer money that had
    never left it.
    """
    rows = CashTransactionEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(obj), content_pk=obj.pk,
    )
    for row in rows:
        CashAccount.objects.filter(pk=row.cash_account_id).update(
            balance=F("balance") + (-row.amount if row.is_amount_positive else row.amount)
        )
    _delete_cash_rows(obj)


def unpost_cash_inflow(obj):
    """Undo what handle_equity_transaction did for a revenue or a deposit.

    Call it with the row AS STORED: it is the old cash account that gives
    the money back and the old cash row that goes. It does not check the
    balance, because on an edit the money usually comes straight back in
    and only the end state matters — the caller runs assert_not_overdrawn
    once everything is done.
    """
    _reverse_cash_rows(obj)


def post_cash_inflow(book, obj):
    obj.currency = obj.cash_account.currency
    obj.save()
    handle_equity_transaction(
        book, obj.amount, obj.currency, obj, obj.pk, obj.cash_account,
    )


def unpost_cash_outflow(obj, keep_account_movement=False):
    """Undo what post_cash_outflow did for a dividend: give the cash back,
    or take back the movement on whoever paid it — kept on an edit, for
    post_cash_outflow to change in place or drop."""
    if obj.paid_by_current_account_id:
        if keep_account_movement:
            return
        # post_delete recomputes the account's balance and drops the
        # journal entry — see signals_accounts.recompute_after_delete.
        CurrentAccountMovement.objects.filter(
            source_type=ContentType.objects.get_for_model(obj), source_id=obj.pk,
        ).delete()
        return
    _reverse_cash_rows(obj)


def post_cash_outflow(book, obj, member=None):
    if obj.paid_by_current_account_id:
        obj.currency = obj.paid_by_current_account.default_currency
        obj.save()
        _post_paid_by_account(
            book, obj, member,
            obj.description or (
                f"Paid to {obj.member} for the book" if obj.member_id
                else "Paid to an owner for the book"
            ),
        )
        return
    obj.currency = obj.cash_account.currency
    obj.save()
    _drop_paid_by_account(obj)
    try:
        handle_equity_transaction(
            book, obj.amount, obj.currency, obj, obj.pk, obj.cash_account,
        )
    except ValidationError:
        # CashAccount.save refuses a negative balance; say which account
        # in the same words every other refusal here uses.
        raise CashOverdrawn(obj.cash_account)


def _legs(obj):
    """(account, amount, into it?) for each side of a two-account move.

    A currency exchange has an amount per side; a transfer within one
    currency moves the same amount out of one and into the other.
    """
    if isinstance(obj, CurrencyExchange):
        return ((obj.from_cash_account, obj.from_amount, False),
                (obj.to_cash_account, obj.to_amount, True))
    return ((obj.from_cash_account, obj.amount, False),
            (obj.to_cash_account, obj.amount, True))


def unpost_two_legs(obj):
    """Undo an exchange or a transfer: both balances and both rows.

    Neither posts a journal entry — see CASH_CONTRA_BY_SOURCE — so the
    balances and the two cash rows are all there is to reverse.
    """
    for account, amount, into in _legs(obj):
        CashAccount.objects.filter(pk=account.pk).update(
            balance=F("balance") + (-amount if into else amount)
        )
    _delete_cash_rows(obj)


def post_two_legs(book, obj):
    """The same two moves and two rows MakeCurrencyExchange and
    MakeInTransfer write."""
    obj.save()
    content_type = ContentType.objects.get_for_model(obj)
    for account, amount, into in _legs(obj):
        CashAccount.objects.filter(pk=account.pk).update(
            balance=F("balance") + (amount if into else -amount)
        )
        CashTransactionEntry.objects.create(
            book=book, content_type=content_type, content_pk=obj.pk,
            amount=amount, is_amount_positive=into,
            currency=account.currency, cash_account=account,
        )


class CashSourcePage:
    """What every cash source's view and edit pages share.

    Revenue, capital deposits and currency exchanges each had an add form
    and nothing after it: an entry made by mistake could be neither
    corrected nor removed. One page each for viewing, editing and deleting,
    with only what differs — the fields shown, how it posts — left to the
    subclasses below.

    `kind` names the URLs: equity_<kind>_detail, edit_equity_<kind>,
    delete_equity_<kind>. `add_url_name` is the form that records another
    one, which those names are too irregular to derive.
    """

    pk_url_kwarg = "source_pk"
    context_object_name = "source"
    kind = ""
    label = ""
    delete_confirm = ""
    add_url_name = ""

    def get_book(self):
        return get_object_or_404(Book, pk=self.kwargs.get("pk"))

    def get_queryset(self):
        # Reached through the wrong book's URL, an entry is a 404, not
        # somebody else's row.
        return self.model.objects.filter(book_id=self.kwargs.get("pk"))

    def source_url(self, name):
        return reverse(name, kwargs={
            "pk": self.kwargs.get("pk"), "source_pk": self.object.pk,
        })

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["book"] = self.get_book()
        context["label"] = self.label
        context["detail_url"] = self.source_url(f"accounting:equity_{self.kind}_detail")
        context["edit_url"] = self.source_url(f"accounting:edit_equity_{self.kind}")
        context["delete_url"] = self.source_url(f"accounting:delete_equity_{self.kind}")
        context["delete_confirm"] = self.delete_confirm
        # A save lands on the entry, and the next thing wanted is usually
        # another entry of the same kind.
        context["add_url"] = reverse(
            self.add_url_name, kwargs={"pk": self.kwargs.get("pk")}
        ) if self.add_url_name else ""
        return context


class CashSourceDetail(CashSourcePage, generic.DetailView):
    template_name = "accounting/cash_source_detail.html"

    def title(self, obj):
        return f"{obj.currency.symbol}{format_money(obj.amount)} {obj.currency.code}"

    def facts(self, obj):
        """[(label, value, link or None)] for the entry's card."""
        raise NotImplementedError

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        obj = self.object
        context["title"] = self.title(obj)
        context["facts"] = self.facts(obj)
        context["description"] = (
            getattr(obj, "description", "") or getattr(obj, "note", "") or ""
        )
        context["cash_entries"] = list(
            CashTransactionEntry.objects
            .filter(content_type=ContentType.objects.get_for_model(obj),
                    content_pk=obj.pk)
            .select_related("currency", "cash_account", "cash_account__currency")
            .order_by("is_amount_positive", "pk")
        )
        return context

    def conversion_fact(self, obj):
        """The rate the posted row converted at, read off that row.

        Never recomputed here, for the reason EquityExpenseDetail.conversion
        gives. None when the entry is in the book's own currency.
        """
        base = obj.book.effective_base_currency
        entry = (
            CashTransactionEntry.objects
            .filter(content_type=ContentType.objects.get_for_model(obj),
                    content_pk=obj.pk)
            .first()
        )
        if obj.currency_id == base.pk or not entry or not entry.exchange_rate:
            return None
        return (
            _g("Exchange rate"),
            f"{format_rate(entry.exchange_rate)} = "
            f"{base.symbol}{format_money(entry.amount_in_base_currency)}",
            None,
        )


class CashSourceEdit(CashSourcePage, generic.edit.UpdateView):
    """Correct an entry: unpost the stored row, post the edited one.

    A reversal and a fresh posting, the way EditEquityExpense does it, so a
    change of account, amount or date cannot leave a stale cash row or
    journal entry behind.
    """

    template_name = "accounting/edit_cash_source.html"
    date_field = "date"

    def unpost_entry(self, stored):
        raise NotImplementedError

    def post_entry(self, book, obj):
        raise NotImplementedError

    def accounts(self, obj):
        """Every cash account the entry moves — each is checked afterwards."""
        raise NotImplementedError

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["book"] = self.get_book()
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["base_currency"] = fx_context_json(context["book"])
        context["date_field"] = self.date_field
        context["has_rate"] = "exchange_rate" in context["form"].fields
        return context

    def form_valid(self, form):
        book = self.get_book()
        try:
            with transaction.atomic():
                # Read from the database, not self.object: form validation
                # has already written the edited values onto the instance.
                stored = self.model.objects.get(pk=self.object.pk)
                self.editing = True
                self.unpost_entry(stored)
                self.object = form.save(commit=False)
                # The book comes from the URL, whatever the hidden field said.
                self.object.book = book
                self.post_entry(book, self.object)
                assert_not_overdrawn(*self.accounts(stored), *self.accounts(self.object))
        except CashOverdrawn as exc:
            form.add_error(None, _overdrawn_message(exc))
            return self.form_invalid(form)
        messages.success(self.request, _g("%(label)s updated.") % {"label": self.label})
        return HttpResponseRedirect(self.source_url(f"accounting:equity_{self.kind}_detail"))


class CashSourceDelete(View):
    """Remove an entry that should never have been recorded.

    POST only, like DeleteEquityExpense: a link a crawler or a prefetch can
    follow must not be able to unwind a ledger entry.
    """

    model = None
    kind = ""
    label = ""

    def unpost_entry(self, obj):
        raise NotImplementedError

    def accounts(self, obj):
        raise NotImplementedError

    def post(self, request, pk, source_pk):
        obj = get_object_or_404(self.model, pk=source_pk, book_id=pk)
        try:
            with transaction.atomic():
                self.unpost_entry(obj)
                assert_not_overdrawn(*self.accounts(obj))
                obj.delete()
        except CashOverdrawn as exc:
            messages.error(request, _overdrawn_message(exc))
            return HttpResponseRedirect(reverse(
                f"accounting:equity_{self.kind}_detail",
                kwargs={"pk": pk, "source_pk": source_pk},
            ))
        messages.success(request, _g("%(label)s deleted.") % {"label": self.label})
        return HttpResponseRedirect(
            reverse("accounting:cash_transaction_entry_list", kwargs={"pk": pk})
        )


# --- Revenue ---------------------------------------------------------------

class CashInflowSource:
    """Revenue and capital: money into one cash account, posted the same way."""

    def unpost_entry(self, obj):
        unpost_cash_inflow(obj)

    def post_entry(self, book, obj):
        post_cash_inflow(book, obj)

    def accounts(self, obj):
        return [obj.cash_account_id]


class RevenueSource(CashInflowSource):
    model = EquityRevenue
    kind = "revenue"
    add_url_name = "accounting:add_equity_revenue"
    label = _l("Revenue")
    delete_confirm = _l("Delete this revenue? The cash it added is taken back out of the account.")


@method_decorator(login_required, name="dispatch")
class EquityRevenueDetail(RevenueSource, CashSourceDetail):
    def facts(self, obj):
        order = None
        if obj.order_id:
            order = (obj.order.order_number or str(obj.order_id),
                     reverse("operating:order_detail", args=[obj.order_id]))
        return [f for f in [
            (_g("Date"), obj.date.strftime("%d.%m.%Y"), None),
            (_g("Type"), obj.get_revenue_type_display(), None),
            (_g("Amount"), f"{format_money(obj.amount)} {obj.currency.code}", None),
            self.conversion_fact(obj),
            (_g("Order"), order[0] if order else "—", order[1] if order else None),
            (_g("Book"), obj.book.name, None),
            (_g("Recorded"), timezone.localtime(obj.created_at).strftime("%d.%m.%Y %H:%M"), None),
        ] if f]


@method_decorator(login_required, name="dispatch")
class EditEquityRevenue(RevenueSource, CashSourceEdit):
    form_class = EquityRevenueForm



@method_decorator(login_required, name="dispatch")
class DeleteEquityRevenue(RevenueSource, CashSourceDelete):
    pass


# --- Capital deposit -------------------------------------------------------

class CapitalSource(CashInflowSource):
    """A capital contribution: cash into one cash account, or goods.

    Capital paid in goods moves no cash, so there is no cash row to take
    back and no account that could be overdrawn; what it has instead is
    a journal entry of its own (Inventory against Share Capital), which
    goes with it.
    """

    model = EquityCapital
    kind = "capital"
    add_url_name = "accounting:add_equity_capital"
    label = _l("Capital deposit")
    delete_confirm = _l("Delete this capital deposit? The cash it added is taken back out of the account.")
    goods_delete_confirm = _l(
        "Delete this capital contribution? The goods stay in the warehouse, "
        "but the ledger no longer counts them as capital.")

    def unpost_entry(self, obj):
        if obj.in_goods:
            from .services_posting import unpost
            unpost(obj)
        else:
            super().unpost_entry(obj)

    def accounts(self, obj):
        return [] if obj.in_goods else super().accounts(obj)

    def post_entry(self, book, obj):
        # A corrected contribution corrects the shares it bought.
        super().post_entry(book, obj)
        from .services_shares import sync_capital_shares
        sync_capital_shares(obj, by=getattr(self.request.user, "member", None))


@method_decorator(login_required, name="dispatch")
class EquityCapitalDetail(CapitalSource, CashSourceDetail):
    def facts(self, obj):
        warehouse = None
        if obj.in_goods:
            warehouse = (obj.warehouse.name,
                         reverse("operating:warehouse_detail", args=[obj.warehouse_id]))
        return [f for f in [
            (_g("Date"), obj.date_invested.strftime("%d.%m.%Y"), None),
            (_g("Member"), str(obj.member), None),
            (_g("Paid in"), _g("Goods") if obj.in_goods else _g("Cash"), None),
            (_g("Amount"), f"{format_money(obj.amount)} {obj.currency.code}", None),
            (_g("Warehouse"), warehouse[0], warehouse[1]) if warehouse else None,
            self.conversion_fact(obj),
            (_g("Book"), obj.book.name, None),
            (_g("Recorded"), timezone.localtime(obj.created_at).strftime("%d.%m.%Y %H:%M"), None),
        ] if f]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.object.in_goods:
            # Its figure is the shelves', not something typed, so there is
            # nothing on it to correct: a wrong one is deleted and re-added.
            context["edit_url"] = None
            context["delete_confirm"] = self.goods_delete_confirm
        return context


@method_decorator(login_required, name="dispatch")
class EditEquityCapital(CapitalSource, CashSourceEdit):
    form_class = EquityCapitalForm
    date_field = "date_invested"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from .services_shares import share_note
        context["share_note"] = share_note(context["book"], capital=self.object)
        return context

    def dispatch(self, request, *args, **kwargs):
        capital = get_object_or_404(
            EquityCapital, pk=kwargs.get("source_pk"), book_id=kwargs.get("pk"))
        if capital.in_goods:
            messages.error(request, _g(
                "Capital paid in goods takes its amount from the warehouse, so "
                "it is not edited. Delete it and add it again instead."))
            return HttpResponseRedirect(reverse(
                "accounting:equity_capital_detail",
                kwargs={"pk": capital.book_id, "source_pk": capital.pk}))
        return super().dispatch(request, *args, **kwargs)


@method_decorator(login_required, name="dispatch")
class DeleteEquityCapital(CapitalSource, CashSourceDelete):
    def unpost_entry(self, obj):
        # The shares it bought go with it; left behind they would be
        # shares nobody paid for.
        from .services_shares import remove_capital_shares
        remove_capital_shares(obj)
        super().unpost_entry(obj)


# --- Currency exchange -----------------------------------------------------

class TwoLegSource:
    """Exchanges and transfers: out of one cash account, into another."""

    def unpost_entry(self, obj):
        unpost_two_legs(obj)

    def post_entry(self, book, obj):
        post_two_legs(book, obj)

    def accounts(self, obj):
        return [obj.from_cash_account_id, obj.to_cash_account_id]


class ExchangeSource(TwoLegSource):
    model = CurrencyExchange
    kind = "exchange"
    add_url_name = "accounting:make_currency_exchange"
    label = _l("Currency exchange")
    delete_confirm = _l("Delete this exchange? Both accounts go back to where they were before it.")


@method_decorator(login_required, name="dispatch")
class EquityExchangeDetail(ExchangeSource, CashSourceDetail):
    def title(self, obj):
        src, dst = obj.from_cash_account.currency, obj.to_cash_account.currency
        return (f"{src.symbol}{format_money(obj.from_amount)} {src.code} → "
                f"{dst.symbol}{format_money(obj.to_amount)} {dst.code}")

    def facts(self, obj):
        src, dst = obj.from_cash_account, obj.to_cash_account
        facts = [
            (_g("Date"), obj.date.strftime("%d.%m.%Y") if obj.date else "—", None),
            (_g("From"), f"{src.name} · {format_money(obj.from_amount)} {src.currency.code}", None),
            (_g("To"), f"{dst.name} · {format_money(obj.to_amount)} {dst.currency.code}", None),
        ]
        if src.currency_id != dst.currency_id and obj.from_amount:
            # The rate the two typed amounts imply — what the exchange was
            # done at, stated both ways so neither has to be inverted.
            rate = obj.to_amount / obj.from_amount
            facts.append((_g("Rate"),
                          f"1 {src.currency.code} = {format_rate(rate)} {dst.currency.code}",
                          None))
        facts += [
            (_g("Book"), obj.book.name, None),
            (_g("Recorded"), timezone.localtime(obj.created_at).strftime("%d.%m.%Y %H:%M"), None),
        ]
        return facts


@method_decorator(login_required, name="dispatch")
class EditEquityExchange(ExchangeSource, CashSourceEdit):
    form_class = CurrencyExchangeForm


@method_decorator(login_required, name="dispatch")
class DeleteEquityExchange(ExchangeSource, CashSourceDelete):
    pass


# --- Dividend --------------------------------------------------------------

class DividendFormPage:
    """What the dividend page needs, recording one or correcting one.

    The same page either way, in the expense page's style: it renders its
    own controls instead of {{ form.as_p }}, so the options come as data. The
    form's querysets stay the authority on what is accepted; these only
    decide what is offered.
    """

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        book = Book.objects.filter(pk=self.kwargs.get("pk")).first()
        form = context.get("form")
        context["book"] = book
        context["base_currency"] = fx_context_json(book)
        context["date_value"] = EquityExpensePage._date_value(self, form)
        if form is not None:
            context["cash_accounts"] = form.fields["cash_account"].queryset
            context["current_account_options"] = [
                {
                    "id": c.pk,
                    "code": c.code,
                    "name": c.name,
                    "type": c.get_type_display(),
                    "currency_id": c.default_currency_id,
                    "currency_code": c.default_currency.code,
                    "country_line": country_line(c.country, c.city),
                    # The paired book, for an inter-company account: the
                    # page then asks which of its cash accounts paid.
                    "partner_book_id": (c.mirror_account.book_id
                                        if c.mirror_account_id and c.mirror_since else ""),
                    "partner_book_name": (c.mirror_account.book.name
                                          if c.mirror_account_id and c.mirror_since else ""),
                }
                for c in form.fields["paid_by_current_account"].queryset
            ]
            context["mirror_cash_accounts"] = form.fields["mirror_cash_account"].queryset
            context["members"] = form.fields["member"].queryset
        return context


class DividendSource:
    model = EquityDivident
    kind = "dividend"
    add_url_name = "accounting:add_equity_divident"
    label = _l("Dividend")
    delete_confirm = _l("Delete this dividend? The cash it paid out goes back into the account.")

    def unpost_entry(self, obj):
        # An edit changes the row on the paying account in place.
        unpost_cash_outflow(obj, keep_account_movement=getattr(self, "editing", False))

    def post_entry(self, book, obj):
        post_cash_outflow(book, obj, getattr(self.request.user, "member", None))

    def accounts(self, obj):
        # A dividend paid by a current account moves no cash account; there
        # is nothing to check for overdrawing.
        return [obj.cash_account_id] if obj.cash_account_id else []


@method_decorator(login_required, name="dispatch")
class EquityDividendDetail(DividendSource, CashSourceDetail):
    def facts(self, obj):
        paid_by = obj.paid_by_current_account
        return [f for f in [
            (_g("Date"), obj.date.strftime("%d.%m.%Y"), None),
            (_g("Member"), str(obj.member) if obj.member_id else "—", None),
            (_g("Amount"), f"{format_money(obj.amount)} {obj.currency.code}", None),
            (_g("Paid by"), paid_by.name,
             reverse("accounts:detail", args=[paid_by.pk])) if paid_by else None,
            self.conversion_fact(obj),
            (_g("Book"), obj.book.name, None),
            (_g("Recorded"), timezone.localtime(obj.created_at).strftime("%d.%m.%Y %H:%M"), None),
        ] if f]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # The other half of a dividend a current account paid: the row on
        # that account, read back rather than restated, as the expense page
        # does.
        context["ledger_movement"] = (
            CurrentAccountMovement.objects
            .filter(source_type=ContentType.objects.get_for_model(EquityDivident),
                    source_id=self.object.pk)
            .select_related("currency", "current_account")
            .first()
        ) if self.object.paid_by_current_account_id else None
        return context

    def conversion_fact(self, obj):
        if not obj.paid_by_current_account_id:
            return super().conversion_fact(obj)
        # Read off the movement, which is what posted, for the reason
        # CashSourceDetail.conversion_fact reads off the cash row.
        base = obj.book.effective_base_currency
        movement = (
            CurrentAccountMovement.objects
            .filter(source_type=ContentType.objects.get_for_model(EquityDivident),
                    source_id=obj.pk)
            .first()
        )
        if obj.currency_id == base.pk or not movement or not movement.exchange_rate:
            return None
        return (
            _g("Exchange rate"),
            f"{format_rate(movement.exchange_rate)} = "
            f"{base.symbol}{format_money(abs(movement.amount_base))}",
            None,
        )


@method_decorator(login_required, name="dispatch")
class EditEquityDividend(DividendFormPage, DividendSource, CashSourceEdit):
    form_class = EquityDividentForm
    template_name = "accounting/add_equity_divident.html"


@method_decorator(login_required, name="dispatch")
class DeleteEquityDividend(DividendSource, CashSourceDelete):
    pass


# --- Transfer between the book's own cash accounts -------------------------

class TransferSource(TwoLegSource):
    model = InTransfer
    kind = "transfer"
    add_url_name = "accounting:make_in_transfer"
    label = _l("Transfer")
    delete_confirm = _l("Delete this transfer? Both accounts go back to where they were before it.")


@method_decorator(login_required, name="dispatch")
class EquityTransferDetail(TransferSource, CashSourceDetail):
    def facts(self, obj):
        return [
            (_g("Date"), obj.date.strftime("%d.%m.%Y") if obj.date else "—", None),
            (_g("From"), obj.from_cash_account.label, None),
            (_g("To"), obj.to_cash_account.label, None),
            (_g("Amount"), f"{format_money(obj.amount)} {obj.currency.code}", None),
            (_g("Book"), obj.book.name, None),
            (_g("Recorded"), timezone.localtime(obj.created_at).strftime("%d.%m.%Y %H:%M"), None),
        ]


@method_decorator(login_required, name="dispatch")
class EditEquityTransfer(TransferSource, CashSourceEdit):
    form_class = InTransferForm


@method_decorator(login_required, name="dispatch")
class DeleteEquityTransfer(TransferSource, CashSourceDelete):
    pass


class EquityExpensePage:
    """The shared half of the two expense pages.

    Recording an expense and correcting one are the same form over the same
    row, so they are the same page — reached at different URLs and landing
    on the entry either way. Only what happens on save differs, which is
    all the two subclasses below hold.
    """

    model = EquityExpense
    form_class = EquityExpenseForm
    template_name = "accounting/add_equity_expense.html"

    def get_book(self):
        return Book.objects.get(pk=self.kwargs.get("pk"))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        book = Book.objects.filter(pk=self.kwargs.get("pk")).first()
        context["base_currency"] = fx_context_json(book)
        context["book"] = book
        context["date_value"] = self._date_value(context.get("form"))
        # Whether the currency is already decided — see the JS that reads
        # it. An expense being edited HAS a currency, chosen deliberately,
        # and the account it was funded through must not be allowed to
        # propose over the top of it.
        context["currency_is_settled"] = self._currency_is_settled(
            context.get("form")
        )
        # The full page renders its own controls rather than {{ form.as_p }},
        # so it needs the options as data. The form's querysets stay the
        # authority on what is ACCEPTED — these only decide what is offered,
        # and both are scoped to the same book.
        form = context.get("form")
        if form is not None:
            context["cash_accounts"] = form.fields["cash_account"].queryset
            context["current_account_options"] = [
                {
                    "id": c.pk,
                    "code": c.code,
                    "name": c.name,
                    "type": c.get_type_display(),
                    "currency_id": c.default_currency_id,
                    "currency_code": c.default_currency.code,
                    "country_line": country_line(c.country, c.city),
                    # The paired book, for an inter-company account: the
                    # page then asks which of its cash accounts paid.
                    "partner_book_id": (c.mirror_account.book_id
                                        if c.mirror_account_id and c.mirror_since else ""),
                    "partner_book_name": (c.mirror_account.book.name
                                          if c.mirror_account_id and c.mirror_since else ""),
                }
                for c in form.fields["paid_by_current_account"].queryset
            ]
            context["mirror_cash_accounts"] = form.fields["mirror_cash_account"].queryset
            # By the name the reader sees, which is not the stored one in
            # every language — and "Other" last, where a catch-all is
            # looked for after the real ones have been ruled out.
            context["categories"] = sorted(
                form.fields["category"].queryset,
                key=lambda c: (c.name == "Other", str(c).casefold()),
            )
            context["currencies"] = CurrencyCategory.objects.all().order_by("code")
        # What the entry actually did, read back off the ledger rather than
        # recomputed from the form — the point of landing here is to see
        # that both halves of it exist.
        context["ledger_movement"] = self.ledger_movement()
        return context

    def _date_value(self, form):
        """What the date input shows — always ISO, whatever the locale.

        The raw POST first, so a rejected submit keeps what was typed; then
        the stored date, which is the whole reason an edit does not open on
        today; then today, for a new one.

        Never form.date.value: on an edit that hands back a date object,
        which the template renders through the active locale as
        "26 Ağustos 2026" — and <input type="date"> silently drops anything
        that is not ISO, so the field would come up empty and the edit would
        look like it had lost the date.
        """
        posted = form.data.get("date") if form is not None else None
        if posted:
            return posted
        stored = getattr(self.object, "date", None) if self.object else None
        if stored:
            return stored.isoformat()
        return timezone.localdate().isoformat()

    def _currency_is_settled(self, form) -> bool:
        """True when the currency must be left exactly as it is.

        The page proposes the funding account's currency as you pick one,
        which is right while an expense is being written and wrong the
        moment one already exists: expense 54 is 939.70 TRY settled through
        a dollar account, and proposing over it turned it back into dollars
        on open. A stored currency is an answer already given.
        """
        if self.object is not None and self.object.pk:
            return True
        return bool(form is not None and form.data.get("currency"))

    def ledger_movement(self):
        """The current account movement this expense posted, if it posted one."""
        expense = getattr(self, "object", None)
        if expense is None or not expense.pk or not expense.paid_by_current_account_id:
            return None
        return (
            CurrentAccountMovement.objects
            .filter(
                source_type=ContentType.objects.get_for_model(EquityExpense),
                source_id=expense.pk,
            )
            .select_related("currency", "current_account")
            .first()
        )

    def get_template_names(self):
        if self.request.headers.get('HX-Request') or self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return ["accounting/partials/expense_form.html"]
        return [self.template_name]

    # below gets the book value from the url and puts it into keyword arguments (it is important because in the forms.py file we use it to filter possible cash accounts for that book)
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["book"] = self.get_book()
        return kwargs

    def _recorded_message(self) -> str:
        """What just happened, in the terms the entry was made in."""
        expense = self.object
        amount = f"{expense.amount} {expense.currency.code}"
        if expense.paid_by_current_account_id:
            return _g("%(amount)s expense recorded — %(account)s is owed it.") % {
                "amount": amount, "account": expense.paid_by_current_account.name,
            }
        return _g("%(amount)s expense recorded, paid from %(account)s.") % {
            "amount": amount, "account": expense.cash_account.label,
        }

    def get_success_url(self) -> str:
        """The expense's own page — the read-only one.

        Not the book, which reports a position that one expense moves by
        an amount too small to see, and not the list, which says an entry
        exists without showing what it did. Its own page shows the figures
        back and the row it posted, which is the answer to "is that
        right?".

        Not back to this form, either. Landing on the form the entry was
        just submitted from reads as though nothing was saved — the same
        fields, still editable, waiting to be submitted again.
        """
        return reverse(
            "accounting:equity_expense_detail",
            kwargs={"pk": self.kwargs.get("pk"), "expense_pk": self.object.pk},
        )

    # what happens when form validation fails
    def form_invalid(self, form):
        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': False,
                'errors': form.errors.as_json()
            }, status=400)

        # Optionally log errors here
        for field in form:
            for error in field.errors:
                print(f"Error in field {field.name}: {error}")
        for error in form.non_field_errors():
            print(f"Form error: {error}")
        return super().form_invalid(form)

    def _respond(self, form):
        messages.success(self.request, self._recorded_message())
        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'message': self._recorded_message(),
                'redirect_url': self.get_success_url()
            })
        return HttpResponseRedirect(self.get_success_url())


@method_decorator(login_required, name="dispatch")
class EquityExpenseDetail(generic.DetailView):
    """One expense, in full, and nothing to submit.

    Where a save lands. The form the entry was made on cannot be that
    place: it comes back with the same fields still editable and a save
    button under them, which says nothing about whether the entry was
    written and invites it to be written again. This states what was
    recorded and shows the other half of it — the cash the account gave
    up, or the debt the book took on — read back off the ledger rather
    than recomputed from the figures above it. Correcting it is a click
    away, and deliberate.
    """

    model = EquityExpense
    template_name = "accounting/equity_expense_detail.html"
    pk_url_kwarg = "expense_pk"
    context_object_name = "expense"

    def get_queryset(self):
        # Book-scoped for the same reason the edit page is: an expense
        # reached through the wrong book's URL is a 404, not somebody
        # else's entry to read.
        return (
            EquityExpense.objects
            .filter(book_id=self.kwargs.get("pk"))
            .select_related("book", "category", "currency",
                            "cash_account", "cash_account__currency",
                            "paid_by_current_account", "paid_by_current_account__default_currency")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        expense = self.object
        context["book"] = expense.book
        content_type = ContentType.objects.get_for_model(EquityExpense)
        # Exactly one of these exists, decided by which funding source the
        # expense named — see EquityExpense's check constraint and
        # post_expense. Both are looked up rather than derived, because
        # what the page is for is showing that the entry really posted.
        context["ledger_movement"] = (
            CurrentAccountMovement.objects
            .filter(source_type=content_type, source_id=expense.pk)
            .select_related("currency", "current_account")
            .first()
        ) if expense.paid_by_current_account_id else None
        context["cash_entry"] = (
            CashTransactionEntry.objects
            .filter(content_type=content_type, content_pk=expense.pk)
            .select_related("currency", "cash_account")
            .first()
        ) if expense.cash_account_id else None
        context["conversion"] = self.conversion(
            context["cash_entry"] or context["ledger_movement"]
        )
        return context

    def conversion(self, posted):
        """The rate the posted row converted at, and what it came to.

        Both figures are read off that row and nothing here converts
        anything. The row is what moved a balance; a figure worked out
        here from the amount and a rate would be this page's arithmetic
        rather than the ledger's, and the two are free to disagree — an
        expense edited without resyncing, a rate corrected after posting.
        A page that quietly recomputes is how it comes to contradict the
        statement it is describing.

        None when there is nothing the ledger says: the expense is already
        in the book's own currency, or it posted no row to ask.
        """
        base = self.object.book.effective_base_currency
        if self.object.currency_id == base.pk:
            return None

        rate = getattr(posted, "exchange_rate", None)
        # CashTransactionEntry keeps the converted figure under one name,
        # CurrentAccountMovement under another; only one of the two ever posted.
        amount = getattr(posted, "amount_in_base_currency", None)
        if amount is None:
            amount = getattr(posted, "amount_base", None)
        if not rate or amount is None:
            return None
        return {"rate": rate, "amount": amount, "base_currency": base}


@method_decorator(login_required, name="dispatch")
class AddEquityExpense(EquityExpensePage, generic.edit.CreateView):

    # below pre-selecting the book field in the form according to the pk in the url
    # get initial is a function that is applicable to update and create views like these forms.
    def get_initial(self):
        # Set the initial value of the book field to the book in the URL
        return {"book": self.get_book()}

    def form_valid(self, form):
        book = self.get_book()
        # Exactly one funding source is set — the form's clean() and the
        # model's check constraint both say so, so post_expense is choosing
        # between two funded expenses, never checking for an unfunded one.
        try:
            # The expense and its posting stand or fall together. Saved on
            # its own, a refused expense stayed in the list with no cash
            # row behind it, and deleting it later handed the drawer money
            # that had never left it.
            with transaction.atomic():
                self.object = form.save(commit=False)
                self.object.currency = form.cleaned_data.get("currency")
                self.object.save()
                post_expense(book, self.object,
                             getattr(self.request.user, "member", None))
        except ValidationError as exc:
            # The one that reaches here is CashAccount's "balance cannot be
            # less than zero" — a real answer, and better shown on the form
            # than as a 500.
            self.object = None
            form.add_error("cash_account", _g("That account does not hold enough: %s") % exc.messages[0])
            return self.form_invalid(form)
        return self._respond(form)


@method_decorator(login_required, name="dispatch")
class DeleteEquityExpense(View):
    """Remove an expense that should never have been one.

    Not every wrong entry is a wrong figure. An expense recorded for
    something that turns out not to be the book's expense at all — a tax
    paid on another account's behalf, say — cannot be edited into what it
    should have been, because what it should have been is a different kind
    of record. It has to go, and then the right one is made.

    POST only: a link that a crawler or a prefetch can follow must not be
    able to unwind a ledger entry.
    """

    def post(self, request, pk, expense_pk):
        expense = get_object_or_404(EquityExpense, pk=expense_pk, book_id=pk)
        note = _g("%(amount)s expense deleted.") % {
            "amount": f"{expense.amount} {expense.currency.code}",
        }
        with transaction.atomic():
            # Give the cash back or drop the debt first — deleting the row
            # on its own would leave whichever it posted standing, with
            # nothing left to explain it.
            unpost_expense(expense)
            expense.delete()
        messages.success(request, note)
        return HttpResponseRedirect(
            reverse("accounting:equity_expense_list", kwargs={"pk": pk})
        )


@method_decorator(login_required, name="dispatch")
class EditEquityExpense(EquityExpensePage, generic.edit.UpdateView):
    """Correct an expense, including what funded it.

    The edit is a reversal and a fresh posting, not an adjustment of the
    rows already there. Money may have moved between two cash accounts, or
    stopped being cash at all and become a debt to somebody — there is no
    single row to amend in that case, and working out which of the four
    transitions this is would be four chances to be wrong. Unposting the
    stored row and posting the edited one is right for all of them.
    """

    pk_url_kwarg = "expense_pk"

    def get_queryset(self):
        # Scoped to the book in the URL: an expense reached through the
        # wrong book's URL is a 404, not somebody else's row to edit.
        return EquityExpense.objects.filter(book_id=self.kwargs.get("pk"))

    def form_valid(self, form):
        book = self.get_book()
        try:
            # Unposting, saving and posting again are one change: a refused
            # edit leaves the expense exactly as it was, not reversed with
            # nothing posted in its place.
            with transaction.atomic():
                # The row AS STORED — it is the old cash account that gets
                # the money back and the old movement that goes.
                # form.save(commit=False) mutates self.object in place, so
                # this has to be read first, and from the database rather
                # than from the instance being edited.
                stored = EquityExpense.objects.get(pk=self.object.pk)
                unpost_expense(stored, keep_account_movement=True)

                self.object = form.save(commit=False)
                self.object.currency = form.cleaned_data.get("currency")
                self.object.save()
                post_expense(book, self.object,
                             getattr(self.request.user, "member", None))
        except ValidationError as exc:
            form.add_error("cash_account", _g("That account does not hold enough: %s") % exc.messages[0])
            return self.form_invalid(form)
        return self._respond(form)
@method_decorator(login_required, name="dispatch")
class AddEquityDivident(DividendFormPage, generic.edit.CreateView):
    model = EquityDivident
    form_class = EquityDividentForm
    template_name = "accounting/add_equity_divident.html"

    def get_template_names(self):
        if self.request.headers.get('HX-Request') or self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return ["accounting/partials/dividend_form.html"]
        return [self.template_name]

    # below gets the book value from the url and puts it into keyword arguments (it is important because in the forms.py file we use it to filter possible cash accounts for that book)
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        kwargs["book"] = book
        return kwargs

    # below preselected the book field of the capital model (independent of the above function)
    def get_initial(self):
        # Get the book by primary key from the URL
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        # Set the initial value of the book field to the book retrieved
        return {"book": book}

    @transaction.atomic
    def form_valid(self, form):
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)

        # Paid from a cash account or by a current account — exactly one,
        # which the form has already insisted on (EquityDivident.clean).
        self.object = form.save(commit=False)
        self.object.book = book
        try:
            with transaction.atomic():
                post_cash_outflow(book, self.object,
                                  getattr(self.request.user, "member", None))
        except CashOverdrawn as exc:
            form.add_error("cash_account", _overdrawn_message(exc))
            return self.form_invalid(form)

        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'message': 'Dividend paid successfully!',
                'redirect_url': self.get_success_url()
            })

        # This method saves the form instance to the database and then redirects the user to a success URL.
        return super().form_valid(form)

    def get_success_url(self) -> str:
        # Lands on the dividend, as an expense does: the page that says what
        # was recorded and what it posted.
        return reverse(
            "accounting:equity_dividend_detail",
            kwargs={"pk": self.kwargs.get("pk"), "source_pk": self.object.pk},
        )

    # what happens when form validation fails
    def form_invalid(self, form):
        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': False,
                'errors': form.errors.as_json()
            }, status=400)

        # Optionally log errors here
        for field in form:
            for error in field.errors:
                print(f"Error in field {field.name}: {error}")
        for error in form.non_field_errors():
            print(f"Form error: {error}")
        return super().form_invalid(form)


@method_decorator(login_required, name="dispatch")
class AddFixedAsset(generic.edit.CreateView):
    model = AssetFixedAsset
    form_class = AssetFixedAssetForm
    template_name = "accounting/add_fixed_asset.html"

    def get_initial(self):
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        return {"book": book, "currency": 1}

    def get_success_url(self) -> str:
        return reverse_lazy(
            "accounting:book_detail", kwargs={"pk": self.kwargs.get("pk")}
        )


@method_decorator(login_required, name="dispatch")
class EditFixedAsset(generic.edit.UpdateView):
    model = AssetFixedAsset
    form_class = AssetFixedAssetForm
    template_name = "accounting/add_fixed_asset.html"
    pk_url_kwarg = "asset_pk"

    def get_queryset(self):
        # Scoped to the book in the URL: an asset reached through the
        # wrong book's URL is a 404, not somebody else's row to edit.
        return AssetFixedAsset.objects.filter(book_id=self.kwargs.get("pk"))

    def get_success_url(self) -> str:
        return reverse_lazy(
            "accounting:book_detail", kwargs={"pk": self.kwargs.get("pk")}
        )


# do not remember what this did
@method_decorator(login_required, name="dispatch")
class CategorySearchView(View):
    def get(self, request):
        query = request.GET.get("query", "")
        if query:
            categories = ExpenseCategory.objects.filter(name__icontains=query)
        else:
            categories = ExpenseCategory.objects.none()
        data = [{"id": category.id, "name": category.name} for category in categories]
        return JsonResponse(data, safe=False)


@method_decorator(login_required, name="dispatch")
class SalesView(generic.TemplateView):
    template_name = "accounting/sales_report.html"


@method_decorator(login_required, name="dispatch")
class EquityExpenseList(generic.ListView):
    model = EquityExpense
    template_name = "accounting/equity_expense_list.html"

    # `?category=none` picks the expenses with no category.
    NO_CATEGORY = "none"

    def get_queryset(self):
        # Scoped to the book in the URL — the page is reached from that
        # book's detail view, so showing every book's expenses would be
        # wrong on a multi-book install (and leak between them).
        #
        # Opens on this month, like the orders list; `?month=` moves it
        # (see erp.periods), `?category=` narrows it to one expense type.
        self.month = month_from_request(self.request)
        self.in_period = EquityExpense.objects.filter(book=self.kwargs.get("pk"))
        if self.month is not None:
            self.in_period = self.in_period.filter(
                date__gte=self.month, date__lt=next_month(self.month))

        raw = (self.request.GET.get("category") or "").strip()
        self.category = raw if raw == self.NO_CATEGORY or raw.isdigit() else ""
        shown = self.in_period
        if self.category == self.NO_CATEGORY:
            shown = shown.filter(category__isnull=True)
        elif self.category:
            shown = shown.filter(category_id=int(self.category))
        return (
            shown
            .select_related("category", "cash_account", "paid_by_current_account", "currency")
            .order_by("-date", "-pk")
        )

    def link(self, month, category):
        """The page's address for a month and a category, leaving out
        whichever is the default so the plain URL stays plain."""
        params = {"month": month_param(month), "category": category}
        query = urlencode({k: v for k, v in params.items() if v})
        return f"?{query}" if query else "?"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        book = self.request.book
        month = self.month
        context["book"] = book
        # One total per currency, never one figure across them: adding
        # lira to dollars gives a number that is neither.
        context["totals"] = (
            self.object_list.order_by()
            .values("currency__code", "currency__symbol")
            .annotate(total=Sum("amount"), count=Count("pk"))
            .order_by("-total")
        )

        # The period line under the title, with ‹ › a month at a time:
        # back as far as the book's first expense, forward as far as this
        # month or the latest expense, whichever is later.
        current = this_month()
        context["period_start"] = month
        context["period_is_current"] = month == current
        context["period_value"] = month.strftime("%Y-%m") if month else ""
        last = previous_month(current)
        context["last_month_is_on"] = month == last
        context["this_month_link"] = self.link(current, self.category)
        context["last_month_link"] = self.link(last, self.category)
        context["all_time_link"] = self.link(None, self.category)
        if month is not None:
            span = EquityExpense.objects.filter(book=book).aggregate(
                first=Min("date"), latest=Max("date"))
            first = (span["first"] or month).replace(day=1)
            latest = max(current, (span["latest"] or current).replace(day=1))
            before, after = previous_month(month), next_month(month)
            context["prev_month"] = before if before >= first else None
            context["next_month"] = after if after <= latest else None
            context["prev_link"] = self.link(before, self.category)
            context["next_link"] = self.link(after, self.category)

        # One chip per expense type spent on in the period, busiest first.
        # Counted before the type filter, so every chip says what picking
        # it would show.
        rows = (
            self.in_period.order_by()
            .values("category_id", "category__name")
            .annotate(count=Count("pk"))
        )
        chips = []
        for row in rows:
            value = str(row["category_id"]) if row["category_id"] else self.NO_CATEGORY
            label = _g(row["category__name"]) if row["category_id"] else _g("No category")
            chips.append({"value": value, "label": label, "count": row["count"]})
        # A type picked from another month stays on screen, at 0, so it
        # is clear why the list is empty and how to clear it.
        if self.category and self.category not in {c["value"] for c in chips}:
            category = (ExpenseCategory.objects.filter(pk=self.category).first()
                        if self.category != self.NO_CATEGORY else None)
            if category or self.category == self.NO_CATEGORY:
                chips.append({"value": self.category,
                              "label": str(category) if category else _g("No category"),
                              "count": 0})
        chips.sort(key=lambda c: (-c["count"], c["label"].lower()))
        for chip in chips:
            chip["on"] = chip["value"] == self.category
            chip["link"] = self.link(month, chip["value"])
        context["category_chips"] = chips
        context["category_on"] = self.category
        context["all_categories_link"] = self.link(month, "")
        context["all_categories_count"] = self.in_period.count()
        return context


# The relations cash_entry_heading reads. Followed up front, because
# reaching them one row at a time is how a 50-row page turns into 100
# extra queries.
DESCRIPTION_RELATIONS = ("current_account", "member", "supplier", "category")


def _source_queryset(model):
    """A queryset for a cash entry's source, with description FKs followed."""
    names = {field.name for field in model._meta.fields if field.is_relation}
    related = [name for name in DESCRIPTION_RELATIONS if name in names]
    if "member" in related:
        # Member.__str__ reads the user's name, which is another hop.
        related.append("member__user")
    queryset = model._default_manager.all()
    return queryset.select_related(*related) if related else queryset


def fx_context_json(book):
    """The book's base currency as JSON, for the forms' rate converter.

    A dict would render as Python's repr in a template — single quotes, not
    JSON — so it is serialised here rather than in the template.
    """
    if book is None:
        return "null"
    base = book.effective_base_currency
    return json.dumps({"id": base.pk, "code": base.code, "symbol": base.symbol})


def running_cash_balances(book_pk):
    """{entry pk: (account balance, book total)} across a book's whole ledger.

    Worked out from the rows every time they are shown, rather than stamped
    onto each row when it is written. A stored running total is only correct
    until something upstream of it changes, and things upstream do change:
    backdating a payment moves it into the middle of the sequence, editing an
    amount alters every total after it, cancelling removes a row entirely.
    Each of those left the stored figures describing a past that no longer
    happened, and needed a repair command run afterwards to become true again.
    Derived figures cannot go stale.

    Both columns come from one query, as window functions over the book:
    the account balance partitioned by cash account, the book total across
    all of them.

    The window has to see the whole book, so this cannot be folded into the
    page's own queryset — a WHERE runs before the window, and filtering to
    one cash account first would total only that account's rows and call the
    result the book's. Hence a separate pass keyed by primary key.
    """
    signed_amount = Case(
        When(is_amount_positive=True, then=Coalesce(F("amount"), Value(0))),
        default=-Coalesce(F("amount"), Value(0)),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )
    signed_base = Case(
        When(
            is_amount_positive=True,
            then=Coalesce(F("amount_in_base_currency"), Value(0)),
        ),
        default=-Coalesce(F("amount_in_base_currency"), Value(0)),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )
    # The order the money moved in, and the order the page shows: the date
    # first, then when it was recorded, then the id so equal timestamps still
    # have exactly one answer.
    sequence = [F("date").asc(), F("created_at").asc(), F("pk").asc()]

    rows = (
        CashTransactionEntry.objects.filter(book=book_pk)
        .annotate(
            account_running=Window(
                Sum(signed_amount),
                partition_by=[F("cash_account_id")],
                order_by=sequence,
            ),
            book_running=Window(Sum(signed_base), order_by=sequence),
        )
        .values_list("pk", "account_running", "book_running")
    )
    return {pk: (account, book) for pk, account, book in rows}


def cash_entry_heading(obj):
    """The line that identifies a cash row, above whatever was typed on it.

    What identifies a row depends on what moved the money: a collection or
    payment is identified by the account it was with, a capital deposit or
    dividend by the member, an expense by its category. All three answer
    "what is this", where the description answers "which one".

    Kept apart from the description rather than used as a fallback for it.
    They are not alternatives, and folding them into one field meant
    whichever was checked first hid the other — which is how a payment that
    had been given a description stopped naming its account.
    """
    if obj is None:
        return ""
    for field in ("current_account", "member", "supplier", "category"):
        related = getattr(obj, field, None)
        if related is not None:
            return str(related)
    return ""


def describe_cash_entry_source(obj, accounts=None):
    """The line of text that says what a cash entry was for.

    Whatever was typed when the row was entered. A source with no such
    field — a currency exchange has none — is described from what it is
    instead, because a blank column teaches the reader nothing. Who it was
    or what it was is cash_entry_heading's job, shown alongside this.

    `accounts` is a {pk: CashAccount} map for the book, so describing an
    exchange costs no extra queries; the view already loads it for the
    filter.
    """
    if obj is None:
        # The source row was deleted out from under the entry.
        return ""

    for field in ("description", "note"):
        text = (getattr(obj, field, "") or "").strip()
        if text:
            return text

    # An exchange or transfer: name the two sides.
    from_id = getattr(obj, "from_cash_account_id", None)
    if from_id is not None and accounts:
        source = accounts.get(from_id)
        target = accounts.get(getattr(obj, "to_cash_account_id", None))
        if source and target:
            # InTransfer moves one amount; CurrencyExchange has two.
            out = getattr(obj, "from_amount", None) or getattr(obj, "amount", None)
            into = getattr(obj, "to_amount", None) or out
            left = f"{source.currency.symbol}{out:,.2f}"
            right = f"{target.currency.symbol}{into:,.2f}"
            if source.currency_id == target.currency_id:
                # Same currency both sides, so the symbols cannot say which
                # account is which. Name them. Across currencies the symbols
                # already do, and the names would only repeat themselves.
                left += f" {source.label}"
                right += f" {target.label}"
            return f"{left} → {right}"

    return ""


def cash_entry_url(obj, book):
    """The page a cash row opens, or "" when its source has none.

    Every source a cash row can have has a page of its own, and each
    carries Edit. Anything else — a model added later, or a source row that
    has since been deleted — stays unclickable rather than leading nowhere.
    """
    if obj is None:
        return ""
    name = obj._meta.model_name
    if name == "payment":
        return reverse("accounts:payment_detail", args=[obj.pk])
    if name == "equityexpense":
        return reverse("accounting:equity_expense_detail", args=[book.pk, obj.pk])
    kinds = {
        "equityrevenue": "revenue",
        "equitycapital": "capital",
        "currencyexchange": "exchange",
        "equitydivident": "dividend",
        "intransfer": "transfer",
    }
    if name in kinds:
        return reverse(f"accounting:equity_{kinds[name]}_detail", args=[book.pk, obj.pk])
    return ""


@method_decorator(login_required, name="dispatch")
class CashTransactionEntryList(generic.ListView):
    model = CashTransactionEntry
    template_name = "accounting/cash_transaction_entry_list.html"

    paginate_by = 50

    # The tab for expenses somebody paid on the book's behalf. They moved
    # no cash, so no cash account's tab holds them, but they are still
    # transactions of the book: "All" interleaves them and this tab lists
    # only them.
    PAID_FROM_ACCOUNT = "paid"

    def get_selected_account(self, accounts):
        """The cash account being filtered to, or None for all of them."""
        raw = self.request.GET.get("account") or ""
        if raw.isdigit():
            return accounts.get(int(raw))
        return None

    def paid_from_account_expenses(self):
        """Expenses funded by a current account rather than a cash account."""
        return (
            EquityExpense.objects
            .filter(book=self.kwargs.get("pk"), paid_by_current_account__isnull=False)
            .select_related("category", "currency", "paid_by_current_account")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        book = Book.objects.get(pk=self.kwargs.get("pk"))
        context["paid_tab"] = self.PAID_FROM_ACCOUNT
        context["paid_selected"] = self.request.GET.get("account") == self.PAID_FROM_ACCOUNT
        context["paid_count"] = self.paid_from_account_expenses().count()
        context["object_list"] = self.resolve_rows(context["object_list"], book)
        context["base_currency"] = book.effective_base_currency
        context["base_currency_symbol"] = str(book.effective_base_currency.symbol)
        context["book"] = book

        accounts = {
            a.pk: a
            for a in CashAccount.objects.filter(book=book).select_related("currency")
        }
        # One query for every tab's count, rather than one per tab.
        counts = dict(
            CashTransactionEntry.objects.filter(book=book)
            .values_list("cash_account")
            .annotate(n=Count("pk"))
        )
        context["cash_accounts"] = [
            {"account": a, "count": counts.get(a.pk, 0)}
            for a in sorted(accounts.values(), key=lambda a: (a.name, a.currency.code))
        ]
        context["total_count"] = sum(counts.values()) + context["paid_count"]
        context["selected_account"] = self.get_selected_account(accounts)
        # What the pager carries so paging stays on the same tab.
        if context["selected_account"]:
            context["account_param"] = context["selected_account"].pk
        elif context["paid_selected"]:
            context["account_param"] = self.PAID_FROM_ACCOUNT

        # entry.content is a GenericForeignKey, so reading it in the template
        # loop would cost a query per row. Group the page's rows by content
        # type and fetch each source table once instead.
        entries = [e for e in context["object_list"] if isinstance(e, CashTransactionEntry)]
        by_type = {}
        for entry in entries:
            by_type.setdefault(entry.content_type_id, set()).add(entry.content_pk)

        sources = {}
        for content_type in ContentType.objects.filter(pk__in=by_type):
            model = content_type.model_class()
            if model is None:
                continue  # a model that no longer exists in the codebase
            sources[content_type.pk] = (
                _source_queryset(model).in_bulk(by_type[content_type.pk])
            )

        balances = running_cash_balances(book.pk)
        for entry in entries:
            source = sources.get(entry.content_type_id, {}).get(entry.content_pk)
            entry.source_heading = cash_entry_heading(source)
            entry.source_description = describe_cash_entry_source(source, accounts)
            entry.source_url = cash_entry_url(source, book)
            entry.account_running, entry.book_running = balances.get(
                entry.pk, (None, None)
            )
        return context

    def resolve_rows(self, page_rows, book):
        """The page's rows as objects the template can show.

        On "All" the paginator works over (date, created_at, pk, kind) keys,
        so the page is cut from both sources in one order before anything
        is loaded; here those keys become rows. Cash entries stay cash
        entries. An expense paid from a current account becomes a row with
        the same attributes, minus a cash account and the running balances,
        which it never touched.
        """
        page_rows = list(page_rows)
        keys = [r for r in page_rows if isinstance(r, tuple)]
        if not keys:
            expenses = [r for r in page_rows if isinstance(r, EquityExpense)]
            if not expenses:
                return page_rows
            by_kind = {"e": {e.pk: e for e in expenses}}
            keys = [(None, None, e.pk, "e") for e in expenses]
        else:
            cash_ids = [k[2] for k in keys if k[3] == "c"]
            expense_ids = [k[2] for k in keys if k[3] == "e"]
            by_kind = {
                "c": CashTransactionEntry.objects.select_related(
                    "cash_account", "currency", "content_type").in_bulk(cash_ids),
                "e": self.paid_from_account_expenses().in_bulk(expense_ids),
            }

        expense_type = ContentType.objects.get_for_model(EquityExpense)
        expense_ids = [k[2] for k in keys if k[3] == "e"]
        # The base value is the one the current account movement posted, so
        # the row says exactly what the account and the ledger say.
        base_by_expense = dict(
            CurrentAccountMovement.objects
            .filter(source_type=expense_type, source_id__in=expense_ids)
            .values_list("source_id", "amount_base")
        )
        rows = []
        for _date, _created, pk, kind in keys:
            obj = by_kind[kind].get(pk)
            if obj is None:
                continue
            if kind == "c":
                rows.append(obj)
                continue
            base = base_by_expense.get(pk)
            converted = obj.currency_id != book.effective_base_currency.pk
            rows.append(SimpleNamespace(
                pk=obj.pk,
                date=obj.date,
                created_at=obj.created_at,
                content_type=expense_type,
                source_heading=cash_entry_heading(obj),
                source_description=describe_cash_entry_source(obj),
                source_url=cash_entry_url(obj, book),
                paid_by=obj.paid_by_current_account,
                cash_account=None,
                currency=obj.currency,
                amount=obj.amount,
                is_amount_positive=False,
                exchange_rate=obj.exchange_rate if converted else None,
                amount_in_base_currency=abs(base) if base is not None else None,
                account_running=None,
                book_running=None,
            ))
        return rows

    def get_template_names(self):
        # An htmx request is a filter or page click from a page already on
        # screen, so it gets only the part that changes. Same context, same
        # markup — the full page renders that partial through an include.
        if self.request.headers.get("HX-Request"):
            return ["accounting/partials/cash_transaction_results.html"]
        return [self.template_name]

    def get_queryset(self):
        # Ordered here rather than by piping the page through
        # |dictsortreversed in the template: that sorted only the rows the
        # paginator had already chosen, so "newest first" was true within a
        # page and false across the list. select_related keeps the row loop
        # off a query per cash account, currency and content type.
        #
        # By `date` — when the money moved — not `created_at`, which is when
        # someone typed it in. Backdating an entry used to file it under the
        # day it was entered. created_at still breaks ties, so several rows
        # sharing a date keep the order they were recorded in.
        book_pk = self.kwargs.get("pk")
        queryset = (
            CashTransactionEntry.objects
            .filter(book=book_pk)
            .select_related("cash_account", "currency", "content_type")
            .order_by("-date", "-created_at", "-pk")
        )
        # ?account=<pk> narrows to one cash account. Filtered on the id
        # straight from the query string rather than resolving the account
        # first: an id from another book simply matches nothing, which is
        # the right answer for a hand-edited URL.
        account = self.request.GET.get("account") or ""
        if account.isdigit():
            return queryset.filter(cash_account_id=int(account))
        expenses = self.paid_from_account_expenses().order_by("-date", "-created_at", "-pk")
        if account == self.PAID_FROM_ACCOUNT:
            return expenses
        # "All": both sources in one order. Only the sort keys are read
        # here; resolve_rows loads the one page that is shown.
        keys = [(*k, "c") for k in queryset.values_list("date", "created_at", "pk")]
        keys += [(*k, "e") for k in expenses.values_list("date", "created_at", "pk")]
        keys.sort(key=lambda k: (k[0] or datetime.min.date(), k[1], k[2]), reverse=True)
        return keys


# @method_decorator(login_required, name='dispatch')
# class InvoiceCreateView(generic.CreateView):
#     model = Invoice
#     form_class = InvoiceForm
#     template_name = 'accounting/create_invoice.html'
#     success_url = reverse_lazy('operating:index')

#     def get_context_data(self, **kwargs):
#         # Add the invoice form and formset for items
#         context = super().get_context_data(**kwargs)
#         InvoiceItemFormSet = modelformset_factory(InvoiceItem, form=InvoiceItemForm, extra=1)
#         context['item_formset'] = InvoiceItemFormSet(queryset=InvoiceItem.objects.none())
#         return context

#     def form_valid(self,form):
#         invoice = form.save()
#         # Now that the invoice is saved, it has a primary key
#         # Get the formset for invoice items
#         item_formset = InvoiceItemFormSet(self.request.POST)
#         # products = self.request.POST.getlist('products')
#         if item_formset.is_valid():
#             total_amount = 0  # Initialize total_amount to 0
#             items_to_save = []  # Collect InvoiceItem instances to save later
#             # For each form in the formset, create an InvoiceItem entry
#             for item_form in item_formset:
#                 product = item_form.cleaned_data.get('product')
#                 quantity = item_form.cleaned_data.get('quantity')
#                 price = item_form.cleaned_data.get('price')
#                 if product and quantity is not None and price is not None:
#                     item = InvoiceItem(
#                         invoice=invoice,
#                         product=product,
#                         quantity=quantity,
#                         price=price
#                     )
#                     items_to_save.append(item)
#                     # Accumulate total amount
#                     total_amount += quantity * price


#             InvoiceItem.objects.bulk_create(items_to_save)
#             invoice.total_amount = total_amount
#             invoice.save()  # Save the updated invoice
#         return super().form_valid(form)


@method_decorator(login_required, name="dispatch")
class MakeInTransfer(View):
    """One page, two kinds of transfer.

    Cash mode moves money between the book's own cash accounts — the
    balances and the cash ledger both change. Account mode moves a
    balance between two current accounts (a virman): the debt is
    reassigned, no cash goes anywhere.

    They share a page because the operator's question is the same one
    ("move X from here to there") and splitting it into two menu entries
    only makes them hunt. They do NOT share a form: the fields, the
    validation and the rows written have nothing in common, so each mode
    binds its own form and the other renders unbound beside it.

    Was a CreateView. Two models with two forms is exactly what that
    class cannot express — get_form_class() has no access to the POST
    that decides which one applies.
    """

    template_name = "accounting/make_in_transfer.html"
    MODES = ("cash", "current_account")

    def get_book(self):
        return get_object_or_404(Book, pk=self.kwargs.get("pk"))

    def _mode(self, source):
        mode = source.get("mode") or "cash"
        return mode if mode in self.MODES else "cash"

    def render_page(self, book, mode, cash_form=None, current_account_form=None):
        return render(self.request, self.template_name, {
            "book": book,
            "mode": mode,
            "form": cash_form or InTransferForm(book=book, initial={"book": book}),
            "current_account_form": current_account_form or CurrentAccountTransferForm(book=book, initial={"book": book}),
            "cash_accounts": CashAccount.objects.filter(book=book).order_by("name"),
            # A current account's cached balance is a BASE-currency figure while the
            # transfer is typed in whichever currency is picked, so the
            # page needs to know which currency that is to convert.
            #
            # Deliberately settings.BASE_CURRENCY_CODE and NOT the book's
            # own base: CurrentAccountMovement.save() and CurrentAccount's balances
            # convert against the former, so taking the latter here would
            # let the page label and convert against one currency while the
            # ledger used another — invisible today, since every book is
            # USD, and silently wrong the day one is not.
            "base_currency": CurrencyCategory.objects.filter(
                code=getattr(settings, "BASE_CURRENCY_CODE", "USD")
            ).first(),
        })

    def get(self, request, pk):
        book = self.get_book()
        return self.render_page(book, self._mode(request.GET))

    def post(self, request, pk):
        book = self.get_book()
        mode = self._mode(request.POST)
        if mode == "current_account":
            return self.post_current_account(request, book)
        return self.post_cash(request, book)

    # -- cash → cash ------------------------------------------------------
    @transaction.atomic
    def post_cash(self, request, book):
        form = InTransferForm(request.POST, book=book)
        if not form.is_valid():
            return self.render_page(book, "cash", cash_form=form)

        amount = form.cleaned_data["amount"]
        from_cash_account = form.cleaned_data["from_cash_account"]
        to_cash_account = form.cleaned_data["to_cash_account"]
        if not from_cash_account or not to_cash_account:
            form.add_error(None, "Please select valid cash accounts for the transfer.")
            return self.render_page(book, "cash", cash_form=form)

        from_cash_account.balance -= amount
        from_cash_account.save(update_fields=["balance"])

        to_cash_account.balance += amount
        to_cash_account.save(update_fields=["balance"])

        obj = form.save(commit=False)
        obj.currency = from_cash_account.currency
        obj = form.save()

        content_type = ContentType.objects.get_for_model(obj)

        CashTransactionEntry.objects.create(
            book=book,
            content_type=content_type,
            content_pk=obj.pk,
            amount=amount,
            is_amount_positive=False,
            currency=from_cash_account.currency,
            cash_account=from_cash_account,
        )

        CashTransactionEntry.objects.create(
            book=book,
            content_type=content_type,
            content_pk=obj.pk,
            amount=amount,
            is_amount_positive=True,
            currency=to_cash_account.currency,
            cash_account=to_cash_account,
        )

        messages.success(request, _g("Moved %(amount)s from %(src)s to %(dst)s.") % {
            "amount": f"{from_cash_account.currency.symbol}{amount}",
            "src": from_cash_account.label,
            "dst": to_cash_account.label,
        })
        # The transfer it just made, as account mode does below: its page is
        # where the two legs can be checked, and corrected or deleted.
        return redirect("accounting:equity_transfer_detail", pk=book.pk, source_pk=obj.pk)

    # -- current account → current account ------------------------------------------------------
    @transaction.atomic
    def post_current_account(self, request, book):
        form = CurrentAccountTransferForm(request.POST, book=book)
        if not form.is_valid():
            return self.render_page(book, "current_account", current_account_form=form)

        transfer = form.save(commit=False)
        transfer.book = book
        transfer.created_by = getattr(request.user, "member", None)
        try:
            transfer.save()
        except ValidationError as exc:
            # The model's own clean() guards the same rules the form does,
            # so this is the belt to the form's braces rather than a path
            # the UI can normally reach.
            form.add_error(None, exc.messages)
            return self.render_page(book, "current_account", current_account_form=form)
        transfer.post(user=request.user)

        messages.success(request, _g("Moved %(amount)s from %(src)s to %(dst)s.") % {
            "amount": f"{transfer.amount} {transfer.currency.code}",
            "src": transfer.from_current_account.name,
            "dst": transfer.to_current_account.name,
        })
        # The transfer it just made, not the empty form again. A virman is a
        # document — it has two legs in two accounts and a rate they both
        # converted at — and none of that is visible from the page that
        # entered it.
        return redirect("accounts:transfer_detail", pk=transfer.pk)


@method_decorator(login_required, name="dispatch")
class MakeCurrencyExchange(generic.edit.FormView):
    form_class = CurrencyExchangeForm
    template_name = "accounting/make_currency_exchange.html"

    def get_context_data(self, **kwargs):
        # The page needs the book itself for the breadcrumb, and the cash
        # balances beside the form — picking which account to draw from is
        # guesswork without them.
        context = super().get_context_data(**kwargs)
        book = Book.objects.get(pk=self.kwargs.get("pk"))
        context["book"] = book
        context["cash_accounts"] = (
            CashAccount.objects.filter(book=book)
            .select_related("currency")
            # The book's own currency leads; the rest follow by code.
            .order_by(
                Case(When(currency=book.effective_base_currency, then=0), default=1),
                "currency__code", "name",
            )
        )
        return context

    def get_success_url(self) -> str:
        return reverse_lazy(
            "accounting:make_currency_exchange", kwargs={"pk": self.kwargs.get("pk")}
        )

    # below gets the book value from the url and puts it into keyword arguments (it is important because in the forms.py file we use it to filter possible cash accounts for that book)
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        kwargs["book"] = book
        return kwargs

    # below preselected the book field of the capital model (independent of the above function)
    def get_initial(self):
        # Get the book by primary key from the URL
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        # Set the initial value of the book field to the book retrieved, and currency to usd
        return {"book": book}

    @transaction.atomic
    def form_valid(self, form):
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        # Process the form data
        from_amount = form.cleaned_data["from_amount"]
        to_amount = form.cleaned_data["to_amount"]

        from_cash_account = form.cleaned_data["from_cash_account"]
        from_cash_account.balance -= from_amount
        from_cash_account.save(update_fields=["balance"])

        to_cash_account = form.cleaned_data["to_cash_account"]
        to_cash_account.balance += to_amount
        to_cash_account.save(update_fields=["balance"])

        self.object = form.save()

        content_instance = self.object
        content_pk = self.object.pk
        content_type = ContentType.objects.get_for_model(content_instance)

        from_cash_account_transaction_entry = CashTransactionEntry.objects.create(
            book=book,
            content_type=content_type,
            content_pk=content_pk,
            amount=from_amount,
            is_amount_positive=False,
            currency=from_cash_account.currency,
            cash_account=from_cash_account,
        )

        to_cash_account_transaction_entry = CashTransactionEntry.objects.create(
            book=book,
            content_type=content_type,
            content_pk=content_pk,
            amount=to_amount,
            is_amount_positive=True,
            currency=to_cash_account.currency,
            cash_account=to_cash_account,
        )

        # Add your processing logic here
        return super().form_valid(form)


# below are added after august 4, 2025 and for the new cogs system

# accounting.py (or similar location)


class CreateAssetInventoryRawMaterialGood(generic.CreateView):
    model = AssetInventoryRawMaterial
    form_class = AssetInventoryRawMaterialGoodForm
    template_name = "accounting/create_asset_inventory_raw_material_good.html"
    success_url = reverse_lazy(
        "accounting:create_asset_inventory_raw_material_good", kwargs={"pk": "pk"}
    )

    # below gets the book value from the url and puts it into keyword arguments (it is important because in the forms.py file we use it to filter possible cash accounts for that book)
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        kwargs["book"] = book
        return kwargs

    # below preselected the book field of the capital model (independent of the above function)
    def get_initial(self):
        # Get the book by primary key from the URL
        book_pk = self.kwargs.get("pk")
        book = Book.objects.get(pk=book_pk)
        # Set the initial value of the book field to the book retrieved, and currency to usd
        return {"book": book}

    # def get_success_url(self):
    #     return reverse_lazy(
    #         "accounting:create_asset_inventory_raw_material", kwargs={"pk": self.kwargs.get("pk")}
    #     )


# class RawGoodsReceipt(View):
#     template_name = "accounting/raw_goods_receipt.html"

#     def form_invalid(self, request, form, formset, error_message=None):
#         return render(
#             request,
#             self.template_name,
#             {
#                 "form": form,
#                 "formset": formset,
#                 "error_message": error_message
#                 or "There were errors in your submission.",
#             },
#         )

#     # *args is tuple
#     # **kwargs is dictionary
#     def get(self, request, *args, **kwargs):
#         # print("your user information is:", request.user.member)
#         book_pk = kwargs.get("pk")
#         book = Book.objects.get(pk=book_pk)
#         form = RawMaterialGoodsReceiptForm(book=book)
#         # formset = GoodsReceiptItemFormSet()
#         formset = RawGoodsReceiptItemFormSet(prefix="receiveditem_set")
#         return render(request, self.template_name, {"form": form, "formset": formset})

#     def post(self, request, *args, **kwargs):
#         # self is the instance of the view, handling the request.
#         # CBVs are just Python classes, and self lets you access all the class's methods and attributes (e.g., self.model, self.template_name, self.object etc).
#         # Without it, your method wouldn’t be able to store or reuse data across other methods of the same view.

#         # request is the HttpRequest object that contains metadata about the request, such as form data, user information, and more.
#         # for example, request.POST contains the data submitted in a POST request.
#         # request.FILES, request.user, request.method (Session data, cookies, headers, etc.)
#         # You literally can’t process form submissions without it.

#         book_pk = kwargs.get("pk")
#         book = Book.objects.get(pk=book_pk)
#         form = RawMaterialGoodsReceiptForm(request.POST, book=book)
#         formset = RawGoodsReceiptItemFormSet(request.POST, prefix="receiveditem_set")
#         if form.is_valid() and formset.is_valid():
#             try:
#                 with transaction.atomic():
#                     # tz the form and formset data
#                     # Save the raw goods receipt and items
#                     raw_goods_receipt = form.save(commit=False)
#                     raw_goods_receipt.book = book
#                     raw_goods_receipt.save()
#                     items = formset.save(commit=False)
#                     # asset_accounts_receivable = AssetAccountsReceivable(book=book,)
#                     for item in items:
#                         item.goods_receipt = raw_goods_receipt
#                         item.raw_material.unit_cost = item.unit_cost
#                         item.raw_material.save(update_fields=["unit_cost"])
#                         item.save()
#                     payment_status = form.cleaned_data.get("payment_status")
#                     receipt_total_cost = raw_goods_receipt.total_cost()
#                     if payment_status:
#                         # If the payment status is paid, update the cash account
#                         cash_account = form.cleaned_data.get("cash_account")
#                         # cash_account = CashAccount.objects.get(cash_account)
#                         new_cash_account_balance = (
#                             cash_account.balance - receipt_total_cost
#                         )
#                         cash_account.balance = new_cash_account_balance
#                         cash_account.save(update_fields=["balance"])
#                         CashTransactionEntry_object = (
#                             CashTransactionEntry.objects.create(
#                                 book=book,
#                                 value=receipt_total_cost,
#                                 is_amount_positive=False,
#                                 type="purchase",
#                                 account=cash_account,
#                                 account_balance=cash_account.balance,
#                             )
#                         )
#                         CashTransactionEntry_object.save()
#                     else:

#                         liability_accounts_payable = LiabilityAccountsPayable.objects.create(
#                             supplier=raw_goods_receipt.supplier,
#                             book=book,
#                             amount=receipt_total_cost,
#                             is_amount_positive=False,
#                             raw_goods_receipt=raw_goods_receipt,
#                             # invoice
#                             # currency=raw_goods_receipt.currency,
#                         )
#                         liability_accounts_payable.save()

#                     return render(
#                         request,
#                         self.template_name,
#                         {
#                             "form": form,
#                             "formset": formset,
#                             "message": "Receipt created successfully!",
#                         },
#                     )
#             except Exception as e:
#                 form.add_error(None, f"An unexpected error occurred: {e}")
#                 return self.form_invalid(
#                     request,
#                     form,
#                     formset,
#                     error_message="An unexpected error occurred while processing your request.",
#                 )

#         # If invalid, print errors for debugging
#         print("Form errors:", form.errors)
#         print("Formset errors:", formset.errors)
#         return self.form_invalid(request, form, formset)


# # api calls
# def asset_inventory_raw_material_lookup(request, pk):
#     book = get_object_or_404(Book, pk=pk)
#     if request.method == "GET":
#         query = request.GET.get("{{ form.prefix }}-raw_material_name", "")
#         if query:
#             # raw_materials = AssetInventoryRawMaterial.objects.filter(name__icontains=query)
#             matches = AssetInventoryRawMaterial.objects.filter(
#                 name__icontains=query, book=book
#             ).values_list("name", flat=True)[:5]
#         else:
#             matches = AssetInventoryRawMaterial.objects.none()
#         # data = [{"id": match.pk, "name": match.name} for match in matches]
#         return render(
#             request,
#             "partials/material_suggestions.html",
#             {"materials": matches, "query": query},
#         )
#     return HttpResponse("<p class='error'>Invalid request method</p>", status=400)


# def kpi_dashboard(request, pk):
#     # gets it from urls.py
#     book = Book.objects.get(pk=pk)
#     today = timezone.now().date()
#     start_of_month = today.replace(day=1)

#     # Total balance (all cash accounts)
#     # balance = CashAccount.objects.filter(book=book).aggregate(
#     #     total_balance=Sum("balance")
#     # )["total_balance"] or Decimal("0.00")
#     balance = get_total_base_currency_balance(book_pk=pk)

#     # Transactions for this book between start of month and today
#     transactions = CashTransactionEntry.objects.filter(
#         book=book,
#         created_at__date__gte=start_of_month,
#         created_at__date__lte=today
#     )

#     money_in = sum(t.amount for t in transactions if t.is_amount_positive)
#     money_out = sum(t.amount for t in transactions if not t.is_amount_positive)

#     # Money in and out (all transactions)
#     # money_in = CashTransactionEntry.objects.filter(
#     #     book=book, is_amount_positive=True
#     # ).aggregate(total_in=Sum("amount"))["total_in"] or Decimal("0.00")

#     # money_out = CashTransactionEntry.objects.filter(
#     #     book=book, is_amount_positive=False
#     # ).aggregate(total_out=Sum("amount"))["total_out"] or Decimal("0.00")

#     # Burn = Money Out - Money In (or just Money Out if you prefer)

#     burn = money_out - money_in
#     avg_burn = 5000 #usd per month
#     # Runway = balance / burn (months), avoid division by zero
#     runway = (
#         (balance / avg_burn ).quantize(Decimal("0.1")) if avg_burn > 0 else None
#     )

#     # Growth rate (optional, example: (balance + money_in) / balance)
#     growth_rate = (
#         ((balance + money_in) / balance * 100 - 100).quantize(Decimal("0.1"))
#         if balance > 0
#         else None
#     )

#     # Default alive = True if balance > 0
#     default_alive = balance > 0

#     context = {
#         "balance": balance,
#         "money_in": money_in,
#         "money_out": money_out,
#         "burn": burn,
#         "runway": runway,
#         "growth_rate": growth_rate,
#         "default_alive": default_alive,
#     }

#     return render(request, "accounting/kpi_dashboard.html", context)


# ============================================================================
# SALES DASHBOARD VIEW - Modern order listing with profit calculation
# ============================================================================
from operating.models import Order, OrderItem
from django.core.paginator import Paginator


@method_decorator(login_required, name="dispatch")
class SalesDashboardView(View):
    """Modern sales dashboard showing orders with revenue, cost, and profit."""
    
    template_name = "accounting/sales_dashboard.html"
    
    def get(self, request):
        # Get filter parameters
        days_filter = request.GET.get('days', '365')  # Default to 1 year
        search_query = request.GET.get('search', '').strip()
        page = request.GET.get('page', 1)
        
        # Calculate date range
        try:
            days = int(days_filter)
        except ValueError:
            days = 365
        
        end_date = timezone.now()
        start_date = end_date - timedelta(days=days)
        
        # Base queryset - orders with original_price (web orders)
        orders = Order.objects.filter(
            created_at__gte=start_date,
            original_price__isnull=False
        ).exclude(
            payment_status='failed'
        ).select_related('web_client').prefetch_related(
            'items__product', 'items__product_variant'
        ).order_by('-created_at')
        
        # Search filter by customer name
        if search_query:
            orders = orders.filter(
                Q(web_client__name__icontains=search_query) |
                Q(web_client__username__icontains=search_query) |
                Q(guest_first_name__icontains=search_query) |
                Q(guest_last_name__icontains=search_query) |
                Q(order_number__icontains=search_query)
            )
        
        # Calculate totals and build order list with profit
        total_revenue = Decimal('0')
        total_cost = Decimal('0')
        order_list = []
        
        # Every line's cost in one query: a variant's cost is read from the
        # stock it has on hand, not from a column.
        from marketing.models import attach_live_costs
        orders = list(orders)
        attach_live_costs(item.product_variant for order in orders
                          for item in order.items.all() if item.product_variant_id)
        # And what each line's goods actually cost — its held rolls, an
        # open purchase's price — in a few queries for the whole page.
        from operating.order_purchases import (
            held_cost_per_unit, known_line_costs_for, line_unit_cost,
        )
        known = known_line_costs_for(orders)
        for order in orders:
            order._known_line_costs = known.get(order.pk, {})

        for order in orders:
            # Get customer name
            if order.web_client:
                customer_name = order.web_client.name or order.web_client.username or "Unknown"
            elif order.guest_first_name or order.guest_last_name:
                customer_name = f"{order.guest_first_name or ''} {order.guest_last_name or ''}".strip()
            else:
                customer_name = "Unknown Customer"
            
            # Calculate order revenue, cost, and profit from items
            order_revenue = Decimal('0')
            order_profit = Decimal('0')
            # Costs are kept in base; this order's figures are in its own
            # currency until they are added up below (OrderItem.unit_cost).
            rate = Decimal(str(order.rate_to_base() or 1))
            
            for item in order.items.all():
                qty = item.quantity or Decimal('1')
                # Rounded per line, like OrderItem.subtotal(), so this
                # report's revenue matches the order pages to the cent.
                item_revenue = (item.price * qty).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP
                )
                order_revenue += item_revenue
                
                # Calculate profit based on item type
                item_profit = Decimal('0')
                
                # What the goods cost, per unit, in base: the rolls held
                # for the line and any purchase still coming, the catalog
                # only for the rest (OrderItem.unit_cost_base).
                catalog_cost = Decimal('0')
                if item.product_variant:
                    catalog_cost = item.product_variant.live_cost or Decimal('0')
                parts = order._known_line_costs.get(item.pk)

                if item.is_custom_curtain:
                    # Per meter of fabric: a curtain's quantity is curtains.
                    variant_cost = (held_cost_per_unit(parts) or catalog_cost) / rate
                else:
                    variant_cost = line_unit_cost(parts, qty, catalog_cost) / rate

                if item.is_custom_curtain:
                    # Custom Curtain Formula:
                    # Profit = Total Price - (Fabric Amount × (variant_cost + 1)) - (Total Price × 0.145)
                    # Where:
                    #   - Total Price = item.price × quantity
                    #   - Fabric Amount = custom_fabric_used_meters
                    #   - variant_cost + 1 = fabric cost + labor/overhead per meter
                    #   - 0.145 = 14.5% commission (payment processor/marketplace fee)
                    fabric_amount = item.custom_fabric_used_meters or Decimal('0')
                    fabric_cost_with_labor = fabric_amount * (variant_cost + Decimal('1'))
                    commission = item_revenue * Decimal('0.145')
                    item_profit = item_revenue - fabric_cost_with_labor - commission
                else:
                    # Standard Item: Profit = Quantity * (Sold Price - Cost)
                    # Sold Price is item.price
                    unit_margin = item.price - variant_cost
                    item_profit = qty * unit_margin
                
                order_profit += item_profit
            
            # Derive cost from Revenue and Profit to ensure consistency (Revenue - Cost = Profit)
            # Cost = Revenue - Profit
            order_cost = order_revenue - order_profit

            # This report is the BOOK's view of many orders at once, so it
            # adds them in base currency. Each order's own figures stay in
            # the currency it was agreed in — that is what its row and its
            # own page show — and cross at its own rate here. Without this
            # a euro order's revenue joined the total as though euros and
            # dollars were the same money.
            order_revenue_base = order.to_base(order_revenue)
            order_cost_base = order.to_base(order_cost)
            total_revenue += order_revenue_base
            total_cost += order_cost_base
            
            order_list.append({
                'id': order.id,
                'order_number': order.order_number or f"ORD-{order.id}",
                'customer_name': customer_name or "Unknown",
                'date': order.order_date or order.created_at.date(),
                'revenue': order_revenue,
                'cost': order_cost,
                'profit': order_profit,
                'currency_symbol': order.currency_symbol,
                # What this order contributed to the totals above.
                'revenue_base': order_revenue_base,
                'status': order.status or order.payment_status or 'pending',
                'payment_status': order.payment_status,
            })
        
        total_profit = total_revenue - total_cost
        order_count = len(order_list)
        
        # Paginate
        paginator = Paginator(order_list, 20)  # 20 per page
        page_obj = paginator.get_page(page)
        
        # Period stats
        week_ago = end_date - timedelta(days=7)
        month_ago = end_date - timedelta(days=30)
        
        week_revenue = sum(
            o['revenue_base'] for o in order_list
            if o['date'] >= week_ago
        )
        month_revenue = sum(
            o['revenue_base'] for o in order_list
            if o['date'] >= month_ago
        )
        
        context = {
            'orders': page_obj,
            'page_obj': page_obj,
            'total_revenue': total_revenue,
            'total_cost': total_cost,
            'total_profit': total_profit,
            'order_count': order_count,
            'week_revenue': week_revenue,
            'month_revenue': month_revenue,
            'year_revenue': total_revenue,
            'days_filter': days_filter,
            'search_query': search_query,
        }
        
        # Return partial template for HTMX requests
        if request.headers.get('HX-Request'):
            return render(request, 'accounting/partials/sales_content.html', context)
        
        return render(request, self.template_name, context)
