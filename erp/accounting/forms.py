from decimal import Decimal

from django import forms
from django.forms import formset_factory, inlineformset_factory
from django.utils.translation import gettext_lazy as _
from .models import *

# from operating.models import Product
from datetime import date


class BookForm(forms.ModelForm):
    class Meta:
        model = Book
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only the customer lists the person already reads: picking one
        # here is how a book comes to share it, so offering them all
        # would let anyone who can open a book open every list.
        from crm.models import visible_directory_ids
        ids = visible_directory_ids()
        if ids is not None and "directory" in self.fields:
            field = self.fields["directory"]
            field.queryset = field.queryset.filter(pk__in=ids)
        # A book has two currencies, and the form says what each does —
        # see BookCurrenciesForm, which edits both on the book's page.
        if "base_currency" in self.fields:
            self.fields["base_currency"].label = _("Reporting currency")
            self.fields["base_currency"].help_text = REPORTING_CURRENCY_HELP
        self.fields["trading_currency"] = forms.ModelChoiceField(
            queryset=CurrencyCategory.objects.order_by("code"), required=False,
            label=_("Trading currency"), help_text=TRADING_CURRENCY_HELP)
        if "country" in self.fields:
            self.fields["country"].widget.attrs["data-country-picker"] = ""

    def clean_country(self):
        return clean_country_code(self.cleaned_data.get("country"))

    def save(self, commit=True):
        book = super().save(commit=commit)
        trading = self.cleaned_data.get("trading_currency")
        if commit and trading is not None:
            from .models_accounts import CurrentAccountSettings
            settings_row = CurrentAccountSettings.for_book(book)
            settings_row.default_currency = trading
            settings_row.save(update_fields=["default_currency"])
        return book


REPORTING_CURRENCY_HELP = _("What this book keeps its accounts in. Every figure in its ledger, its balance sheet and the value of its stock is in this currency; anything paid or charged in another is converted into it at the rate of its day. It can only be changed while the book has no entries.")
TRADING_CURRENCY_HELP = _("What this business sells in and gets paid in. A new customer account opens in it, so the orders raised for that customer are priced in it; the order form converts catalogue prices into it; a new cash account starts in it. Customers who already have an account keep their own currency. Blank: the same as the reporting currency.")


class BookCurrenciesForm(forms.Form):
    """A book's two currencies, as its page edits them.

    Reporting: what the book keeps its accounts in. Trading: what the
    business sells in and is paid in. They are the same for most books and
    differ for a branch that, say, keeps dollar books and charges in tenge.
    The reporting currency is fixed once anything has been recorded —
    changing it then would restate every figure without touching an entry
    — so the form disables it for a book with entries.
    """

    reporting_currency = forms.ModelChoiceField(
        queryset=CurrencyCategory.objects.order_by("code"),
        label=_("Reporting currency"), help_text=REPORTING_CURRENCY_HELP)
    trading_currency = forms.ModelChoiceField(
        queryset=CurrencyCategory.objects.order_by("code"),
        label=_("Trading currency"), help_text=TRADING_CURRENCY_HELP)

    def __init__(self, *args, book, **kwargs):
        self.book = book
        kwargs.setdefault("initial", {
            "reporting_currency": book.effective_base_currency,
            "trading_currency": book.effective_trading_currency,
        })
        super().__init__(*args, **kwargs)
        if book.has_entries:
            field = self.fields["reporting_currency"]
            field.disabled = True
            field.help_text = _(
                "Fixed: this book already has entries, and every one of them "
                "is recorded in this currency.")

    def save(self):
        from .models_accounts import CurrentAccountSettings
        book = self.book
        reporting = self.cleaned_data["reporting_currency"]
        if not self.fields["reporting_currency"].disabled and reporting != book.base_currency:
            book.base_currency = reporting
            book.save(update_fields=["base_currency"])
        settings_row = CurrentAccountSettings.for_book(book)
        trading = self.cleaned_data["trading_currency"]
        # Stored only where it differs: a book that charges in what it
        # reports in follows its reporting currency if that ever changes.
        settings_row.default_currency = (None if trading == book.effective_base_currency
                                         else trading)
        settings_row.save(update_fields=["default_currency"])
        return book


class BookNameForm(forms.ModelForm):
    """Rename-only form for the book detail header.

    Deliberately NOT BookForm: that one is fields="__all__", and
    total_shares is what every stakeholder's percentage is divided by.
    A rename has no business carrying it.
    """

    class Meta:
        model = Book
        fields = ["name"]


class BookBrandNameForm(forms.ModelForm):
    """Edit only the name the book's documents print with.

    Separate from BookNameForm for the same reason that one is separate
    from BookForm: a ModelForm blanks every field it owns that the POST
    omits, so an editor that touches `brand_name` must not also hold
    `name` — the two are edited from different controls on the page.
    """

    class Meta:
        model = Book
        fields = ["brand_name"]


def clean_country_code(value):
    """An ISO country code as the country picker sends it ("tr" → "TR");
    blank stays blank."""
    import pycountry
    code = (value or "").strip().upper()
    if code and pycountry.countries.get(alpha_2=code) is None:
        raise forms.ValidationError(_("Pick a country from the list."))
    return code


