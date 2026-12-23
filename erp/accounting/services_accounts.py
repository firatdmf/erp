"""Current account account service helpers — keep view code thin and signals clean.

The big picture:
- Every Order placed manually (B2B contact/company) should land on the
  customer's current account. If the contact belongs to a company we always book
  the order against the COMPANY so the company sees one consolidated
  current account (the user explicitly asked for this).
- Web orders skip this entirely (they go through create_web_order
  which is not wired to call into here).
- Each call site is responsible for invoking get_or_create_current_account_for_order +
  post_order_movement once on creation; subsequent edits update or
  re-create the movement.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Count, Sum
from django.utils import timezone

from accounting.models import Book, CurrencyCategory

from .models import CurrentAccount, CurrentAccountMovement, CurrentAccountSettings
from .models_accounts import _base_currency_symbol


# ---------------------------------------------------------------------------
# Book — which business a record belongs to.
# ---------------------------------------------------------------------------
def acting_member():
    """The Member whose request we are inside, or None.

    Read from the thread-local CurrentUserMiddleware already keeps for
    the audit trail, because get_default_book is called from ~15 places
    that have no member in scope (signals, model saves, form querysets)
    and threading one through all of them would be a lot of churn for a
    value the request already knows.

    Returns None outside a request — a management command, a cron job, a
    test — which is correct: work nobody is doing has no member's book.
    """
    from operating.audit import get_current_user
    user = get_current_user()
    if user is None:
        return None
    return getattr(user, "member", None)


def get_default_book(member=None) -> Book:
    """Return the Book a new customer account or invoice lands in when
    the caller has not said which.

    Not "the" ledger — every Book is its own ledger for its own
    business, and there will be several. This answers a narrower
    question the code is currently forced to answer: an Order carries no
    book, so ensure_current_account_for_order has to pick one.

    The best answer to "which business is this?" is WHO IS ENTERING IT.
    One install runs several businesses at once; which one a record
    belongs to is a fact about the person at the keyboard, not about the
    server. So the acting member's own book wins, and the app-level flag
    is only what covers a member who has not picked one.

    This used to take the lowest-id Book, on the assumption that the project
    has one book company-wide. It does not. Books also carry the general
    ledger — cash accounts, expenses, receivables — so several exist for
    reasons that have nothing to do with current account, and the lowest-id one
    ("Muhammed Firat Ozturk", id 1) is not the one the ledger uses.

    The cost of getting it wrong is silent. Every auto-created account landed
    in a book nobody looked at, so a customer with a real account in the right
    book got a second, empty one, and their order posted against that. Sale
    #273 billed a shadow account holding 531.08 while the real account showed
    3,116.62. Nothing errored; the money simply went somewhere no one was
    reading.

    The answer to that was settings.CURRENT_ACCOUNT_BOOK_NAME — a brand constant naming
    the book, matched here at read time. That turned out to be the same bug
    wearing a different hat. A book's name is a mutable label people edit from
    the UI; the constant lives in a deploy and cannot follow. Rename the book
    and the match quietly stops matching, dropping resolution back to a guess.
    That is exactly what happened: neither book was called "DEMFIRAT" any more,
    so the name step had been dead for a while and only the account-count
    tiebreak was holding accounts in the right place. That constant is gone —
    a book is referenced by id or by a flag on the row, never by its name.

    Resolution order:

      1. Member.default_book — the member passed in, else whoever is making
         the request — provided they are still assigned that book. The most
         specific signal there is: this person works for that business.
      2. Their first assigned book, for a member who has never picked one.
         With a single assignment there is nothing to pick, which is the
         common case.
      3. settings.CURRENT_ACCOUNT_BOOK_ID — pins the answer from a deploy, for work
         with no member at all: cron, imports, the shell.
      4. Lowest id, then create — only reachable on a fresh install, or on
         a deployment that has left CURRENT_ACCOUNT_BOOK_ID unset while running
         memberless work.

    Every step falls through rather than raising: a stale id must not stop
    an order being placed.

    There used to be a Book.is_default_current_account_target flag between steps 2 and
    3, plus a step that guessed the book holding the most current accounts and
    wrote its guess back to that flag. Both are gone. An app-wide "default
    book" is a second answer to a question the working book already answers,
    and the two disagree the moment somebody's work moves; the guess was
    worse still, because it silently changed which business a record landed
    in as soon as the account counts crossed over. Which business a record
    belongs to is a fact about the person entering it. When there is no such
    person, CURRENT_ACCOUNT_BOOK_ID is the place to say so.
    """
    if member is None:
        member = acting_member()
    if member is not None:
        allowed = member_books(member)
        book = getattr(member, "default_book", None)
        if book is not None and allowed.filter(pk=book.pk).exists():
            return book
        book = allowed.first()
        if book is not None:
            return book

    pinned = getattr(settings, "CURRENT_ACCOUNT_BOOK_ID", "") or ""
    if str(pinned).strip().isdigit():
        book = Book.objects.filter(pk=int(pinned)).first()
        if book:
            return book

    return Book.objects.order_by("id").first() or Book.objects.create(name="Main Book")


def member_books(member):
    """The books this member may work in, as a queryset.

    A superuser is assigned every book implicitly — an install's owner
    should not be able to lock themselves out of a ledger by forgetting a
    row — and everybody else gets exactly what has been assigned to them.

    Returns an empty queryset for no member, which is the honest answer:
    work nobody is doing belongs to nobody's book. Callers that need one
    anyway (cron, imports) go through get_default_book and land on
    CURRENT_ACCOUNT_BOOK_ID.
    """
    if member is None:
        return Book.objects.none()
    user = getattr(member, "user", None)
    if user is not None and user.is_superuser:
        return Book.objects.all().order_by("name")
    return member.books.all().order_by("name")


def member_can_use_book(member, book) -> bool:
    """Whether this member may see and act on this book."""
    if book is None:
        return False
    return member_books(member).filter(pk=book.pk).exists()


def brand_name_for(book=None) -> str:
    """The name a customer-facing document signs with.

    One resolver for invoices, order emails and packing lists so the
    three never disagree about who sent them. Pass the book the document
    belongs to (an Invoice has one); order-side documents have no book
    of their own, so they get the ledger's — the same book their money
    posts to.

    With no book at all it falls back to the brand profile's display name.
    It never raises: a document must still print on a database with no
    books.
    """
    if book is None:
        try:
            book = get_default_book()
        except Exception:
            book = None
    if book is not None:
        return book.effective_brand_name
    from erp.branding import brand
    from erp.nejum_credit import NEJUM_NAME
    return brand("BRAND_DISPLAY_NAME") or NEJUM_NAME


def house_address_lines(book=None) -> list:
    """The address a document prints under the name it signs with, line by
    line: its book's postal address (Book.address and the rest, in the
    reader's language), else the brand profile's. The book is resolved as
    brand_name_for resolves it, so the name and the address on a document
    are always the same business's."""
    if book is None:
        try:
            book = get_default_book()
        except Exception:
            book = None
    # The country alone is no address: every book has one, for its phones.
    if book is not None and (book.address or book.address_line2 or book.city or book.postal_code):
        from operating.cities import address_lines
        return address_lines(book)
    from erp.branding import brand
    return [line.strip() for line in (brand("BRAND_ADDRESS") or "").splitlines() if line.strip()]


