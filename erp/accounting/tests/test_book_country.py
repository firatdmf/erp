"""A book says where its business is: an ISO country code, set on its page.

A phone number typed in the book with no country of its own starts on that
country's calling code (erp/js/country_phone.js reads it from the page).
"""
import importlib

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.forms import BookForm
from accounting.models import Book, CurrencyCategory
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

    def save(self, user, country):
        self.client.force_login(user)
        return self.client.post(
            reverse("accounting:set_book_country", kwargs={"pk": self.book.pk}), {"country": country})


class BookCountry(ABook, TestCase):
    def test_it_is_saved_as_its_code(self):
        self.save(self.owner, "kz")
        self.assertEqual(Book.objects.get(pk=self.book.pk).country, "KZ")

    def test_something_that_is_no_country_is_refused(self):
        self.save(self.owner, "Atlantis")
        self.assertEqual(Book.objects.get(pk=self.book.pk).country, "")

    def test_it_can_be_cleared(self):
        Book.objects.filter(pk=self.book.pk).update(country="KZ")
        self.save(self.owner, "")
        self.assertEqual(Book.objects.get(pk=self.book.pk).country, "")

    def test_only_who_manages_the_book_may_change_it(self):
        self.save(self.clerk, "KZ")
        self.assertEqual(Book.objects.get(pk=self.book.pk).country, "")
        Book.objects.filter(pk=self.book.pk).update(country="KZ")
        body = self.page(self.clerk).content.decode()
        self.assertIn("Kazakhstan", body)
        self.assertNotIn("Save country", body)

    def test_the_page_offers_the_picker_to_who_may_change_it(self):
        body = self.page(self.owner).content.decode()
        self.assertIn('name="country"', body)
        self.assertIn("data-country-picker", body)
        self.assertIn("Save country", body)

    def test_every_page_tells_the_phone_box_the_books_country(self):
        Book.objects.filter(pk=self.book.pk).update(country="KZ")
        body = self.page(self.owner).content.decode()
        self.assertIn('window.NEJUM_BOOK_COUNTRY = "KZ"', body)

    def test_a_new_book_can_be_given_one_when_it_is_made(self):
        form = BookForm(data={"name": "Tashkent", "country": "uz", "total_shares": 100,
                              "base_currency": self.usd.pk})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["country"], "UZ")


class FilledFromWarehouses(ABook, TestCase):
    """Migration 0142: each book's country is where most of its own
    warehouses stand."""

    def fill(self):
        module = importlib.import_module("accounting.migrations.0142_fill_book_country")
        module.fill(apps, None)
        return Book.objects.get(pk=self.book.pk).country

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
