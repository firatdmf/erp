"""A CRM record holds one account per book per currency.

Plaza's lira-and-dollar account and its euro one are the same company;
before this, the euro account had to stand unlinked (or on a second CRM
record) because a record could hold only one account in a book. Now each
currency gets its own account under the one record, lookups pick the
account in the deal's currency, and the payment form offers to move a
payment onto the account kept in the currency being paid.
"""
from decimal import Decimal
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount
from accounting.services_accounts import (
    account_for, existing_customer_account, get_or_create_current_account_for_order,
    sibling_accounts,
)
from crm.models import Company, Contact


class _Base(TestCase):
    def setUp(self):
        self.usd = CurrencyCategory.objects.get_or_create(
            code="USD", defaults={"name": "US Dollar", "symbol": "$"})[0]
        self.eur = CurrencyCategory.objects.get_or_create(
            code="EUR", defaults={"name": "Euro", "symbol": "€"})[0]
        self.book = Book.objects.create(name="Laleli Fabric")
        self.user = get_user_model().objects.create_user(username="ledger", password="pw")
        self.member = self.user.member
        self.member.books.set([self.book])
        self.member.default_book = self.book
        self.member.save(update_fields=["default_book"])
        self.client.force_login(self.user)
        self.company = Company.objects.create(name="Plaza HQ")
        self.dollars = CurrentAccount.objects.create(
            book=self.book, name="Plaza HQ", company=self.company,
            default_currency=self.usd, type="customer")