class BookCountryForm(forms.ModelForm):
    """Where the book's business is, as its page edits it. Its own form
    for the reason BookBrandNameForm is: a ModelForm blanks what the POST
    leaves out."""

    class Meta:
        model = Book
        fields = ["country"]
        labels = {"country": _("Country")}
        help_texts = {"country": _("Where this business is. A phone number typed in this book starts on this country's calling code, unless the record has a country of its own.")}
        widgets = {"country": forms.TextInput(attrs={"data-country-picker": ""})}

    def clean_country(self):
        return clean_country_code(self.cleaned_data.get("country"))


class CashAccountForm(forms.ModelForm):
    """Edit a cash account from its book.

    `balance` is deliberately not a field. It is a running total kept by
    handle_equity_transaction and by Payment.confirm/cancel, so typing a
    new figure here would silently desync the account from the
    CashTransactionEntry history that explains it. A wrong balance is
    corrected with a transaction, not by overwriting the total.

    `book` is not a field either — it comes from the URL. An account is
    created and edited through the book it belongs to, and moving one
    between books afterwards would strand its history.

    A new account also starts at a zero balance: money arrives through a
    transaction, which is what the balance is a running total of.
    """

    class Meta:
        model = CashAccount
        fields = ["name", "currency"]

    def __init__(self, *args, book=None, **kwargs):
        super().__init__(*args, **kwargs)
        # The book always comes from the URL. Set before validation, so
        # clean() has it for the uniqueness check and save() for the
        # column.
        if book is not None:
            self.instance.book = book
            if not self.instance.pk:
                # A new till starts in the currency the business is paid in.
                self.fields["currency"].initial = book.effective_trading_currency
        if self.instance.pk and self.instance.is_in_use:
            # Balances are summed per currency across the book, so
            # re-denominating an account that already holds movements
            # would restate every total it feeds without touching a
            # single transaction.
            self.fields["currency"].disabled = True
            self.fields["currency"].help_text = (
                "Locked — this account already has activity. The currency "
                "can only be changed while an account is still unused."
            )

    def clean(self):
        cleaned = super().clean()
        name = cleaned.get("name")
        currency = cleaned.get("currency")
        # (book, name, currency) is unique, but `book` is not on the form
        # so the model's own check skips it. Do it here to get a usable
        # message instead of an IntegrityError.
        if name and currency and self.instance.book_id:
            clash = (
                CashAccount.objects.filter(
                    book_id=self.instance.book_id, name=name, currency=currency
                )
                .exclude(pk=self.instance.pk)
                .exists()
            )
            if clash:
                self.add_error(
                    "name",
                    "This book already has an account with that name and currency.",
                )
        return cleaned


class StakeholderBookForm(forms.ModelForm):
    """Add a stakeholder to a book, with the holding they own.

    `shares` used to be excluded here, on the theory that shares are only
    ever issued through a capital event. That left no way to record an
    ownership split that already exists — a new stakeholder always
    started at 0% and stayed there until someone posted capital. It is a
    normal field now, and capital events still add to it on top.
    """

    class Meta:
        model = StakeholderBook
        fields = "__all__"

        # This ensures the book field is hidden, and the value is passed from the view (via pk in the url)
        # If I had put in the exlude array, it would have passed null which is not what we want
        widgets = {
            "book": forms.HiddenInput(),
        }

    def clean(self):
        cleaned = super().clean()
        book = cleaned.get("book")
        shares = cleaned.get("shares")
        if book is not None and shares is not None:
            error = validate_share_allocation(book, shares, exclude_pk=self.instance.pk)
            if error:
                self.add_error("shares", error)
        return cleaned


def validate_share_allocation(book, shares, exclude_pk=None):
    """Refuse an allocation that would put the book over 100% owned.

    Returns an error message, or None when the holding fits. Shared by
    the add form and the inline editor so both refuse the same thing —
    the pool is what every stake is measured against, so overshooting it
    silently makes every percentage on the page a lie.
    """
    others = StakeholderBook.objects.filter(book=book)
    if exclude_pk:
        others = others.exclude(pk=exclude_pk)
    held = sum(sb.shares for sb in others)
    pool = book.total_shares or 0
    if held + shares > pool:
        return (
            "Only %s of the book's %s shares are unallocated. "
            "Raise the book's total shares, or lower this holding."
            % (f"{pool - held:,}", f"{pool:,}")
        )
    return None


class AssetFixedAssetForm(forms.ModelForm):
    class Meta:
        model = AssetFixedAsset
        fields = "__all__"

        widgets = {
            "book": forms.HiddenInput(),
            "description": forms.Textarea(attrs={"rows": 3}),
        }