def _resolve_currency(order=None) -> CurrencyCategory:
    """Pick a CurrencyCategory for new movements/current accounts.

    An order states what it is priced in (Order.currency), and that is what
    its receivable posts in. It used to state nothing: every order was
    taken to be dollars by a convention written down here and nowhere the
    operator could see, so a customer quoted in euros was billed in dollars
    and their balance moved by the wrong number. Orders raised before the
    column exists carry NULL, which still means dollars — that IS what they
    were entered as — so nothing about them changes.

    Falls back to whichever currency is marked "USD"/base, or the first row.
    """
    if order is not None and getattr(order, "currency_id", None):
        return order.currency
    base_code = "USD"
    cur = CurrencyCategory.objects.filter(code=base_code).first()
    if cur:
        return cur
    cur = CurrencyCategory.objects.filter(is_base_currency=True).first() \
        if hasattr(CurrencyCategory, "is_base_currency") else None
    return cur or CurrencyCategory.objects.first()


def new_customer_currency(book=None) -> CurrencyCategory:
    """The currency a book opens a new CUSTOMER account in.

    A customer owes in their account's currency, and every order raised
    against it is priced in that currency, so this decides what a branch
    charges in. Almaty keeps its books in dollars and charges in tenge:
    the two are separate settings. The book's trading currency
    (Book.effective_trading_currency), which is its reporting currency
    where it has not chosen another.
    """
    if book is None:
        return _resolve_currency()
    return book.effective_trading_currency or _resolve_currency()


# ---------------------------------------------------------------------------
# Current account resolution
# ---------------------------------------------------------------------------
def stamp_order_currency(order, account=None, *, save=True):
    """Give an order the currency it is priced in: its customer's own.

    Called once, when the order is raised — the currency is a fact about
    what was agreed, so a later change to the account's default must not
    reach back and restate orders already placed. `currency_rate` freezes
    what that currency was worth in base on the day, for the same reason:
    the ledger converts the receivable at the rate of the sale, not at
    today's.

    Does nothing when the account has no currency of its own, leaving the
    order NULL — which reads as dollars, the convention it would have been
    entered under anyway.
    """
    # Once only. An order already priced states what was agreed, and a
    # later call — a customer swapped on the order screen, a re-post, a
    # backfill — must not restate it: the prices on the lines would keep
    # their numbers while silently changing what those numbers mean.
    if order.currency_id:
        return order
    account = account or getattr(order, "current_account", None)
    currency = getattr(account, "default_currency", None)
    if currency is None:
        return order

    order.currency = currency
    # No rate yet, on purpose. An open order is a commitment, not a
    # receivable: what it is worth to the book is what it would be worth
    # today, so it follows the published rate until the order completes
    # and Order.freeze_billable_quantities stamps the rate it is recorded
    # at for good. See Order.rate_to_base.
    if save and order.pk:
        order.save(update_fields=["currency"])
    return order


class SplitCurrencyClash(ValueError):
    """An order split across books would end up in two currencies."""


def account_for(book, *, company=None, contact=None, currency=None):
    """A CRM record's account in `book`, or None — found, never made.

    A record holds one account per currency in a book. Given a currency,
    the account kept in it, when the record has one; otherwise (or with
    no currency given) its main account, the oldest — the one it had
    before it ever traded in a second currency. `currency` is a
    CurrencyCategory or its pk."""
    if company is not None:
        accounts = CurrentAccount.objects.filter(book=book, company=company)
    elif contact is not None:
        accounts = CurrentAccount.objects.filter(book=book, contact=contact)
    else:
        return None
    currency_id = getattr(currency, "pk", currency)
    if currency_id:
        in_currency = accounts.filter(default_currency_id=currency_id).order_by("pk").first()
        if in_currency is not None:
            return in_currency
    return accounts.order_by("pk").first()


def sibling_accounts(account):
    """The other accounts the same CRM record holds in the same book —
    one per currency. Empty for an account with no CRM link."""
    field = account.crm_link_field if account.crm_link_field in ("company", "contact") else None
    if field is None:
        return CurrentAccount.objects.none()
    return (CurrentAccount.objects
            .filter(book_id=account.book_id, is_active=True,
                    **{f"{field}_id": getattr(account, f"{field}_id")})
            .exclude(pk=account.pk)
            .select_related("default_currency")
            .order_by("pk"))


def existing_customer_account(*, book, company=None, contact=None, retail=False,
                              personally=False, currency=None):
    """The account a customer already has in `book`, or None — found, never
    made. Same precedence as get_or_create_current_account_for_order: the
    company (the contact's own company included, unless `personally`), then
    the contact; a retail order's is the book's shared retail account.
    With `currency`, the record's account in that currency if it has one
    (see account_for)."""
    if retail:
        return CurrentAccount.objects.filter(book=book, code=RETAIL_CURRENT_ACCOUNT_CODE).first()
    company = company or (getattr(contact, "company", None)
                          if contact and not personally else None)
    if company:
        return account_for(book, company=company, currency=currency)
    if contact:
        return account_for(book, contact=contact, currency=currency)
    return None


