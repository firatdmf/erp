"""Lists show a CRM record's country under its name: the contact and company
lists, and the current-account list for a linked account.

Run with:
    python manage.py test crm.tests.test_list_country
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount
from authentication.models import Member
from crm.models import Company, Contact


class CountryUnderTheName(TestCase):
    def setUp(self):
        self.book = Book.objects.create(name="Laleli Fabric")
        user = get_user_model().objects.create_user(username="lister", password="pw")
        member = Member.objects.get(user=user)
        member.books.set([self.book])
        member.default_book = self.book
        member.save(update_fields=["default_book"])
        self.client.force_login(user)
        self.zahra = Contact.objects.create(name="Zahra Magamedova", country="Russia",
                                            directory=self.book.directory)
        self.firm = Company.objects.create(name="Ersin Tekstil", country="TR",
                                           directory=self.book.directory)
        Contact.objects.create(name="Sebo", directory=self.book.directory)

    def test_contact_list(self):
        html = self.client.get(reverse("crm:contact_list")).content.decode()
        self.assertIn('<div class="ord-name-sub">Russia</div>', html)
        # No country, no empty second line.
        self.assertEqual(html.count('class="ord-name-sub"'), 1)

    def test_company_list_names_a_code(self):
        html = self.client.get(reverse("crm:company_list")).content.decode()
        self.assertIn('<div class="ord-co-sub">Türkiye</div>', html)

    def test_account_list(self):
        usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        CurrentAccount.objects.create(book=self.book, code="00459", name="x",
                                      contact=self.zahra, default_currency=usd)
        CurrentAccount.objects.create(book=self.book, code="00001", name="MC KARGO",
                                      default_currency=usd)
        r = self.client.get(reverse("accounts:list", kwargs={"book_id": self.book.pk}))
        html = r.content.decode()
        self.assertIn('<span class="ca-country">Russia</span>', html)
        self.assertEqual(html.count('class="ca-country"'), 1)

    def test_search_shows_the_country_and_reads_notes(self):
        from crm.models import Note
        Note.everywhere.create(contact=self.zahra, content="Hasavyurt. MİR 730")
        r = self.client.get(reverse("global_search"), {"q": "zahra", "type": "contacts"})
        row = [x for x in r.json()["results"] if x["name"] == "Zahra Magamedova"][0]
        self.assertEqual(row["detail"], "Russia")
        # A cargo code taken out of a legacy name is found in the note.
        r = self.client.get(reverse("global_search"), {"q": "mir 730", "type": "contacts"})
        self.assertEqual([x["name"] for x in r.json()["results"]], ["Zahra Magamedova"])
