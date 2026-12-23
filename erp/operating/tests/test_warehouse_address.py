"""A warehouse's postal address, in the CRM's boxes: where goods bought for
it are delivered. The storefront is told its city and country alone.
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book
from operating.models import Warehouse


class WarehouseAddress(TestCase):
    def setUp(self):
        self.book = Book.objects.create(name="Ergene")
        self.factory = Warehouse.objects.create(
            name="Ergene Fabrika", accounting_book=self.book,
            location="Vakıflar Mah D100 Cad No 38 Ergene Tekirdağ 59930 Türkiye",
            city="Tekirdağ", country="TR")
        self.client.force_login(get_user_model().objects.create_superuser("boss_wa", "b@w.a", "pw"))

    def edit(self, **address):
        data = {"name": "Ergene Fabrika", "kind": "normal",
                "accounting_book": str(self.book.pk), **address}
        self.client.post(reverse("operating:warehouse_edit", args=[self.factory.pk]), data)
        self.factory.refresh_from_db()

    def test_the_edit_page_offers_the_address_boxes(self):
        page = self.client.get(reverse("operating:warehouse_edit", args=[self.factory.pk]))
        for name in ("country", "address", "address_line2", "city", "state", "postal_code"):
            self.assertContains(page, f'name="{name}"')
        self.assertNotContains(page, 'name="location"')
        # The one line it still has, shown so it can be typed into the boxes.
        self.assertContains(page, "Vakıflar Mah D100 Cad No 38 Ergene Tekirdağ 59930 Türkiye")

    def test_the_address_is_saved_box_by_box(self):
        self.edit(country="tr", address="Vakıflar Mah. D100 Cad. No 38", address_line2="Ergene",
                  city="Tekirdağ", state="", postal_code="59930")
        self.assertEqual(
            (self.factory.country, self.factory.address, self.factory.address_line2,
             self.factory.city, self.factory.postal_code),
            ("TR", "Vakıflar Mah. D100 Cad. No 38", "Ergene", "Tekirdağ", "59930"))
        self.assertEqual(self.factory.postal_lines(),
                         ["Vakıflar Mah. D100 Cad. No 38", "Ergene", "59930 Tekirdağ", "Türkiye"])

    def test_saving_the_form_leaves_the_old_line_alone(self):
        self.edit(country="TR", city="Tekirdağ")
        self.assertEqual(self.factory.location,
                         "Vakıflar Mah D100 Cad No 38 Ergene Tekirdağ 59930 Türkiye")

    def test_until_its_address_is_typed_in_it_prints_the_old_line(self):
        self.assertEqual(self.factory.postal_lines(),
                         ["Vakıflar Mah D100 Cad No 38 Ergene Tekirdağ 59930 Türkiye"])

    def test_the_storefront_is_told_only_city_and_country(self):
        from operating.storefront_stock import place_of
        self.edit(country="TR", address="Vakıflar Mah. D100 Cad. No 38", city="Tekirdağ", postal_code="59930")
        self.assertEqual(place_of(self.factory),
                         {"location": "Tekirdağ, TR", "city": "Tekirdağ", "country": "TR"})

    def test_a_new_warehouse_gets_its_address(self):
        self.client.post(reverse("operating:create_warehouse"), {
            "name": "Almaty", "accounting_book": str(self.book.pk), "country": "KZ",
            "address": "Abylai Khan Ave 1", "city": "Almaty", "postal_code": "050000"})
        wh = Warehouse.objects.get(name="Almaty")
        self.assertEqual((wh.address, wh.city, wh.postal_code, wh.country, wh.location),
                         ("Abylai Khan Ave 1", "Almaty", "050000", "KZ", None))