def _split_clash(account, currency):
    from django.utils.translation import gettext as _
    return SplitCurrencyClash(_(
        "%(account)s in %(book)s is in %(account_currency)s and already has "
        "transactions, but this order is in %(order_currency)s. An order split "
        "across books must be in one currency, so the %(book)s lines can't be "
        "added to it."
    ) % {
        "account": account.name, "book": account.book.name,
        "account_currency": account.default_currency.code,
        "order_currency": currency.code,
    })


def check_split_currency(account, currency):
    """Raise SplitCurrencyClash when `account` — the customer's account in
    another book of a split order — is in a different currency and can no
    longer change (it has transactions). An account that can still change
    is fine: align_split_account_currency moves it over when the half is
    settled. Checked before anything is written, so a split that cannot
    stand in one currency never starts."""
    if account is None or currency is None or account.default_currency_id == currency.pk:
        return
    if account.currency_is_locked:
        raise _split_clash(account, currency)


def align_split_account_currency(account, currency):
    """Put a split order's account in the order's currency.

    Every half of a split order is in ONE currency — the lead order's — so
    the halves' totals mean the same thing side by side and the customer is
    billed in the currency they were quoted in. An account made for the
    split (new ones default to dollars) or one never used is switched; one
    with transactions cannot be and raises SplitCurrencyClash, which the
    callers have already ruled out with check_split_currency."""
    if account is None or currency is None or account.default_currency_id == currency.pk:
        return account
    if account.currency_is_locked:
        raise _split_clash(account, currency)
    account.default_currency = currency
    account.save(update_fields=["default_currency"])
    return account


def split_lead_currency(accounts, lead_account=None):
    """The one currency a split order will be in: the lead order's account's,
    else — the customer has no account in the lead book yet — that of an
    account elsewhere that can no longer change (it would otherwise block
    the split for nothing), else any existing one, else dollars."""
    if lead_account is not None:
        return lead_account.default_currency
    others = [a for a in accounts if a is not None]
    for a in others:
        if a.currency_is_locked:
            return a.default_currency
    if others:
        return others[0].default_currency
    return _resolve_currency()


def get_or_create_current_account_for_order(order, *, member=None, book=None) -> CurrentAccount | None:
    """Find (or create) the current account for an order's customer.

    Resolution priority (per user spec):
      1. If the order's contact is tied to a company → use COMPANY's current
         account, unless the order says to charge the contact personally
         (order.charge_contact_personally, picked on the order form).
      2. Else if order.company → use that.
      3. Else if order.contact → use contact's current account.
      4. Else → return None (web_client / no customer = skip).

    A record holds one account per currency in a book: the order's
    currency picks the one kept in it, else the record's main account
    (account_for). Calling this again for the same customer reuses it.

    Pass `book` when the caller knows which one this order belongs to —
    an order split across books does, and each half must bill the account
    in ITS OWN book. Left off, the member's default book decides, which
    is right for the ordinary single-book order and wrong for a split.
    """
    contact = getattr(order, "contact", None)
    personally = getattr(order, "charge_contact_personally", False)
    company = getattr(order, "company", None) or (
        getattr(contact, "company", None) if contact and not personally else None
    )

    currency = getattr(order, "currency_id", None)
    if company:
        return get_or_create_current_account_for_company(
            company, member=member, book=book, currency=currency)

    if contact:
        return get_or_create_current_account_for_contact(
            contact, member=member, book=book, currency=currency)

    return None


def _crm_country(*records):
    """The billing country a new account starts with: the CRM record's
    own, else (for a contact) their company's, else blank. Blank, not
    "TR" — a customer in Athens is not in Turkey by default."""
    for record in records:
        country = (getattr(record, "country", "") or "").strip()
        if country:
            return country
    return ""


def get_or_create_current_account_for_contact(contact, *, member=None, book=None,
                                              currency=None) -> CurrentAccount:
    """Find (or create) the contact's current account — every B2B contact gets one
    so orders/invoices can post against it. Found with account_for: the one
    in `currency` if the contact has it, else their main one; made only when
    they have none in the book.

    Pass `book` when the caller already knows which one — a book-scoped
    page does, and must not silently create the account somewhere else
    because that happens to be the member's working book."""
    book = book or get_default_book(member)
    current_account = account_for(book, contact=contact, currency=currency)
    if current_account:
        return current_account
    return CurrentAccount.objects.create(
        book=book, contact=contact,
        name=getattr(contact, "name", "") or f"Contact #{contact.pk}",
        type="customer",
        billing_country=_crm_country(contact, getattr(contact, "company", None)),
        default_currency=new_customer_currency(book),
        created_by=member,
    )


def get_or_create_current_account_for_company(company, *, member=None, book=None,
                                              currency=None) -> CurrentAccount:
    """Find (or create) the company's current account — every B2B company gets one
    so orders/invoices can post against it. Found with account_for: the one
    in `currency` if the company has it, else its main one; made only when
    it has none in the book.

    Pass `book` when the caller already knows which one."""
    book = book or get_default_book(member)
    current_account = account_for(book, company=company, currency=currency)
    if current_account:
        return current_account
    return CurrentAccount.objects.create(
        book=book, company=company,
        name=getattr(company, "name", "") or f"Company #{company.pk}",
        type="customer",
        billing_country=_crm_country(company),
        default_currency=new_customer_currency(book),
        created_by=member,
    )


def _currency_by_code(code) -> CurrencyCategory:
    """Map a plain currency code string ("USD"/"TRY"/"EUR", any case) to
    a CurrencyCategory row, falling back to the base currency."""
    code = (code or "").strip()
    if code:
        cur = CurrencyCategory.objects.filter(code__iexact=code).first()
        if cur:
            return cur
    return _resolve_currency()


