"""An account's address and how to reach it are its CRM record's.

The account kept copies of its own (email, phone, billing address); every
account holding one is linked to a record that already has it, and the
copies drifted. The page no longer shows them, the edit form no longer
takes them, and invoices print the record's.
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.invoice_doc import _account_party
from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount
from crm.models import Company


class AccountContactFromCrm(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(username="cc", password="pw", email="cc@x.io")
        self.client.force_login(user)
        usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Laleli Fabric", base_currency=usd)
        user.member.books.add(self.book)
        self.company = Company.objects.create(
            name="Euroland", country="BG", city="Sofia", postal_code="1360",
            address="Moderno Predgradie 20", email=["office@euroland.example"],
            phone=["+359 2 000 0000", "+359 88 000 0000"])
        self.account = CurrentAccount.objects.create(
            book=self.book, code="ACC-1625", name="Euroland", type="customer",
            default_currency=usd, company=self.company,
            # The account's old copies, which nothing reads any more.
            email="old@example.com", phone="000", billing_address="Old street",
            billing_city="İSTANBUL")

    def test_the_invoice_prints_the_crm_records_details(self):
        party = _account_party(self.account)
        self.assertEqual(party.address, "Moderno Predgradie 20\n1360 Sofia")
        self.assertEqual(party.country, "BG")
        self.assertEqual(party.city, "")
        self.assertEqual(party.phone, "+359 2 000 0000")
        self.assertEqual(party.email, "office@euroland.example")

    def test_an_account_with_no_record_prints_its_name_only(self):
        self.account.company = None
        party = _account_party(self.account)
        self.assertEqual(party.name, "Euroland")
        self.assertEqual((party.address, party.phone, party.email, party.country), ("", "", "", ""))

    def test_the_account_page_has_no_contact_card(self):
        response = self.client.get(reverse("accounts:detail", args=[self.account.pk]))
        self.assertNotContains(response, "old@example.com")
        self.assertNotContains(response, '<h3>Contact</h3>')

    def test_the_edit_form_does_not_take_them(self):
        response = self.client.get(reverse("accounts:edit", args=[self.account.pk]))
        self.assertNotContains(response, 'name="email"')
        self.assertNotContains(response, 'name="billing_address"')

    def test_the_create_form_still_takes_them_for_the_new_record(self):
        response = self.client.get(reverse("accounts:create", args=[self.book.pk]))
        self.assertContains(response, 'name="email"')
        self.assertNotContains(response, 'name="billing_city"')