class CurrencyTaggedSelect(forms.Select):
    """An account select whose options carry their currency.

    The equity forms derive an entry's currency from the account it moves
    through, and decide server-side. The browser has to make the same call
    to know whether a conversion applies, so each option says which currency
    it is in rather than the script having to guess from the label text.

    Serves both kinds of account the expense form now offers, which name
    the field differently: a cash account IS a currency (`currency`), while
    a current account merely trades in one by default
    (`default_currency`). The script downstream only needs the answer, not
    which attribute it came from.
    """

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        account = getattr(value, "instance", None)
        if account is None:
            return option
        currency = getattr(account, "currency", None) or getattr(
            account, "default_currency", None
        )
        if currency is not None:
            option["attrs"]["data-currency"] = currency.pk
            option["attrs"]["data-currency-code"] = currency.code
        if getattr(account, "book_id", None):
            option["attrs"]["data-book"] = account.book_id
        return option


class PayingBookCashMixin:
    """Asks which of the other book's cash accounts paid, on an
    inter-company account.

    An expense or dividend "paid by" the paired account was paid out of
    the other book's cash, and that book's drawer has to show it
    (services_mirror.sync_partner_payment). Only the person recording it
    here knows which drawer, so the form asks, and only then.
    """

    def _setup_paying_book_cash(self, book):
        field = self.fields["mirror_cash_account"]
        field.required = False
        partner_books = CurrentAccount.objects.filter(
            book=book, mirror_account__isnull=False, mirror_since__isnull=False,
        ).values_list("mirror_account__book", flat=True) if book else []
        field.queryset = (CashAccount.objects.filter(book__in=list(partner_books))
                          .select_related("currency", "book").order_by("book", "name"))

    def _clean_paying_book_cash(self, cleaned):
        account = cleaned.get("paid_by_current_account")
        cash = cleaned.get("mirror_cash_account")
        partner = (account.mirror_account
                   if account and account.mirror_account_id and account.mirror_since else None)
        if partner is None or cleaned.get("cash_account"):
            cleaned["mirror_cash_account"] = None
            return
        currency = cleaned.get("currency")
        if cash is None:
            self.add_error("mirror_cash_account", _(
                "Choose the %(book)s cash account the money came out of."
            ) % {"book": partner.book.name})
        elif cash.book_id != partner.book_id:
            self.add_error("mirror_cash_account", _(
                "Choose one of %(book)s's cash accounts."
            ) % {"book": partner.book.name})
        elif currency is not None and cash.currency_id != currency.pk:
            self.add_error("mirror_cash_account", _(
                "%(cash)s holds %(code)s. Choose a cash account in the payment's currency."
            ) % {"cash": cash.label, "code": cash.currency.code})


class ExchangeRateFormMixin:
    """Shared setup for the equity forms that can carry an entered rate.

    The rate is optional on all of them: blank means nobody stated one, and
    the published rate for the entry's date applies instead. Only the widget
    wiring lives here — what the rate is then used for is
    CashTransactionEntry.resolve_exchange_rate's business.
    """

    def _setup_exchange_rate(self, book=None):
        rate = self.fields.get("exchange_rate")
        if rate is not None:
            rate.required = False
            rate.label = "Exchange rate"
            rate.widget.attrs.update({
                "step": "0.000001", "min": "0", "placeholder": "0.000000",
            })
        for name in ("cash_account", "paid_by_current_account"):
            account = self.fields.get(name)
            if account is not None:
                account.widget = CurrencyTaggedSelect(
                    choices=account.widget.choices
                )
        if book is not None:
            self.book_base_currency = book.effective_base_currency