def create_purchase_invoice_for_intake(current_account, lines, *, member=None, user=None,
                                       invoice_date=None, invoice=None):
    """Turn a warehouse stock intake into a received PURCHASE invoice
    on the given current account.

    Takes the current account DIRECTLY rather than a crm.Supplier: the intake panel
    now picks the account staff actually keep the balance on, and most of
    those (imported from KARVEN) have no Supplier row to resolve through.

    `lines` = [{"description", "quantity", "unit", "unit_price",
                "currency", "product" (marketing.Product|None),
                "variant" (marketing.ProductVariant|None)}, ...]

    Creates Invoice(type="purchase", series="PUR") + one InvoiceItem per
    line (tax 0 — the entered price is what we owe), then issue()s it,
    which posts the CurrentAccountMovement(invoice_purchase, -total) with a source
    link so the current account statement row is clickable through to the invoice.
    `invoice` — an existing DRAFT purchase order being confirmed. Its number,
    order date and account are already settled, so only its lines are rebuilt
    (from what actually arrived) and its received date set before it is
    received — the supplier is charged on the day the goods came in. Safe to
    wipe its items first: a draft has no rolls pointing at them yet, which is
    exactly what makes the order editable right up to the moment it is
    confirmed.

    Returns the received Invoice.
    """
    from .models import Invoice, InvoiceItem

    # The invoice belongs in the book the account itself lives in — reading
    # the default book here would post the alım into a different ledger
    # than the balance it's supposed to move.
    book = current_account.book
    # The account's own currency, not lines[0]'s. Every line reaching here
    # has already been restated into it by convert_lines_to_currency.
    currency = _currency_by_code(invoice_currency_for(current_account))
    settings_obj = CurrentAccountSettings.for_book(book)
    mark_as_supplier(current_account)

    if invoice is not None:
        with transaction.atomic():
            invoice.items.all().delete()
            for i, line in enumerate(lines, start=1):
                InvoiceItem.objects.create(
                    invoice=invoice, line_no=i,
                    product=line.get("product"),
                    variant=line.get("variant"),
                    description=(line.get("description") or "")[:300],
                    quantity=line.get("quantity") or Decimal("0"),
                    unit=(line.get("unit") or "m")[:20],
                    unit_price=line.get("unit_price") or Decimal("0"),
                    discount_rate=Decimal("0"),
                    tax_rate=Decimal("0"),
                )
            # The order keeps the date it was placed on; the debt starts
            # today, when the goods are in, and its term runs from here.
            received = invoice_date or date.today()
            invoice.received_on = received
            invoice.due_date = received + timedelta(days=current_account.payment_term_days or 30)
            invoice.currency = currency
            invoice.save(update_fields=["received_on", "due_date", "currency", "updated_at"])
            invoice.recompute_totals(save=True)
            invoice.refresh_from_db()
            invoice.receive(user=user)
        return invoice

    with transaction.atomic():
        today = invoice_date or date.today()
        term_days = current_account.payment_term_days or 30
        inv = Invoice.objects.create(
            current_account=current_account, book=book,
            series="PUR",
            number=settings_obj.next_invoice_number(series="PUR"),
            type="purchase", status="ordered",
            date=today, received_on=today, due_date=today + timedelta(days=term_days),
            currency=currency,
            created_by=member,
        )
        for i, line in enumerate(lines, start=1):
            InvoiceItem.objects.create(
                invoice=inv, line_no=i,
                product=line.get("product"),
                variant=line.get("variant"),
                description=(line.get("description") or "")[:300],
                quantity=line.get("quantity") or Decimal("0"),
                unit=(line.get("unit") or "m")[:20],
                unit_price=line.get("unit_price") or Decimal("0"),
                discount_rate=Decimal("0"),
                tax_rate=Decimal("0"),
            )
        # InvoiceItem.save computes per-line amounts; roll them up, then
        # refresh the instance so issue() posts the real total (the
        # .update() in recompute_totals doesn't touch our in-memory obj).
        inv.recompute_totals(save=True)
        inv.refresh_from_db()
        inv.receive(user=user)
    return inv


def sync_purchase_invoice_items(invoice, line_updates, *, member=None):
    """Apply an edit-diff to a purchase invoice's items IN PLACE.

    Never deletes and recreates `InvoiceItem` rows — that's exactly what the
    generic invoice editor does, and because `WarehouseProductItem.
    purchase_invoice_item` is SET_NULL, that wipe+recreate silently orphans
    the roll↔invoice-item traceability link every time. This updates
    existing items in place and only ever CREATEs a row for a genuinely new
    line, so existing roll links on unchanged/updated lines are never
    touched.

    `line_updates` — one dict per surviving/new purchase line:
      {"invoice_item_id": <id> | None,      # None → brand-new line
       "product": marketing.Product | None, # optional on an existing line
       "variant": marketing.ProductVariant | None,
       "description": str, "unit": str, "unit_price": Decimal,
       "quantity": Decimal,                 # what the line bills — the caller
                                             # moves it only by the roll changes
                                             # the edit itself made
       "new_roll_ids": [int, ...]}          # rolls to backfill onto this item

    A line whose resulting quantity is 0 (every stock item removed, nothing added
    back) has its InvoiceItem deleted outright — no $0 ghost lines; its
    `post_delete` signal recomputes the invoice total for free.

    Returns the invoice, refreshed with final totals.
    """
    from operating.models import WarehouseProductItem
    from .models import InvoiceItem

    existing_items = {it.pk: it for it in invoice.items.all()}
    next_line_no = max((it.line_no for it in existing_items.values()), default=0) + 1

    for line in line_updates:
        item_id = line.get("invoice_item_id")
        qty = line.get("quantity") or Decimal("0")
        new_roll_ids = line.get("new_roll_ids") or []

        if item_id:
            item = existing_items.get(item_id)
            if item is None:
                continue  # defensive — shouldn't happen, caller owns validation
            if qty <= 0 and not new_roll_ids:
                item.delete()
                continue
            item.quantity = qty
            # Only when the caller says: a line whose rolls moved to another
            # variant is a line of that variant now.
            if "product" in line:
                item.product = line["product"]
            if "variant" in line:
                item.variant = line["variant"]
            if line.get("unit_price") is not None:
                item.unit_price = line["unit_price"]
            if line.get("unit"):
                item.unit = line["unit"][:20]
            if line.get("description"):
                item.description = line["description"][:300]
            item.save()
            if new_roll_ids:
                WarehouseProductItem.objects.filter(pk__in=new_roll_ids).update(
                    purchase_invoice_item=item
                )
        else:
            if qty <= 0:
                continue
            item = InvoiceItem.objects.create(
                invoice=invoice, line_no=next_line_no,
                product=line.get("product"), variant=line.get("variant"),
                description=(line.get("description") or "")[:300],
                quantity=qty, unit=(line.get("unit") or "m")[:20],
                unit_price=line.get("unit_price") or Decimal("0"),
                discount_rate=Decimal("0"), tax_rate=Decimal("0"),
            )
            next_line_no += 1
            if new_roll_ids:
                WarehouseProductItem.objects.filter(pk__in=new_roll_ids).update(
                    purchase_invoice_item=item
                )

    invoice.recompute_totals(save=True)
    invoice.refresh_from_db()
    return invoice


