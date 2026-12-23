"""A book says where its business is: its country and postal address, set on
its page. A phone number typed in the book with no country of its own starts
on that country's calling code (erp/js/country_phone.js reads it from the
page); its documents print the address under its name.
"""
import importlib

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.forms import BookForm
from accounting.models import Book, CurrencyCategory
from accounting.services_accounts import house_address_lines
from erp.models import BrandProfile
from operating.models import Warehouse


class ABook:
    @classmethod
    def setUpTestData(cls):
        cls.usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        cls.book = Book.objects.create(name="Almaty", base_currency=cls.usd)
        cls.owner = get_user_model().objects.create_superuser("owner_country", "o@b.c", "pw")
        cls.owner.member.books.set([cls.book])
        cls.owner.member.default_book = cls.book
        cls.owner.member.save()
        cls.clerk = get_user_model().objects.create_user("clerk_country", password="pw")
        cls.clerk.member.books.set([cls.book])

    def page(self, user):
        self.client.force_login(user)
        return self.client.get(reverse("accounting:book_detail", kwargs={"pk": self.book.pk}))

    def save(self, user, **data):
        self.client.force_login(user)
        return self.client.post(
            reverse("accounting:set_book_address", kwargs={"pk": self.book.pk}), data)

    def book_now(self):
        return Book.objects.get(pk=self.book.pk)


class BookCountry(ABook, TestCase):
    def test_it_is_saved_as_its_code(self):
        self.save(self.owner, country="kz")
        self.assertEqual(self.book_now().country, "KZ")

    def test_something_that_is_no_country_is_refused(self):
        self.save(self.owner, country="Atlantis")
        self.assertEqual(self.book_now().country, "")

    def test_it_can_be_cleared(self):
        Book.objects.filter(pk=self.book.pk).update(country="KZ")
        self.save(self.owner, country="")
        self.assertEqual(self.book_now().country, "")

    def test_every_page_tells_the_phone_box_the_books_country(self):
        Book.objects.filter(pk=self.book.pk).update(country="KZ")
        body = self.page(self.owner).content.decode()
        self.assertIn('window.NEJUM_BOOK_COUNTRY = "KZ"', body)

    def test_a_new_book_can_be_given_one_when_it_is_made(self):
        form = BookForm(data={"name": "Tashkent", "country": "uz", "total_shares": 100,
                              "base_currency": self.usd.pk})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["country"], "UZ")


class BookAddress(ABook, TestCase):
    ADDRESS = {"country": "KZ", "address": "Abylai Khan Ave 1", "address_line2": "Office 5",
               "city": "Almaty", "state": "", "postal_code": "050000"}

    def test_the_whole_address_is_saved(self):
        self.save(self.owner, **self.ADDRESS)
        book = self.book_now()
        self.assertEqual((book.address, book.address_line2, book.city, book.postal_code, book.country),
                         ("Abylai Khan Ave 1", "Office 5", "Almaty", "050000", "KZ"))

    def test_only_who_manages_the_book_may_change_it(self):
        self.save(self.clerk, **self.ADDRESS)
        self.assertEqual(self.book_now().address, "")
        Book.objects.filter(pk=self.book.pk).update(address="Abylai Khan Ave 1", city="Almaty", country="KZ")
        body = self.page(self.clerk).content.decode()
        self.assertIn("Abylai Khan Ave 1", body)
        self.assertNotIn("Save address", body)

    def test_the_page_offers_the_address_fields_to_who_may_change_them(self):
        body = self.page(self.owner).content.decode()
        for name in ("country", "address", "address_line2", "city", "state", "postal_code"):
            self.assertIn(f'name="{name}"', body)
        self.assertIn("Save address", body)

    def test_documents_print_the_books_address(self):
        Book.objects.filter(pk=self.book.pk).update(**{k: v for k, v in self.ADDRESS.items()})
        self.assertEqual(house_address_lines(self.book_now()),
                         ["Abylai Khan Ave 1", "Office 5", "050000 Almaty", "Kazakhstan"])

    def test_a_book_with_no_address_prints_the_brand_profiles(self):
        profile = BrandProfile.get()
        profile.address = "Ergene 1. OSB\nTekirdağ"
        profile.save()
        Book.objects.filter(pk=self.book.pk).update(country="KZ")
        self.assertEqual(house_address_lines(self.book_now()), ["Ergene 1. OSB", "Tekirdağ"])


class FilledFromWarehouses(ABook, TestCase):
    """Migration 0142: each book's country is where most of its own
    warehouses stand."""

    def fill(self):
        module = importlib.import_module("accounting.migrations.0142_fill_book_country")
        module.fill(apps, None)
        return self.book_now().country

    def test_the_country_most_of_its_warehouses_are_in(self):
        Warehouse.objects.create(name="A1", accounting_book=self.book, country="KZ")
        Warehouse.objects.create(name="A2", accounting_book=self.book, country="kz")
        Warehouse.objects.create(name="A3", accounting_book=self.book, country="TR")
        self.assertEqual(self.fill(), "KZ")

    def test_a_book_with_no_warehouse_in_a_country_stays_blank(self):
        Warehouse.objects.create(name="A1", accounting_book=self.book, country="")
        self.assertEqual(self.fill(), "")

    def test_a_country_already_set_is_kept(self):
        Book.objects.filter(pk=self.book.pk).update(country="UZ")
        Warehouse.objects.create(name="A1", accounting_book=self.book, country="KZ")
        self.assertEqual(self.fill(), "UZ")