class EquityCapitalForm(ExchangeRateFormMixin, forms.ModelForm):
    """Record capital going into a book — cash into a cash account, or
    goods standing in one of its warehouses.

    For goods nothing is typed but which warehouse: the amount is what
    those shelves hold, read off them when the form is checked.

    `new_shares_issued` is not asked for here. A contribution and an
    equity issuance are different events — most deposits issue nothing —
    and shares are now recorded as ShareIssuance rows on the book's
    shares page, where the change is dated and attributed. The model
    field stays at its default of 0.
    """

    class Meta:
        model = EquityCapital
        exclude = ["new_shares_issued"]
        widgets = {
            # ISO whatever the locale — see EquityRevenueForm.
            "date_invested": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            # Hide the book field, and pass the value from the view (url)
            "book": forms.HiddenInput(),
            "currency": forms.HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        book = kwargs.pop("book", None)
        super(EquityCapitalForm, self).__init__(*args, **kwargs)

        # Today for a new deposit; an edit opens on the date it was made.
        if not self.instance.pk:
            self.fields["date_invested"].widget.attrs["value"] = date.today().strftime(
                "%Y-%m-%d"
            )

        if book:
            # The values_list method in Django's QuerySet API is used to create a list (or tuple) of values from the specified fields of the model.
            # The flat=True argument ensures that the result is a flat list rather than a list of tuples.
            members = StakeholderBook.objects.filter(book=book).values_list(
                "member", flat=True
            )
            # Use select_related to fetch the user related object in the same query to avoid N+1 problem
            self.fields["member"].queryset = Member.objects.filter(pk__in=members).select_related("user")

            # Get the cash accounts assigned to the book
            # Use select_related to fetch currency and book to avoid N+1
            self.fields["cash_account"].queryset = CashAccount.objects.filter(
                book=book
            ).select_related("currency", "book").order_by("name")
            from operating.models import Warehouse
            self.fields["warehouse"].queryset = Warehouse.objects.filter(
                accounting_book=book, kind="normal").order_by("name")
        self.book = book

        # Which of these are needed depends on what is being paid in, so
        # none is required on its own; clean() asks for the right ones.
        # `paid_in` too: a form posted without it — an open tab from before
        # the choice existed — is a cash deposit, as every one was.
        for name in ("cash_account", "amount", "warehouse", "paid_in"):
            self.fields[name].required = False
        self.fields["paid_in"].label = _("Paid in")
        self.fields["warehouse"].label = _("Warehouse the goods are in")
        self.fields["warehouse"].help_text = _(
            "The contribution is the stock standing in this warehouse that "
            "was not bought through a purchase. Its value is read off the shelves.")

        self._setup_exchange_rate(book)

    def clean(self):
        cleaned = super().clean()
        cleaned["paid_in"] = cleaned.get("paid_in") or EquityCapital.PAID_IN_CASH
        if cleaned["paid_in"] == EquityCapital.PAID_IN_GOODS:
            from .services_posting import GoodsNotCapital, goods_capital_value
            warehouse = cleaned.get("warehouse")
            cleaned["cash_account"] = None
            cleaned["exchange_rate"] = None
            if warehouse is None:
                self.add_error("warehouse", _("Say which warehouse the goods are in."))
                return cleaned
            try:
                value = goods_capital_value(self.book or warehouse.accounting_book, warehouse)
            except GoodsNotCapital as exc:
                self.add_error("warehouse", exc.messages[0])
                return cleaned
            cleaned["amount"] = value.quantize(Decimal("0.01"))
            # Goods are valued in the book's own currency, as its stock is.
            cleaned["currency"] = (self.book or warehouse.accounting_book).effective_base_currency
        else:
            cleaned["warehouse"] = None
            if not cleaned.get("cash_account"):
                self.add_error("cash_account", _("Please select a valid cash account."))
            if not cleaned.get("amount"):
                self.add_error("amount", _("Amount must be greater than 0."))
        return cleaned


class EquityRevenueForm(forms.ModelForm):
    class Meta:
        model = EquityRevenue
        fields = "__all__"
        widgets = {
            # ISO whatever the locale: <input type="date"> drops anything
            # else, and an edit would open with the date blank.
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "book": forms.HiddenInput(),
            "currency": forms.HiddenInput(),
            # "invoice_number": forms.HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        book = kwargs.pop("book", None)
        super(EquityRevenueForm, self).__init__(*args, **kwargs)
        # pre-populate the datefield with today's date — a new revenue only;
        # an edit opens on the date it was recorded for.
        if not self.instance.pk:
            self.fields["date"].widget.attrs["value"] = date.today().strftime("%Y-%m-%d")

        # # This ensures only the same book from the model can be selected with the cash categories (accounts)
        if book:
            self.fields["cash_account"].queryset = CashAccount.objects.filter(
                book=book
            ).order_by("name")
            # self.fields["book"].queryset = Book.objects.filter(book=book)


class EquityExpenseForm(PayingBookCashMixin, ExchangeRateFormMixin, forms.ModelForm):
    """Record an expense, and say what funded it.

    Two funding fields, exactly one of which is filled — the pairing the
    model's check constraint enforces, asked for here so the answer comes
    back as a form error rather than an IntegrityError. Neither field is
    required on its own, because either one alone is a complete answer.
    """

    class Meta:
        model = EquityExpense
        fields = "__all__"
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}),
            "book": forms.HiddenInput(),
            # Currency is NOT hidden here, unlike its siblings. Theirs is
            # always the cash account's and there is nothing to ask; this
            # one can be funded by a current account, which holds a mix by
            # design — see clean(). Hidden, it posted the model default and
            # a lira bill settled through a dollar account was recorded in
            # dollars.
        }

    # This pre-populates form fields with given variables
    def __init__(self, *args, **kwargs):
        # You get the book variable from kwargs that was sent through the views.py file
        book = kwargs.pop("book", None)
        super(EquityExpenseForm, self).__init__(*args, **kwargs)
        # Set to today's date
        self.fields["date"].widget.attrs["value"] = date.today().strftime("%Y-%m-%d")
        self.fields["currency"].help_text = (
            "An expense paid from cash is always in that account's own "
            "currency; this is asked for the money somebody else spent."
        )
        if book is not None:
            # The book's own currency beats the model's default of 1 — on a
            # book that does not keep its accounts in dollars, that default
            # is wrong on every single entry.
            self.fields["currency"].initial = book.effective_base_currency

        # Neither funding field stands alone as "required": clean() below
        # asks the real question, which is whether exactly one was given.
        # Left required, the cash account would reject every expense
        # somebody else paid before clean() ever got to look.
        self.fields["cash_account"].required = False
        self.fields["paid_by_current_account"].required = False
        # Derived in clean() from whatever funded the expense, so the POST
        # need not carry it — which is what lets the page lock the control
        # on the cash path (a disabled <select> submits nothing).
        self.fields["currency"].required = False
        # Asked for here and not on the model: expenses written before this
        # was asked have none, and still have to load.
        self.fields["category"].required = True
        self.fields["cash_account"].empty_label = "— paid from cash —"
        self.fields["paid_by_current_account"].empty_label = "— paid by someone else —"

        # # This ensures only the same book from the model can be selected with the cash categories (accounts)
        if book:
            self.fields["cash_account"].queryset = CashAccount.objects.filter(
                book=book
            ).select_related("currency", "book").order_by("name")
            # Same restriction, same reason: an expense belongs to one
            # book, so the account that funded it has to be that book's.
            self.fields["paid_by_current_account"].queryset = CurrentAccount.objects.filter(
                book=book, is_active=True
            ).select_related("default_currency", "contact", "company").order_by("name")
            # self.fields["book"].queryset = Book.objects.filter(book=book)

        self._setup_exchange_rate(book)
        self._setup_paying_book_cash(book)

    def clean(self):
        """Settle which currency the entry is denominated in.

        Whether exactly one funding source was named is
        EquityExpense.clean's question — asked of the instance in
        _post_clean, just after this runs. Repeating it here would report
        the same problem twice, so this only acts once the answer is
        settled.

        The two paths differ, and not arbitrarily:

        A cash account IS a currency. Its balance is a single figure that
        handle_equity_transaction decrements without converting, so paying
        180.59 USD out of a TRY kasa would subtract 180.59 lira. The
        account's own currency is the only correct answer, and anything
        the form was sent is overruled.

        A current account merely has a DEFAULT currency. CurrentAccountMovement
        carries its own currency and recompute_balance sums amount_base, so
        an account holds a mix by design — which is the whole point here: a
        USD account can perfectly well have settled a lira tax bill. The
        chosen currency stands, and the account's default only fills in
        when nothing was chosen.
        """
        cleaned = super().clean()
        cash = cleaned.get("cash_account")
        current_account = cleaned.get("paid_by_current_account")
        if cash and not current_account:
            cleaned["currency"] = cash.currency
        elif current_account and not cash:
            cleaned["currency"] = cleaned.get("currency") or current_account.default_currency
        self._clean_paying_book_cash(cleaned)
        return cleaned