def _invoice_line_desc(order_item):
    """How an order line is named on the invoice.

    Names the VARIANT, not just the base product — staff can't tell
    "2086 [KZL000344]" apart; "2086 — GÜMÜŞ A.BEYAZ [KZL000344]" they
    can. Same labeling as the order screens. Used by the order invoice
    (invoice_doc.build_order_doc).
    """
    it = order_item
    desc = ""
    if getattr(it, "product_variant_id", None) and it.product_variant:
        label = None
        try:
            from operating.views import _order_item_variant_label
            label = _order_item_variant_label(it)
        except Exception:
            label = None
        title = (it.product.title or "") if getattr(it, "product_id", None) else ""
        sku = it.product_variant.variant_sku or ""
        base = f"{title} — {label}" if (title and label) else (label or title)
        desc = f"{base} [{sku}]" if sku else base
    elif getattr(it, "product_id", None) and it.product:
        desc = it.product.title
    return (desc or "Item")[:300]


class MixedCurrencyError(Exception):
    """A line needs converting and there is no rate to do it with."""


def invoice_currency_for(current_account):
    """What an alım to this account is denominated in: what we owe THEM.

    Their own default currency, falling back to the book's base when an
    account has never been given one.
    """
    from django.conf import settings as _s
    code = getattr(getattr(current_account, "default_currency", None), "code", "") or ""
    return (code or getattr(_s, "BASE_CURRENCY_CODE", "USD")).upper()


def convert_lines_to_currency(lines, target_code, rates=None, *, on_date=None):
    """Restate every line in `target_code`, at the rate the receipt supplied.

    An invoice carries ONE currency. Lines used to be handed over in
    whatever each was priced in, and create_purchase_invoice_for_intake
    took the FIRST line's currency and summed the rest into it untouched —
    so a delivery priced part in dollars and part in lira was billed as
    though ₺100 were $100. Silently, with no conversion and no warning.

    `rates` maps a line currency to its rate INTO target_code, as typed on
    the receipt. Anything not given falls back to the published rate for
    the date. A line that needs converting and has NEITHER raises, because
    the one thing that must not happen here is a number being carried
    across a currency boundary as if it were already in the right one.

    The original price and its rate are appended to the line's description:
    it is the only place the converted figure can be checked back against
    what was actually agreed.
    """
    from decimal import Decimal as _D
    target = (target_code or "").upper()
    rates = {(k or "").upper(): v for k, v in (rates or {}).items()}
    out = []
    for line in lines:
        code = (line.get("currency") or target).upper()
        price = line.get("unit_price") or _D("0")
        if code == target or not price:
            out.append({**line, "currency": target})
            continue
        rate = rates.get(code)
        if rate in (None, ""):
            from accounting.services import get_exchange_rate
            rate = get_exchange_rate(code, target, on_date=on_date)
        try:
            rate = _D(str(rate)) if rate not in (None, "") else None
        except Exception:
            rate = None
        if not rate or rate <= 0:
            raise MixedCurrencyError(
                f"{code} → {target}: no rate for this receipt's date. "
                f"Enter one on the form, or price the line in {target}."
            )
        # NOT to cents. This is a UNIT price and the line multiplies it by
        # meters, so a cent rounded off here comes back multiplied — TRY
        # 100.00/m at 0.02077833 held as $2.08 billed $913.95 for a line
        # whose true cost was $913.00. InvoiceItem.unit_price carries six
        # decimals for exactly this, and InvoiceItem.compute() rounds the
        # LINE to cents, which is where rounding belongs.
        converted = (price * rate).quantize(_D("0.000001"))
        note = f" ({price} {code} @ {rate.normalize()})"
        out.append({
            **line,
            "unit_price": converted,
            "currency": target,
            "description": ((line.get("description") or "") + note)[:300],
        })
    return out


def mark_as_supplier(current_account):
    """An account we have bought from is a supplier, and its type should say so.

    Buying does not stop someone being a customer — a mill that weaves for
    us and buys our seconds is both, which is why "both" is already a type
    and already has a badge on the account page. So a customer is PROMOTED
    rather than reclassified; only an account that is neither yet becomes a
    plain supplier.

    Staff is left alone deliberately. A staff account settles expenses on
    the book's behalf, and turning a colleague into a vendor because one
    receipt was posted through them is a classification nobody asked for.
    So is one of our own books: goods transferred in from it arrive on a
    purchase, and it is still not a supplier.

    Returns True when the type actually moved.
    """
    if current_account is None or not current_account.pk:
        return False
    current = (current_account.type or "").strip()
    if current in ("supplier", "both", "staff", "intercompany"):
        return False
    new_type = "both" if current == "customer" else "supplier"
    current_account.type = new_type
    current_account.save(update_fields=["type"])
    return True


# ---------------------------------------------------------------------------
# Movements — keep the order ↔ movement mapping atomic + idempotent.
# ---------------------------------------------------------------------------
# The statuses in which an order's goods are the customer's: a sale. The
# same set operating.views_warehouse.SHIPPED_CLASS names, repeated rather
# than imported because operating imports this module.
SOLD_STATUSES = frozenset({"shipped", "in_transit", "out_for_delivery", "delivered"})

