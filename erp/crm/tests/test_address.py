"""A CRM record's postal address: line 1 (the old `address`), line 2, city,
state (only where a country's addresses carry one), postal code, country.

Run with:
    python manage.py test crm.tests.test_address
"""
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import translation

from accounting.models import Book
from authentication.models import Member
from crm.models import Company, Contact
from operating.cities import address_lines
from operating.states import state_name, states


class Lines(SimpleTestCase):
    def test_a_us_address_reads_as_posted_there(self):
        firm = Company(name="Sky Park", address="18021 Sky Park Cir", address_line2="Ste K",
                       city="Irvine", state="ca", postal_code="92614", country="US")
        with translation.override("en"):
            self.assertEqual(address_lines(firm),
                             ["18021 Sky Park Cir", "Ste K", "Irvine, CA 92614", "United States"])

    def test_elsewhere_the_postal_code_comes_first(self):
        firm = Company(name="Gelsen", address="Husemannstr. 41", postal_code="45879",
                       city="Gelsenkirchen", country="DE")
        with translation.override("en"):
            self.assertEqual(address_lines(firm),
                             ["Husemannstr. 41", "45879 Gelsenkirchen", "Germany"])

    def test_empty_parts_drop_out(self):
        self.assertEqual(address_lines(Contact(name="Nobody")), [])

    def test_states_only_where_addresses_carry_one(self):
        self.assertIn(("ON", "Ontario"), states("CA"))
        self.assertEqual(states("TR"), ())
        with translation.override("tr"):
            self.assertEqual(state_name("CA", "US"), "Kaliforniya")
        self.assertEqual(state_name("XX", "US"), "XX")


class TheForms(TestCase):
    def setUp(self):
        self.book = Book.objects.create(name="Laleli Fabric")
        # An admin: records made outside a request have no author, and only
        # an admin edits those (erp.ownership.can_edit).
        user = get_user_model().objects.create_superuser(username="addr", password="pw")
        member = Member.objects.get(user=user)
        member.books.set([self.book])
        member.default_book = self.book
        member.save(update_fields=["default_book"])
        self.client.force_login(user)
        self.anna = Contact.objects.create(name="Anna", country="US", directory=self.book.directory)

    def test_the_edit_form_asks_the_whole_address(self):
        html = self.client.get(reverse("crm:update_contact", args=[self.anna.pk]),
                               HTTP_X_REQUESTED_WITH="XMLHttpRequest").content.decode()
        for field in ('name="address"', 'name="address_line2"', 'name="city"',
                      'name="state"', 'name="postal_code"', 'name="country"', "data-state-picker"):
            self.assertIn(field, html)

    def test_saved_and_shown(self):
        r = self.client.post(reverse("crm:update_contact", args=[self.anna.pk]), {
            "name": "Anna", "country": "US", "address": "1 Main St", "address_line2": "Apt 4",
            "city": "Irvine", "state": "CA", "postal_code": "92614"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertLess(r.status_code, 400)
        self.anna.refresh_from_db()
        self.assertEqual((self.anna.address_line2, self.anna.state, self.anna.postal_code),
                         ("Apt 4", "CA", "92614"))
        html = self.client.get(reverse("crm:contact_detail", args=[self.anna.pk])).content.decode()
        self.assertIn("1 Main St<br>Apt 4<br>Irvine, CA 92614", html)