class EquityDividentForm(PayingBookCashMixin, ExchangeRateFormMixin, forms.ModelForm):
    class Meta:
        model = EquityDivident
        fields = "__all__"
        widgets = {
            # ISO whatever the locale — see EquityRevenueForm.
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "book": forms.HiddenInput(),
            "currency": forms.HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        book = kwargs.pop("book", None)
        super(EquityDividentForm, self).__init__(*args, **kwargs)
        # Today for a new entry; an edit opens on the date it was made.
        if not self.instance.pk:
            self.fields["date"].widget.attrs["value"] = date.today().strftime("%Y-%m-%d")
        # Neither funding field is "required" alone; EquityDivident.clean
        # asks whether exactly one was given — see EquityExpenseForm.
        self.fields["cash_account"].required = False
        self.fields["paid_by_current_account"].required = False
        self.fields["cash_account"].empty_label = "— paid by a current account —"
        self.fields["paid_by_current_account"].empty_label = "— paid from cash —"
        if book:
            self.fields["cash_account"].queryset = CashAccount.objects.filter(
                book=book
            ).select_related("currency", "book").order_by("name")
            self.fields["paid_by_current_account"].queryset = CurrentAccount.objects.filter(
                book=book, is_active=True
            ).select_related("default_currency", "contact", "company").order_by("name")
            # The values_list method in Django's QuerySet API is used to create a list (or tuple) of values from the specified fields of the model.
            # The flat=True argument ensures that the result is a flat list rather than a list of tuples.
            members = StakeholderBook.objects.filter(book=book).values_list(
                "member", flat=True
            )
            self.fields["member"].queryset = Member.objects.filter(id__in=members).select_related("user")

        self._setup_exchange_rate(book)
        self._setup_paying_book_cash(book)

    def clean(self):
        """The dividend's currency, from whatever paid it.

        A cash account's own currency, always. A current account's default
        currency — the form asks for no other, since a payout is made in
        the currency the account trades in.
        """
        cleaned = super().clean()
        cash = cleaned.get("cash_account")
        current_account = cleaned.get("paid_by_current_account")
        if cash and not current_account:
            cleaned["currency"] = cash.currency
        elif current_account and not cash:
            cleaned["currency"] = current_account.default_currency
        self._clean_paying_book_cash(cleaned)
        return cleaned


class InTransferForm(forms.ModelForm):
    class Meta:
        model = InTransfer
        fields = "__all__"
        # exclude = ["currency"]
        widgets = {
            # ISO whatever the locale — see EquityRevenueForm.
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "book": forms.HiddenInput(),
            "currency": forms.HiddenInput(),
        }

    def __init__(self, *args, **kwargs):
        book = kwargs.pop("book", None)
        super(InTransferForm, self).__init__(*args, **kwargs)
        # Today for a new entry; an edit opens on the date it was made.
        if not self.instance.pk:
            self.fields["date"].widget.attrs["value"] = date.today().strftime("%Y-%m-%d")
        # self.fields["currency"].value =
        # This ensures only the same book from the model can be selected with the cash categories (accounts)
        if book:
            self.fields["from_cash_account"].queryset = CashAccount.objects.filter(
                book=book
            ).order_by("name")
            self.fields["to_cash_account"].queryset = CashAccount.objects.filter(
                book=book
            ).order_by("name")
        for name in ("from_cash_account", "to_cash_account"):
            self.fields[name].empty_label = "Select a cash account"
            self.fields[name].widget = BalanceSelect(
                choices=self.fields[name].choices, balance_attr="balance"
            )


class BalanceSelect(forms.Select):
    """A <select> whose options carry the account's balance and currency.

    The transfer page shows what each side stands at before and after as
    soon as both are picked, and the direction of a virman is exactly the
    thing an operator can get backwards. Reading it off the option the
    browser already holds beats a round-trip or a second endpoint.
    """

    def __init__(self, *args, balance_attr="cached_balance", **kwargs):
        super().__init__(*args, **kwargs)
        self.balance_attr = balance_attr

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        # ModelChoiceField hands the option an object carrying `instance`;
        # the blank choice is a plain "" and has none.
        instance = getattr(value, "instance", None)
        if instance is not None:
            balance = getattr(instance, self.balance_attr, None) if self.balance_attr else None
            if balance is not None:
                option["attrs"]["data-balance"] = str(balance)
            currency = getattr(instance, "currency", None)
            symbol = getattr(currency, "symbol", None)
            if symbol is None:
                symbol = getattr(instance, "display_currency_symbol", "")
            option["attrs"]["data-symbol"] = symbol or ""
            # An inter-company account names the book it is paired with,
            # so the transfer page can ask where the money went there.
            partner = getattr(instance, "mirror_account", None) if getattr(
                instance, "mirror_since", None) else None
            if partner is not None:
                option["attrs"]["data-partner-book"] = str(partner.book_id)
                option["attrs"]["data-partner-name"] = partner.book.name
            # A current account's country line (flag + name), shown
            # under its name by the page's picker.
            country = getattr(instance, "country", "")
            if country:
                from django.utils.html import escape

                from operating.countries import country_line
                # Escaped once for the attribute: the line is HTML marked
                # safe, which the widget would otherwise print raw.
                option["attrs"]["data-country-line"] = escape(
                    country_line(country, getattr(instance, "city", "")))
        return option


class CurrencyCodeSelect(forms.Select):
    """A currency <select> whose options carry their ISO code.

    The rate converter asks the server for a pair by code, and the option
    label is a display string ("USD — US Dollar") that must not be parsed
    for one.
    """

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        instance = getattr(value, "instance", None)
        if instance is not None and getattr(instance, "code", None):
            option["attrs"]["data-code"] = instance.code
        return option


class CurrentAccountTransferForm(forms.ModelForm):
    """Move a balance from one current account to another.

    The currency is asked for rather than inferred from either account:
    the two sides can trade in different currencies, and picking one of
    them silently would decide, without saying so, which account the
    figure the operator typed actually belongs to.
    """

    class Meta:
        model = CurrentAccountTransfer
        fields = ["book", "date", "from_current_account", "to_current_account", "amount",
                  "currency", "exchange_rate", "description",
                  "mirror_cash_account", "mirror_current_account"]
        widgets = {
            "book": forms.HiddenInput(),
            "date": forms.DateInput(attrs={"type": "date"}),
            "description": forms.TextInput(
                attrs={"placeholder": "Why the balance is moving"}
            ),
        }
        labels = {
            "from_current_account": "From account (owes us less after)",
            "to_current_account": "To account (owes us more after)",
        }

    def __init__(self, *args, **kwargs):
        book = kwargs.pop("book", None)
        super().__init__(*args, **kwargs)
        # Only for a transfer being made. On an edit the instance carries
        # its own date, and forcing today's into the widget attrs renders a
        # second value="" after the real one — the browser keeps the first,
        # so it read correctly and was one attribute away from not.
        if self.instance.pk is None:
            self.fields["date"].widget.attrs["value"] = date.today().strftime("%Y-%m-%d")
        self.fields["description"].required = False
        # Blank means "nobody said" — the published rate for the date
        # applies. Only shown at all when the currency differs from the
        # book's own, since there is nothing to convert otherwise.
        self.fields["exchange_rate"].required = False
        self.fields["exchange_rate"].widget = forms.NumberInput(attrs={
            "step": "0.00000001", "min": "0", "placeholder": "0.00000000",
        })
        self.fields["currency"].widget = CurrencyCodeSelect(
            choices=self.fields["currency"].choices
        )
        if book:
            # Only this book's accounts, and only live ones — a transfer
            # onto an archived account hides the balance it just moved.
            accounts = (CurrentAccount.objects
                        .filter(book=book, is_active=True)
                        .select_related("contact", "company")
                        .order_by("code"))
            self.fields["from_current_account"].queryset = accounts
            self.fields["to_current_account"].queryset = accounts
            self.fields["currency"].initial = book.effective_base_currency
        self._setup_other_book(book)
        # Balances on the options, so the page can show what each side
        # stands at before and after — see BalanceSelect.
        for name in ("from_current_account", "to_current_account"):
            self.fields[name].empty_label = "Select an account"
            self.fields[name].widget = BalanceSelect(
                choices=self.fields[name].choices
            )
        # The other book's accounts carry no balance: not this book's to see.
        self.fields["mirror_current_account"].widget = BalanceSelect(
            choices=self.fields["mirror_current_account"].choices, balance_attr=None)

    def clean(self):
        cleaned = super().clean()
        # Duplicated from the model so the page comes back with the error
        # on the field instead of a 500 out of full_clean() in save().
        if cleaned.get("from_current_account") and cleaned.get("from_current_account") == cleaned.get("to_current_account"):
            self.add_error(
                "to_current_account",
                "Pick two different accounts — a transfer to itself moves nothing.",
            )
        amount = cleaned.get("amount")
        if amount is not None and amount <= 0:
            self.add_error("amount", "Amount must be greater than zero.")
        rate = cleaned.get("exchange_rate")
        if rate is not None and rate <= 0:
            self.add_error("exchange_rate", "Exchange rate must be greater than zero.")
        self._clean_other_book(cleaned)
        return cleaned

    # -- the other book, when one side is an inter-company account --------
    def _setup_other_book(self, book):
        """Where the money went in the paired book: one of its cash
        accounts, or one of its own accounts. Offered from every book a
        paired account of this one points at; the page shows the ones of
        the book the picked account is paired with."""
        partner_books = list(CurrentAccount.objects.filter(
            book=book, mirror_account__isnull=False, mirror_since__isnull=False,
        ).values_list("mirror_account__book", flat=True)) if book else []
        cash = self.fields["mirror_cash_account"]
        cash.required = False
        cash.queryset = (CashAccount.objects.filter(book__in=partner_books)
                         .select_related("currency", "book").order_by("book", "name"))
        cash.empty_label = _("— Select —")
        # The other book's figures are not this book's to see: names only.
        cash.label_from_instance = lambda ca: f"{ca.label} ({ca.currency.code})"
        cash.widget = CurrencyTaggedSelect(choices=cash.choices)
        account = self.fields["mirror_current_account"]
        account.required = False
        # Not the paired account itself: its side is the mirror already.
        account.queryset = (CurrentAccount.objects
                            .filter(book__in=partner_books, is_active=True, mirror_account__isnull=True)
                            .select_related("contact", "company", "book").order_by("code"))
        account.empty_label = _("Select an account")
        account.label_from_instance = lambda a: f"{a.code} | {a.name}"

    @staticmethod
    def _partner_of(cleaned):
        for name in ("to_current_account", "from_current_account"):
            account = cleaned.get(name)
            if account is not None and account.mirror_account_id and account.mirror_since:
                return account.mirror_account
        return None

    def _clean_other_book(self, cleaned):
        partner = self._partner_of(cleaned)
        cash = cleaned.get("mirror_cash_account")
        account = cleaned.get("mirror_current_account")
        if partner is None:
            cleaned["mirror_cash_account"] = cleaned["mirror_current_account"] = None
            return
        book = partner.book.name
        if cash is None and account is None:
            self.add_error("mirror_cash_account", _(
                "Choose where the money went in %(book)s: one of its cash accounts, "
                "or one of its accounts."
            ) % {"book": book})
        elif cash is not None and account is not None:
            self.add_error("mirror_cash_account", _(
                "Choose a cash account or an account in %(book)s, not both."
            ) % {"book": book})
        elif cash is not None and cash.book_id != partner.book_id:
            self.add_error("mirror_cash_account", _(
                "Choose one of %(book)s's cash accounts."
            ) % {"book": book})
        elif account is not None and account.book_id != partner.book_id:
            self.add_error("mirror_current_account", _(
                "Choose one of %(book)s's accounts."
            ) % {"book": book})
        elif cash is not None and cleaned.get("currency") is not None \
                and cash.currency_id != cleaned["currency"].pk:
            self.add_error("mirror_cash_account", _(
                "%(cash)s holds %(code)s. Choose a cash account in the transfer's currency."
            ) % {"cash": cash.label, "code": cash.currency.code})


class CurrencyExchangeForm(forms.ModelForm):
    class Meta:
        model = CurrencyExchange
        fields = "__all__"
        widgets = {
            # ISO whatever the locale — see EquityRevenueForm.
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "book": forms.HiddenInput(),
        }

    # from_cash_account = forms.ModelChoiceField(queryset=CashAccount.objects.filter(), empty_label="Select a cash account")
    # to_cash_account = forms.ModelChoiceField(queryset=CashAccount.objects.all(), empty_label="Select a cash account")
    # currency_rate = forms.DecimalField(max_digits=10, decimal_places=2, min_value=0.01)
    # amount = forms.DecimalField(max_digits=10, decimal_places=2, min_value=0.01)  # Allow decimal quantities
    # date = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}), initial=date.today())
    def __init__(self, *args, **kwargs):
        book = kwargs.pop("book", None)
        super(CurrencyExchangeForm, self).__init__(*args, **kwargs)
        # Today for a new exchange; an edit opens on the date it was made.
        if not self.instance.pk:
            self.fields["date"].widget.attrs["value"] = date.today().strftime("%Y-%m-%d")
        # This ensures only the same book from the model can be selected with the cash categories (accounts)
        if book:
            self.fields["from_cash_account"].queryset = CashAccount.objects.filter(
                book=book
            ).order_by("name")
            self.fields["to_cash_account"].queryset = CashAccount.objects.filter(
                book=book
            ).order_by("name")
            # self.fields["book"].queryset = Book.objects.filter(book=book)


# ----------------------------------------------------------------------------------------------------------------
# below are added after august 4, 2025 and for the new cogs system
class AssetInventoryRawMaterialGoodForm(forms.ModelForm):
    class Meta:
        model = AssetInventoryRawMaterial
        fields = "__all__"
        # widgets = {
        #     # "book": forms.Select(attrs={"disabled": "disabled"}),  # dropdown, but uneditable
        #     # "date": forms.DateInput(attrs={"type": "date"}),
        # }

    def __init__(self, *args, **kwargs):
        book = kwargs.pop("book", None)
        super(AssetInventoryRawMaterialGoodForm, self).__init__(*args, **kwargs)
        # self.fields["date"].widget.attrs["value"] = date.today().strftime("%Y-%m-%d")
        if book:
            self.fields["book"].queryset = Book.objects.filter(pk=book.pk)


# below is for finished goods receipt


# class RawMaterialGoodsReceiptForm(forms.ModelForm):
#     class Meta:
#         model = RawMaterialGoodsReceipt
#         fields = "__all__"
#         exclude = ["book"]
#         labels = {"payment_status": "Paid"}
#         widgets = {
#             # "book": forms.Select(
#             #     attrs={"disabled": "disabled"}
#             # ),  # dropdown, but uneditable
#             "date": forms.DateInput(attrs={"type": "date"}),
#         }

#     def __init__(self, *args, **kwargs):
#         print("your book in the form is:", kwargs.get("book"))
#         book = kwargs.pop("book", None)
#         super(RawMaterialGoodsReceiptForm, self).__init__(*args, **kwargs)
#         self.fields["date"].widget.attrs["value"] = date.today().strftime("%Y-%m-%d")

#         if book:
#             self.initial["book"] = book.pk
#             self.fields["cash_account"].queryset = CashAccount.objects.filter(
#                 book=book
#             ).order_by("name")


# class RawMaterialGoodsReceiptItemForm(forms.ModelForm):
#     # artificial field to replace the original raw_material field (to implement dynamic dropdown selection from database)
#     # raw_material_name = forms.CharField(label="Raw Material")

#     class Meta:
#         model = RawGoodsReceiptItem
#         fields = "__all__"

#         # exclude the original raw_material field
#         # exclude = ["raw_material"]

#     # def clean(self):
#     #     cleaned_data = super().clean()
#     #     name = cleaned_data.get("raw_material_name")
#     #     try:
#     #         material = AssetInventoryRawMaterial.objects.get(name__iexact=name)
#     #     except AssetInventoryRawMaterial.DoesNotExist:
#     #         material = AssetInventoryRawMaterial.objects.create(name=name)
#     #     cleaned_data["raw_material"] = material
#     #     return cleaned_data


# RawGoodsReceiptItemFormSet = inlineformset_factory(
#     parent_model=RawMaterialGoodsReceiptForm,
#     model=RawMaterialGoodsReceiptItem,
#     form=RawMaterialGoodsReceiptItemForm,
#     extra=1,
#     can_delete=True,
# )


# below is for finished goods receipt
class FinishedGoodsReceiptForm(forms.ModelForm):
    class Meta:
        model = FinishedGoodsReceipt
        fields = "__all__"
        exclude = ["book"]
        labels = {"payment_status": "Paid"}
        widgets = {
            # "book": forms.Select(
            #     attrs={"disabled": "disabled"}
            # ),  # dropdown, but uneditable
            "date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        book = kwargs.pop("book", None)
        super(FinishedGoodsReceiptForm, self).__init__(*args, **kwargs)
        self.fields["date"].widget.attrs["value"] = date.today().strftime("%Y-%m-%d")

        if book:
            print("your book pk is 2,", book.pk)
            self.initial["book"] = book.pk
            self.fields["cash_account"].queryset = CashAccount.objects.filter(
                book=book
            ).order_by("name")


class FinishedGoodsReceiptItemForm(forms.ModelForm):

    class Meta:
        model = FinishedGoodsReceiptItem
        fields = "__all__"


FinishedGoodsReceiptItemFormSet = inlineformset_factory(
    parent_model=FinishedGoodsReceipt,
    model=FinishedGoodsReceiptItem,
    form=FinishedGoodsReceiptItemForm,
    extra=1,
    can_delete=True,
)