# What an order writes on its customer's account: a sale each time it
# ships, a reversal each time one of those is taken back.
ORDER_MOVEMENT_TYPES = ("order_sale", "return_sale")


def _order_movements(order):
    """Every sale and reversal this order has written, oldest first.

    Uses CurrentAccountMovement's generic source FK so we can look the rows
    up without storing a pointer on Order itself.
    """
    if not order or not order.pk:
        return CurrentAccountMovement.objects.none()
    ct = ContentType.objects.get_for_model(order.__class__)
    return CurrentAccountMovement.objects.filter(
        source_type=ct, source_id=order.pk, movement_type__in=ORDER_MOVEMENT_TYPES,
    ).order_by("pk")


def _order_movement(order):
    """The sale that is standing — the last row written, when it is a sale.

    None when the order never shipped, or when its last sale was taken
    back: sales and reversals alternate, so the last row says which state
    the order is in.
    """
    last = _order_movements(order).last()
    return last if last is not None and last.movement_type == "order_sale" else None


def _delete_movement(movement):
    if movement is None:
        return
    current_account = movement.current_account
    movement.delete()
    current_account.recompute_balance(save=True)


def _reverse_sale(order, sale, *, member=None):
    """Take `sale` back: dated today, or gone if it was only written today.

    A sale from an earlier day stays where it is and its exact negative is
    written beside it — same currency, same rate, same base value — so the
    pair nets to nothing in either currency, and the month the sale landed
    in reads the same as it did before. One written today is deleted
    instead: a click undone the same day is a mistake, and nothing can
    have been reported or closed on it yet.
    """
    if sale.date >= timezone.localdate():
        _delete_movement(sale)
        return None
    returned = getattr(order, "status", "") == "returned"
    ret = CurrentAccountMovement(
        movement_type="return_sale",
        source_type=ContentType.objects.get_for_model(order.__class__),
        source_id=order.pk,
        date=timezone.localdate(),
        created_by=member,
        current_account=sale.current_account,
        book=sale.book,
        amount=-sale.amount,
        currency=sale.currency,
        exchange_rate=sale.exchange_rate,
        # Set explicitly: save() derives it only when empty, and would
        # convert at today's rate instead of the one the sale was booked at.
        amount_base=-sale.amount_base,
        description=(f"Return of order #{order.pk}" if returned
                     else f"Order #{order.pk} reopened"),
        reference=sale.reference,
    )
    ret.save()
    return ret


def _follow_customer(order, current_account):
    """Move every row of this order onto the account it now belongs to.

    A corrected customer changes who the order was sold to, not when:
    each row keeps its date, so no month gains or loses the sale.
    """
    moved_from = set()
    for mv in _order_movements(order).exclude(current_account=current_account):
        moved_from.add(mv.current_account)
        mv.current_account = current_account
        mv.book = current_account.book
        mv.save()
    for previous in moved_from:
        previous.recompute_balance(save=True)


@transaction.atomic
def post_order_movement(order, *, member=None):
    """Make the customer's account say what this order is worth to it.

    An order is a sale once it SHIPS, not when it is written: until the
    goods leave, the customer owes nothing, and a sale booked at order
    time put revenue in 4000 weeks before its cost reached 5000.

    Once written, the order's rows are only ever added to, never moved:

      * shipping writes an order_sale — a debit on the customer, + the
        order total — dated that day;
      * leaving the shipped statuses (reopened, returned) takes the
        standing sale back with a return_sale dated that day, or deletes
        it if it was written today (_reverse_sale);
      * shipping again writes a new sale, dated that day.

    So a sale stays in the month it shipped, as its cost does in 5000 —
    stock is cut and restored the same way. An order that went out,
    came back and went out again reads sale, return, sale.

    The amount is order.billable_value() — see Order.billed_line_quantities
    for how shipping freezes it. Every caller (item edits, packing scans,
    customer changes, goods arriving, shipping itself) funnels through
    here; on an open order all but shipping are a no-op, and after
    shipping they keep the standing sale's amount right, e.g. a delivery
    charge added once the goods are out. A later edit keeps the sale's
    date.
    """
    if not order or not order.pk:
        return None

    current_account = order.current_account
    if not current_account:
        return None

    _follow_customer(order, current_account)

    # The order total — see Order.billable_value().
    try:
        total = Decimal(str(order.billable_value() or 0))
    except Exception:
        total = Decimal("0")

    existing = _order_movement(order)

    # Goods bought from a supplier for this order and not received yet
    # mean nothing has been sold; completion refuses until they are in
    # (apply_order_status_change), and this holds the same line for any
    # caller that gets here first.
    if total <= 0 or getattr(order, "status", "") not in SOLD_STATUSES \
            or order.billing_waits_for_goods():
        if existing:
            _reverse_sale(order, existing, member=member)
        return None

    # The movement lives with the account it posts to, not with whoever
    # happens to be saving the order — a receivable in one book against
    # an account in another does not add up in either.
    book = current_account.book
    currency = _resolve_currency(order)
    ref = order.order_number or f"ORD-{order.pk}"
    desc = f"Order #{order.pk}"

    if existing:
        # Update in place — keeps the movement's id and date.
        existing.amount = total
        existing.currency = currency
        existing.description = desc
        existing.reference = ref
        # Force amount_base recompute on save.
        existing.amount_base = Decimal("0")
        existing.save()
        return existing

    return CurrentAccountMovement.objects.create(
        current_account=current_account,
        book=book,
        date=timezone.localdate(),
        amount=total,
        currency=currency,
        movement_type="order_sale",
        source_type=ContentType.objects.get_for_model(order.__class__),
        source_id=order.pk,
        description=desc,
        reference=ref,
        created_by=member,
    )


def reverse_order_movement(order):
    """Delete every row this order wrote on a current account — for an order
    being deleted, or one whose customer is cleared, where no account is
    left to carry them."""
    for mv in list(_order_movements(order)):
        _delete_movement(mv)


