"""The top-bar search ranks contacts and companies — the name typed, then
names that start with it, then whoever we last dealt with — and the All
tab, which shows five of a kind, says how many there are and loads the
rest of that one kind on request.

Run with:
    python manage.py test erp.tests.test_global_search_ranking
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount
from authentication.models import Member
from crm.models import Company, Contact
from operating.models import Order


class SearchRanking(TestCase):
    def setUp(self):
        self.book = Book.objects.create(name="Laleli Fabric")
        user = get_user_model().objects.create_superuser(username="finder", password="pw")
        member = Member.objects.get(user=user)
        member.books.set([self.book])
        member.default_book = self.book
        member.save(update_fields=["default_book"])
        self.client.force_login(user)
        self.dir = self.book.directory
        # Six namesakes made first, as old records are.
        for name in ("İrina Busan", "İrina Çernikov", "İrina Demçinka", "İrina Dudnik",
                     "İrina Semak", "İrina (Bella)"):
            Contact.objects.create(name=name, directory=self.dir)
        self.usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")

    def _search(self, q, kind="all"):
        return self.client.get(reverse("global_search"), {"q": q, "type": kind}).json()

    def _names(self, data, kind="Contact"):
        return [r["name"] for r in data["results"] if r["type"] == kind]

    def test_the_customer_we_just_sold_to_comes_first(self):
        irina = Contact.objects.create(name="İrina (Roman)", directory=self.dir)
        account = CurrentAccount.objects.create(book=self.book, code="ACC-065", name=irina.name,
                                                contact=irina, default_currency=self.usd)
        Order.objects.create(current_account=account, contact=irina)
        data = self._search("irina")
        self.assertEqual(len(self._names(data)), 5)
        self.assertEqual(self._names(data)[0], "İrina (Roman)")

    def test_the_name_typed_comes_before_names_containing_it(self):
        Contact.objects.create(name="Bella Shop Irina", directory=self.dir)
        Contact.objects.create(name="Irina", directory=self.dir)
        names = self._names(self._search("İRİNA"))
        self.assertEqual(names[0], "Irina")
        self.assertNotIn("Bella Shop Irina", names)  # a name merely containing it ranks last

    def test_the_all_tab_offers_the_rest(self):
        data = self._search("irina")
        self.assertEqual(data["more"]["Contact"]["count"], 6)
        self.assertEqual(data["more"]["Contact"]["label"], "Show all 6 contacts")
        # The line loads that one kind in full, and nothing else.
        Company.objects.create(name="Irina Tekstil", directory=self.dir)
        data = self.client.get(reverse("global_search"), {"q": "irina", "kind": "Contact"}).json()
        self.assertEqual(len(self._names(data)), 6)
        self.assertEqual({r["type"] for r in data["results"]}, {"Contact"})
        self.assertEqual(data["more"], {})

    def test_nothing_offered_when_everything_fits(self):
        Company.objects.create(name="Irina Tekstil", directory=self.dir)
        data = self._search("irina")
        self.assertNotIn("Company", data["more"])
        self.assertEqual(self._names(data, "Company"), ["Irina Tekstil"])

    def test_a_note_match_is_listed_once(self):
        from crm.models import Note
        zahra = Contact.objects.create(name="Zahra", directory=self.dir)
        Note.everywhere.create(contact=zahra, content="irina's cousin")
        Note.everywhere.create(contact=zahra, content="irina again")
        names = self._names(self._search("irina", "contacts"))
        self.assertEqual(names.count("Zahra"), 1)
