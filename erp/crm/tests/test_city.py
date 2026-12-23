"""A CRM record's city: with its country, what tells two of one name apart.

A name is unique per directory, country and city (crm.models.UniqueNameMixin
and the uniq_*_name_place_ci constraints); the city is stored in English and
read in the reader's language (operating/cities.py); lists, search and the
"name already in CRM" hint show it beside the country.

Run with:
    python manage.py test crm.tests.test_city
"""
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from accounting.models import Book
from authentication.models import Member
from crm.models import Company, Contact, DuplicateName
from operating.cities import city_name, find_city, place_text
from operating.countries import country_line


class CityNames(TestCase):
    def test_read_in_the_readers_language(self):
        with translation.override("ru"):
            self.assertEqual(city_name("Makhachkala", "RU"), "Махачкала")
        with translation.override("tr"):
            self.assertEqual(city_name("Kharkiv", "UA"), "Kharkov")
        with translation.override("en"):
            self.assertEqual(place_text("Makhachkala", "RU"), "Makhachkala, Russian Federation")

    def test_a_town_not_on_the_list_shows_as_typed(self):
        self.assertEqual(city_name("Esenkent", "TR"), "Esenkent")
        self.assertEqual(place_text("Esenkent", ""), "Esenkent")
        self.assertEqual(place_text("", ""), "")

    def test_found_by_any_of_its_names(self):
        self.assertEqual(find_city("Харьков", "UA"), "Kharkiv")
        self.assertEqual(find_city("kharkov", "UA"), "Kharkiv")
        self.assertEqual(find_city("İSTANBUL", "TR"), "Istanbul")
        self.assertIsNone(find_city("Nowhere-on-earth", "TR"))

    def test_the_line_under_a_name(self):
        with translation.override("en"):
            html = country_line("UA", "Kharkiv")
        self.assertIn("Kharkiv, Ukraine", html)
        self.assertIn("erp/flags/UA", html)


class NameUniquePerPlace(TestCase):
    def setUp(self):
        self.book = Book.objects.create(name="Laleli Fabric")
        self.d = self.book.directory

    def test_two_of_one_name_in_two_cities(self):
        Contact.objects.create(name="Bika", country="RU", city="Makhachkala", directory=self.d)
        Contact.objects.create(name="Bika", country="RU", city="Moscow", directory=self.d)
        Contact.objects.create(name="Bika", country="RU", directory=self.d)
        self.assertEqual(Contact.objects.filter(name="Bika").count(), 3)

    def test_same_name_city_and_country_refused(self):
        Contact.objects.create(name="Bika", country="RU", city="Makhachkala", directory=self.d)
        with self.assertRaises(DuplicateName):
            Contact.objects.create(name="BIKA", country="RU", city="makhachkala", directory=self.d)

    def test_no_city_still_clashes_with_no_city(self):
        Company.objects.create(name="Ozon", country="KZ", directory=self.d)
        with self.assertRaises(DuplicateName):
            Company.objects.create(name="OZON", country="KZ", directory=self.d)

    def test_the_table_refuses_what_skips_the_model(self):
        Contact.objects.create(name="Samir", country="KZ", city="Almaty", directory=self.d)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Contact.objects.bulk_create([Contact(name="samir", country="KZ", city="ALMATY",
                                                 directory=self.d)])

    def test_moving_into_a_twins_city_is_refused(self):
        Contact.objects.create(name="Vlad", country="UA", city="Kharkiv", directory=self.d)
        vlad = Contact.objects.create(name="Vlad", country="UA", directory=self.d)
        vlad.city = "Kharkiv"
        with self.assertRaises(DuplicateName):
            vlad.save(update_fields=["city"])


class CityOnTheScreens(TestCase):
    def setUp(self):
        self.book = Book.objects.create(name="Laleli Fabric")
        # An admin: records made outside a request have no author, and only
        # an admin edits those (erp.ownership.can_edit).
        user = get_user_model().objects.create_superuser(username="lister", password="pw")
        member = Member.objects.get(user=user)
        member.books.set([self.book])
        member.default_book = self.book
        member.save(update_fields=["default_book"])
        self.client.force_login(user)
        self.bika = Contact.objects.create(name="Bika", country="RU", city="Makhachkala",
                                           directory=self.book.directory)

    def test_list_shows_city_and_country(self):
        with translation.override("en"):
            html = self.client.get(reverse("crm:contact_list"), HTTP_ACCEPT_LANGUAGE="en").content.decode()
        self.assertIn("Makhachkala, ", html)

    def test_search_shows_city_and_country(self):
        r = self.client.get(reverse("global_search"), {"q": "bika", "type": "contacts"})
        row = [x for x in r.json()["results"] if x["name"] == "Bika"][0]
        self.assertTrue(row["detail"].startswith("Makhachkala, "), row["detail"])

    def test_typing_a_known_name_points_at_the_record_and_its_place(self):
        r = self.client.get(reverse("crm:check_contact_duplicate"), {"name": "bika"})
        html = r.content.decode()
        self.assertIn("Bika — Makhachkala, ", html)
        r = self.client.get(reverse("crm:check_contact_duplicate"), {"name": "Nobody"})
        self.assertNotIn("<li>", r.content.decode())

    def test_edit_form_saves_the_city(self):
        r = self.client.post(reverse("crm:update_contact", args=[self.bika.pk]),
                             {"name": "Bika", "country": "RU", "city": "Moscow"},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertLess(r.status_code, 400)
        self.bika.refresh_from_db()
        self.assertEqual(self.bika.city, "Moscow")