# ---------------------------------------------------------------------------
# Perakende (retail) — anonymous walk-in sales.
#
# Retail orders have no contact/company, so get_or_create_current_account_for_order
# returns None and their revenue would vanish from the books entirely.
# Instead they all post to ONE shared system current account ("Perakende
# Satışları") when the order COMPLETES (moves to shipped): the sale
# movement, and nothing else.
#
# Completion used to also auto-collect the total, so the account netted
# to ~0 and read as a revenue journal. It double-collected any sale
# somebody had already recorded a collection for by hand — see
# post_retail_order_financials — and the automatic leg was removed
# rather than patched: retail collections are now entered by whoever
# took the money, like every other account's. The account therefore
# carries a real receivable, and a retail sale is only closed out once
# a collection is recorded against it.
#
# That current account IS the retail record — there is no second copy. Completion
# used to also mirror the sale into a separate "Perakende" accounting
# Book (EquityRevenue + its own till), which meant every walk-in sale
# was written twice in two places that could and did drift apart. The
# book, its till and its revenue rows were removed; read retail off the
# PERAKENDE current account and its statement.
# ---------------------------------------------------------------------------
RETAIL_CURRENT_ACCOUNT_CODE = "PERAKENDE"
# The description those historical auto-collections carry. They were
# written in Turkish and migration 0097 restated them in English;
# this prefix has to keep matching whatever is in the column, so the
# two move together and neither is edited alone.
_RETAIL_AUTO_DESC = "Retail automatic collection"


def get_or_create_retail_current_account(member=None, book=None) -> CurrentAccount:
    """The shared current account retail orders post to — one per book,
    since a book is a business and the counter takings of two businesses
    are not one pile of money. `book` names it explicitly for a caller
    that knows (a split order does); otherwise the member's default
    book decides, as it always has."""
    book = book or get_default_book(member)
    current_account = CurrentAccount.objects.filter(book=book, code=RETAIL_CURRENT_ACCOUNT_CODE).first()
    if current_account:
        return current_account
    return CurrentAccount.objects.create(
        book=book, code=RETAIL_CURRENT_ACCOUNT_CODE, name="Retail Sales",
        # "other", not "customer": the counter is not a customer, it is
        # where anonymous walk-in sales land. Typing it as a customer put
        # it in the customer tab and made the account page ask which CRM
        # record it stands for — a question it will never have an answer
        # to. "other" is the ledger's word for an account that stands
        # alone by design; ACC-061, the inter-company position on Ergene,
        # is the same kind of thing.
        # The counter takes what the business is paid in: tenge at a
        # branch that trades in tenge (Book.effective_trading_currency).
        type="other", default_currency=new_customer_currency(book),
        # English, like every other row this code writes: the database
        # records what happened, the interface translates it. See
        # migration 0096, which renamed the row already out there.
        notes="System account — anonymous retail sales are posted here automatically.",
        created_by=member,
    )


def post_retail_order_financials(order, user=None):
    """Completion posting for a retail order: attach the shared retail
    current account and post the order_sale movement. Idempotent — post_order_movement
    checks its own marker, so a re-ship after an un-ship writes nothing new.

    Collections are NOT posted here. Retail used to auto-collect the
    order total on completion so the account would net to ~0 and read as
    a revenue journal. It decided how much had already been collected by
    looking for payments whose `notes` was exactly "ORD-<pk>" — a tag only
    it ever wrote — so a collection entered by hand was invisible to it
    and the whole total got taken a second time. ORD-286 was collected
    57.00 by hand at 12:19 and another 57.01 automatically at 12:20,
    leaving the shared account reading "we owe the customer 57.01"; the
    cancelled TAH-015/016, TAH-017/018 and TAH-034/035 pairs on that
    statement are older instances of the same thing, cleaned up by hand.

    Retail collections are now recorded like every other account's: by
    the person who took the money. The consequence is deliberate — the
    PERAKENDE account no longer nets to zero on its own, and carries a
    real receivable until each sale is collected against.
    """
    member = getattr(user, "member", None) if user else None
    total = Decimal(str(order.billable_value() or 0))
    if total <= 0:
        return

    current_account = get_or_create_retail_current_account(member=member)
    if order.current_account_id != current_account.pk:
        order.current_account = current_account
        order.save(update_fields=["current_account", "updated_at"])
    post_order_movement(order, member=member)


def reverse_retail_order_financials(order, user=None):
    """Undo post_retail_order_financials when a retail order leaves the
    shipped state (reopened / returned): take the sale back, the same way
    any order's is (post_order_movement).

    Collections are left alone — every one of them is now somebody's
    hand-entered record of money that actually changed hands, and un-
    shipping an order does not un-receive it. Historical AUTO collections
    are still cleaned up, so un-shipping an order shipped before this
    change still reverses cleanly.
    """
    from .models import Payment

    post_order_movement(order, member=getattr(user, "member", None) if user else None)

    # The order already carries the retail current account that
    # post_retail_order_financials attached; ask it rather than guessing
    # which book to look in. A wrong guess found no account and silently
    # reversed nothing, leaving the collections standing on an un-shipped
    # order.
    current_account = order.current_account if order.current_account_id else None
    if current_account and current_account.code == RETAIL_CURRENT_ACCOUNT_CODE:
        for pay in Payment.objects.filter(
                current_account=current_account, type="collection", status="confirmed",
                notes=f"ORD-{order.pk}",
                description__startswith=_RETAIL_AUTO_DESC):
            pay.cancel(user=user, reason="Order shipment cancelled")