class OneAccountPerCurrency(_Base):
    def test_a_second_currency_is_a_second_account(self):
        euros = CurrentAccount.objects.create(
            book=self.book, name="Plaza HQ", company=self.company,
            default_currency=self.eur, type="customer")
        self.assertEqual(set(CurrentAccount.objects.filter(company=self.company)),
                         {self.dollars, euros})

    def test_two_in_the_same_currency_are_refused(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            CurrentAccount.objects.create(
                book=self.book, name="Plaza HQ", company=self.company,
                default_currency=self.usd, type="customer")

    def test_a_contact_too(self):
        contact = Contact.objects.create(name="Mehmet")
        CurrentAccount.objects.create(book=self.book, name="Mehmet", contact=contact,
                                      default_currency=self.usd)
        CurrentAccount.objects.create(book=self.book, name="Mehmet", contact=contact,
                                      default_currency=self.eur)
        with self.assertRaises(IntegrityError), transaction.atomic():
            CurrentAccount.objects.create(book=self.book, name="Mehmet", contact=contact,
                                          default_currency=self.eur)


class LookupsPickByCurrency(_Base):
    def setUp(self):
        super().setUp()
        self.euros = CurrentAccount.objects.create(
            book=self.book, name="Plaza HQ", company=self.company,
            default_currency=self.eur, type="customer")

    def test_the_account_in_the_currency_asked_for(self):
        self.assertEqual(account_for(self.book, company=self.company, currency=self.eur), self.euros)
        self.assertEqual(account_for(self.book, company=self.company, currency=self.eur.pk), self.euros)

    def test_the_main_account_without_a_currency_or_without_one_in_it(self):
        lira = CurrencyCategory.objects.get_or_create(
            code="TRY", defaults={"name": "Turkish Lira", "symbol": "₺"})[0]
        self.assertEqual(account_for(self.book, company=self.company), self.dollars)
        self.assertEqual(account_for(self.book, company=self.company, currency=lira), self.dollars)

    def test_nothing_for_a_record_with_no_account(self):
        other = Company.objects.create(name="Nobody")
        self.assertIsNone(account_for(self.book, company=other, currency=self.eur))

    def test_a_euro_order_bills_the_euro_account(self):
        order = SimpleNamespace(contact=None, company=self.company,
                                charge_contact_personally=False, currency_id=self.eur.pk)
        self.assertEqual(get_or_create_current_account_for_order(order, book=self.book), self.euros)
        order.currency_id = self.usd.pk
        self.assertEqual(get_or_create_current_account_for_order(order, book=self.book), self.dollars)
        self.assertEqual(CurrentAccount.objects.filter(company=self.company).count(), 2)

    def test_a_contact_under_the_company_reaches_its_euro_account(self):
        contact = Contact.objects.create(name="Plaza clerk", company=self.company)
        self.assertEqual(
            existing_customer_account(book=self.book, contact=contact, currency=self.eur),
            self.euros)

    def test_siblings_are_the_other_currencies(self):
        self.assertEqual(list(sibling_accounts(self.dollars)), [self.euros])
        self.assertEqual(list(sibling_accounts(self.euros)), [self.dollars])
        loose = CurrentAccount.objects.create(book=self.book, name="Loose",
                                              default_currency=self.usd)
        self.assertEqual(list(sibling_accounts(loose)), [])


class CreateAndLinkScreens(_Base):
    def _create(self, **post):
        data = {"entity_type": "company", "name": "Plaza HQ",
                "default_currency": self.eur.pk,
                "link_kind": "company", "link_id": self.company.pk}
        data.update(post)
        return self.client.post(reverse("accounts:create", kwargs={"book_id": self.book.pk}), data)

    def test_a_record_with_a_dollar_account_gets_a_euro_one(self):
        r = self._create(tax_number="123")
        euros = CurrentAccount.objects.get(company=self.company, default_currency=self.eur)
        self.assertRedirects(r, reverse("accounts:detail", args=[euros.pk]),
                             fetch_redirect_response=False)
        self.assertEqual(euros.tax_number, "123")
        self.dollars.refresh_from_db()
        self.assertEqual(self.dollars.default_currency, self.usd)
        self.assertEqual(self.dollars.tax_number, "")

    def test_the_search_frees_a_record_held_only_in_another_currency(self):
        url = reverse("accounts:create_crm_search", kwargs={"book_id": self.book.pk})
        row = self.client.get(url, {"q": "plaza", "currency": self.eur.pk}).json()["results"][0]
        self.assertIsNone(row["taken"])
        row = self.client.get(url, {"q": "plaza", "currency": self.usd.pk}).json()["results"][0]
        self.assertEqual(row["taken"]["code"], self.dollars.code)

    def test_an_unlinked_euro_account_can_join_the_record(self):
        euros = CurrentAccount.objects.create(book=self.book, name="Plaza HQ (EUR)",
                                              default_currency=self.eur)
        search = self.client.get(reverse("accounts:crm_search", args=[euros.pk]),
                                 {"q": "plaza"}).json()["results"]
        self.assertIsNone(next(r for r in search if r["kind"] == "company")["taken"])
        self.client.post(reverse("accounts:crm_link", args=[euros.pk]),
                         {"action": "attach", "kind": "company", "id": self.company.pk})
        euros.refresh_from_db()
        self.assertEqual(euros.company_id, self.company.pk)

    def test_an_edit_cannot_move_an_account_onto_a_siblings_currency(self):
        euros = CurrentAccount.objects.create(book=self.book, name="Plaza HQ",
                                              company=self.company, default_currency=self.eur)
        self.client.post(reverse("accounts:edit", args=[euros.pk]),
                         {"name": "Plaza HQ", "type": "customer",
                          "default_currency": self.usd.pk, "is_active": "on"})
        euros.refresh_from_db()
        self.assertEqual(euros.default_currency, self.eur)


class PaymentFormSuggestsTheOtherAccount(_Base):
    def setUp(self):
        super().setUp()
        self.euros = CurrentAccount.objects.create(
            book=self.book, name="Plaza HQ", company=self.company,
            default_currency=self.eur, type="customer")
        self.url = reverse("accounts:payment_create", kwargs={"book_id": self.book.pk})

    def test_the_form_knows_the_euro_account(self):
        r = self.client.get(self.url, {"account": self.dollars.pk})
        self.assertEqual(r.status_code, 200)
        import json
        siblings = json.loads(r.context["sibling_accounts"])
        self.assertEqual(siblings[str(self.eur.pk)]["code"], self.euros.code)
        self.assertIn(f"?account={self.euros.pk}", siblings[str(self.eur.pk)]["url"])
        self.assertContains(r, 'id="siblingHint"')

    def test_switching_keeps_what_was_typed(self):
        r = self.client.get(self.url, {
            "account": self.euros.pk, "type": "collection", "method": "bank_transfer",
            "date": "2026-12-20", "amount": "1250.50", "currency": self.eur.pk,
            "description": "Euroland via Plaza", "notes": "moved"})
        self.assertEqual(r.context["draft"], {
            "method": "bank_transfer", "date": "2026-12-20", "amount": "1250.50",
            "currency": self.eur.pk, "description": "Euroland via Plaza", "notes": "moved"})
        self.assertContains(r, 'value="1250.50"')
        self.assertContains(r, 'value="2026-12-20"')
        self.assertContains(r, 'value="Euroland via Plaza"')

    def test_nonsense_in_the_address_is_dropped(self):
        r = self.client.get(self.url, {"account": self.euros.pk, "amount": "-5",
                                       "date": "yesterday", "method": "gold",
                                       "currency": "x"})
        self.assertEqual(r.context["draft"], {})

    def test_an_account_with_no_siblings_offers_nothing(self):
        loose = CurrentAccount.objects.create(book=self.book, name="Loose",
                                              default_currency=self.usd)
        r = self.client.get(self.url, {"account": loose.pk})
        self.assertEqual(r.context["sibling_accounts"], "{}")
        self.assertEqual(Decimal("0"), loose.cached_balance)
