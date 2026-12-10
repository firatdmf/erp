"""Find by barcode takes a list: a pasted column of codes, or a shelf swept
with the camera, answered one result per code — each what the single
lookup answers for it."""
import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from operating import views_warehouse
from operating.models import Warehouse, WarehouseProduct, WarehouseProductItem


class BarcodeLookupListTest(TestCase):
    def setUp(self):
        CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        book = Book.objects.create(name="Laleli Fabric")
        self.wh = Warehouse.objects.create(name="Shop", accounting_book=book)
        self.other = Warehouse.objects.create(name="Back store", accounting_book=book)
        self._roll(self.wh, "PETEK.92-310", "BC-HERE")
        self._roll(self.other, "PETEK.92-320", "BC-AWAY")
        user = get_user_model().objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(user)
        self.url = reverse("operating:warehouse_barcode_lookup_list", args=[self.wh.pk])

    def _roll(self, wh, sku, barcode):
        wp = WarehouseProduct.objects.create(warehouse=wh, name=sku, sku=sku, quantity=Decimal("30"))
        return WarehouseProductItem.objects.create(
            unit_cost_base=Decimal("1"), product=wp, quantity=Decimal("30"),
            quantity_remaining=Decimal("30"), barcode=barcode, status="in_stock")

    def _post(self, codes):
        return self.client.post(self.url, json.dumps({"barcodes": codes}),
                                content_type="application/json")

    def test_each_code_answers_as_the_single_lookup_does(self):
        codes = ["BC-HERE", "BC-AWAY", "NOPE", "PETEK.92-310"]
        results = self._post(codes).json()["results"]
        single = reverse("operating:warehouse_barcode_lookup", args=[self.wh.pk])
        self.assertEqual(results, [self.client.get(single, {"barcode": c}).json() for c in codes])
        self.assertEqual([(r["found"], r.get("found_elsewhere", False)) for r in results],
                         [(True, False), (False, True), (False, False), (True, False)])

    def test_repeats_and_blanks_are_answered_once(self):
        results = self._post(["BC-HERE", " bc-here ", "", "NOPE"]).json()["results"]
        self.assertEqual([r["barcode"] for r in results], ["BC-HERE", "NOPE"])

    def test_too_long_a_list_is_refused_whole(self):
        r = self._post([f"C{i}" for i in range(views_warehouse.BARCODE_LIST_MAX + 1)])
        self.assertEqual(r.status_code, 400)
        self.assertNotIn("results", r.json())

    def test_an_empty_list_or_a_get_is_refused(self):
        self.assertEqual(self._post([]).status_code, 400)
        self.assertEqual(self.client.get(self.url).status_code, 405)