# ---------------------------------------------------------------------------
# What a foreign-currency record converted at
# ---------------------------------------------------------------------------
def conversion_facts(obj):
    """The rate a record converted at and what it came to in base currency.

    Returns None when there is nothing worth stating — the record is
    already in the base currency, so a rate of 1 beside a repeated figure
    tells the reader nothing.

    The figures are read from the LEDGER ROW the record posted wherever
    there is one, not from the record's own fields. The row is what
    actually moved the balance, and the two genuinely can differ: a draft
    has posted nothing yet, and a rate corrected on a confirmed document
    only reaches the balance when it is resynced. Showing the document's
    intention while the ledger holds another number is how a page comes to
    disagree with the statement it is describing.

    Every model that carries money in a currency is handled by shape
    rather than by name, so a new one needs no change here:
      * a posted-movement link  → ask the movement (Payment, Invoice)
      * amount_base             → CurrentAccountMovement
      * amount_in_base_currency → CashTransactionEntry
      * an exchange_rate alone  → compute, and say it is not posted yet
    """
    if obj is None:
        return None

    base_code = getattr(settings, "BASE_CURRENCY_CODE", "USD")
    currency = getattr(obj, "currency", None)
    if currency is None or getattr(currency, "code", None) == base_code:
        return None

    from accounting.models import CurrencyCategory
    base = CurrencyCategory.objects.filter(code=base_code).first()

    def facts(rate, base_amount, posted):
        if rate is None:
            return None
        return {
            "currency": currency,
            "rate": Decimal(str(rate)),
            "base_amount": base_amount,
            "base_code": base_code,
            "base_symbol": (base.symbol if base else "") or base_code,
            # False means the figure is what the ledger holds; True means
            # it is what this record would post if it were.
            "pending": posted is False,
        }

    # A document that posted a ledger row — the row is the authority.
    movement = getattr(obj, "posted_movement", None)
    if movement is not None:
        return facts(movement.exchange_rate, movement.amount_base, True)

    # The ledger rows themselves.
    if getattr(obj, "amount_base", None) is not None and hasattr(obj, "exchange_rate"):
        return facts(obj.exchange_rate, obj.amount_base, True)
    if getattr(obj, "amount_in_base_currency", None) is not None:
        return facts(obj.exchange_rate, obj.amount_in_base_currency, True)

    # Nothing posted yet. Say what it would convert at, and mark it so the
    # page can word it as a projection rather than a fact.
    rate = getattr(obj, "exchange_rate", None)
    amount = getattr(obj, "amount", None)
    if not rate:
        from accounting.services import get_exchange_rate
        rate = get_exchange_rate(
            currency.code, base_code, on_date=getattr(obj, "date", None)
        )
    if not rate:
        return None
    base_amount = None
    if amount is not None:
        base_amount = (Decimal(amount) * Decimal(str(rate))).quantize(Decimal("0.01"))
    return facts(rate, base_amount, False)


# ---------------------------------------------------------------------------
# One customer, several books — the combined statement.
# ---------------------------------------------------------------------------
def combined_statement(accounts):
    """Several of one customer's accounts read as a single statement.

    A customer holds at most one account per book and currency, and which book an
    order shipped from is our arrangement rather than theirs: Tatyana
    Varşova holds one account in Laleli and another, under a different
    code, in Ergene, is owed money by one and owes money to the other,
    and has never been told either code.
    Asked what she owes, the two statements answer 756.70 and -529.66 and
    neither is the number. This merges them into the one that is.

    Summing across books is sound because `amount_base` is normalised to
    settings.BASE_CURRENCY_CODE — one currency for the whole deployment,
    not the per-book `Book.base_currency` — so every row is already in the
    same money. See CurrentAccountMovement.save.

    Rows come back oldest-first with a running balance, because that is
    the only order in which a running balance can be computed: each row's
    figure is everything before it plus itself. Reading order is the
    caller's choice, made after the walk.

    `.live()` is the same rule CurrentAccount.recompute_balance sums by,
    so a combined statement closes on the sum of the accounts' balances by
    construction rather than by argument.
    """
    accounts = list(accounts)
    movements = list(
        CurrentAccountMovement.objects.live()
        .filter(current_account__in=accounts)
        .select_related("currency", "current_account")
        .order_by("date", "id")
    )
    currency, own = statement_in_own_currency(accounts, movements)

    rows = []
    running = Decimal("0.00")
    debit = Decimal("0.00")
    credit = Decimal("0.00")
    for mv in movements:
        if own is None:
            amount, rate = mv.amount_base, None
        elif mv.pk in own:
            amount, rate = own[mv.pk]
        else:
            # An FX revaluation: what the balance is worth to the book,
            # not what the customer owes — nothing to print to them.
            continue
        running += amount
        rows.append({"mv": mv, "amount": amount, "own_rate": rate,
                     "balance_after": running})
        # Debit and credit are the statement's own figures, like the
        # balance beside them: a statement that added a TRY debit to a
        # USD one would foot to a number that is not money.
        if amount > 0:
            debit += amount
        else:
            credit += abs(amount)

    return {
        "accounts": accounts,
        "rows": rows,
        "debit_total": debit,
        "credit_total": credit,
        "closing": running,
        "currency": currency,
        "currency_symbol": statement_currency_symbol(currency),
    }


def statement_in_own_currency(accounts, movements):
    """`movements` in the one currency every account in `accounts` keeps.

    Returns (currency, {movement pk: (amount, rate)}) — each figure from
    CurrentAccount.in_own_currency, the rule the account page already
    reads its balance by — or (None, None) when the statement has to stay
    in the base currency: an account kept in base, accounts kept in
    different currencies (nothing to add a lira row to a euro one in), or
    a row whose rate cannot be had, since a total with a row missing from
    it would be wrong.

    FX revaluations get no figure, as in own_currency_balance: they are a
    base-side entry and the customer owes nothing by them.
    """
    accounts = list(accounts)
    currencies = {a.own_currency for a in accounts}
    if len(currencies) != 1 or None in currencies:
        return None, None
    by_pk = {a.pk: a for a in accounts}
    amounts = {}
    for mv in movements:
        if mv.movement_type == "fx_adjustment":
            continue
        amount, rate = by_pk[mv.current_account_id].in_own_currency(mv)
        if amount is None:
            return None, None
        amounts[mv.pk] = (amount, rate)
    return currencies.pop(), amounts


def statement_currency_symbol(currency):
    """The symbol a statement's figures print with: `currency`'s, else base."""
    if currency is None:
        return _base_currency_symbol()
    return currency.symbol or currency.code
