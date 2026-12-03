"""A typed variant SKU is read back into its main product and values.

Muhammed typed 1026.V106-320-CRYSTAL on the roll scan to add the crystal
version of 1026.V106-320. The page asked for the main product and a single
colour, and the save would have made one colour "v106-320-crystal" out of
everything after the dot. The SKU says it all: 1026 is the main product,
and the variant is 1026.V106-320 with crystal added.

Run with:
    python manage.py test marketing.tests.test_variant_sku
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book
from marketing.models import ProductVariant
from marketing.variant_sku import read_variant_sku, sku_part, split_sku
from operating.catalog_sync import sync_roll_to_catalog, variant_attributes
from operating.models import Warehouse, WarehouseProduct


def a_variant(base, sku, *values):
    return sync_roll_to_catalog(base_name=base, attributes=list(values), variant_sku=sku)[1]


def values_of(read):
    return {v["attribute"]: v["value"] for v in read["values"]}


class TheSkuSpelling(TestCase):
    def test_a_value_is_spelled_in_capitals_with_combinations_joined_by_underscore(self):
        self.assertEqual(sku_part("silver+off white"), "SILVER_OFFWHITE")
        self.assertEqual(sku_part("v-106"), "V106")
        self.assertEqual(split_sku("1026.V106-320-crystal"), ("1026", ["V106", "320", "CRYSTAL"]))
        self.assertEqual(split_sku("MRK00047"), ("MRK00047", []))


class ReadingASku(TestCase):
    def setUp(self):
        a_variant("1026", "1026.V106-320", ("color", "v-106"), ("width", "320"))
        a_variant("1026", "1026.V107-320", ("color", "v-107"), ("width", "320"))
        # Crystal is an embellishment on other products.
        a_variant("N1457", "N1457.G17-CRYSTAL", ("color", "r25 cream"),
                  ("embellishment", "crystal"), ("fabric", "greek"), ("width", "320"))
        a_variant("N1542", "N1542.G119-CRYSTAL", ("color", "undyed"), ("embellishment", "crystal"))
        a_variant("N1000", "N1000.PEARL", ("embellishment", "pearl"))

    def test_a_change_of_a_variant_keeps_its_values_and_adds_the_new_part(self):
        read = read_variant_sku("1026.V106-320-CRYSTAL")
        self.assertEqual(read["product"]["sku"], "1026")
        self.assertEqual(read["from"], "1026.V106-320")
        self.assertFalse(read["exists"])
        self.assertEqual(read["unread"], [])
        self.assertEqual(values_of(read), {"color": "v-106", "width": "320", "embellishment": "crystal"})

    def test_a_part_with_more_than_one_meaning_is_asked_not_counted(self):
        # Ten embellishment crystals against one fabric crystal still
        # decide nothing: the person says which.
        a_variant("ODD", "ODD.CRYSTAL", ("fabric", "crystal"))
        read = read_variant_sku("1026.V106-320-CRYSTAL")
        self.assertEqual(read["ask"], ["CRYSTAL"])
        asked = [v for v in read["values"] if v["part"] == "CRYSTAL"][0]
        self.assertEqual(asked["attribute"], "")
        self.assertEqual({c["attribute"] for c in asked["choices"]}, {"embellishment", "fabric"})
        self.assertEqual(values_of(read)["color"], "v-106")

    def test_an_attribute_the_sku_spells_elsewhere_is_not_a_meaning(self):
        # 320 is a width and, somewhere, a colour; 1026.V106 spells the
        # colour already, so 320 can only be the width.
        a_variant("X", "X.320", ("color", "320"))
        read = read_variant_sku("1026.V106-320-CRYSTAL")
        self.assertEqual(read["ask"], [])
        self.assertEqual(values_of(read)["width"], "320")

    def test_rows_follow_the_typed_sku(self):
        read = read_variant_sku("1026.V106-320-CRYSTAL")
        self.assertEqual([v["part"] for v in read["values"]], ["V106", "320", "CRYSTAL"])

    def test_a_part_the_sku_swaps_replaces_that_value_and_keeps_the_rest(self):
        # N1457.G17-PEARL is N1457.G17-CRYSTAL in pearl: its colour, fabric
        # and width are not in the SKU, and still carry over.
        read = read_variant_sku("N1457.G17-PEARL")
        self.assertEqual(read["from"], "N1457.G17-CRYSTAL")
        self.assertEqual(values_of(read), {"color": "r25 cream", "embellishment": "pearl",
                                           "fabric": "greek", "width": "320"})

    def test_a_variant_whose_other_part_no_value_spells_lends_nothing(self):
        # G17 is a colourway code, not a value: G18's colour can't be told
        # from G17's, so nothing of N1457.G17-CRYSTAL is carried over.
        read = read_variant_sku("N1457.G18-CRYSTAL")
        self.assertIsNone(read["from"])
        self.assertEqual(read["unread"], ["G18"])
        self.assertEqual(values_of(read).get("embellishment"), "crystal")

    def test_an_unknown_part_takes_the_attribute_its_place_has_on_the_siblings(self):
        read = read_variant_sku("1026.V111-320")
        self.assertEqual(read["unread"], ["V111"])
        self.assertEqual(values_of(read), {"color": "v111", "width": "320"})

    def test_an_existing_variant_reads_as_itself(self):
        read = read_variant_sku("1026.v107-320")
        self.assertTrue(read["exists"])
        self.assertEqual(values_of(read), {"color": "v-107", "width": "320"})

    def test_a_new_main_product_is_read_from_the_whole_catalog(self):
        read = read_variant_sku("NEWTHING.V106-320")
        self.assertIsNone(read["product"])
        self.assertEqual(read["parent"], "NEWTHING")
        self.assertEqual(values_of(read), {"color": "v-106", "width": "320"})

    def test_a_sku_with_no_dot_reads_nothing(self):
        read = read_variant_sku("MRK00047")
        self.assertEqual(read["values"], [])
        self.assertIsNone(read["from"])

    def test_the_endpoint_answers_the_same(self):
        self.client.force_login(get_user_model().objects.create_superuser(
            username="reader", password="pw", email="r@t.k"))
        response = self.client.get(reverse("marketing:variant_sku_read"),
                                   {"sku": "1026.V106-320-CRYSTAL"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["from"], "1026.V106-320")


class ARollScanOfANewVariant(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser(
            username="stocker", password="pw", email="s@t.k"))
        self.warehouse = Warehouse.objects.create(
            name="Laleli", accounting_book=Book.objects.get_or_create(name="Laleli Fabric")[0])
        self.base = a_variant("1026", "1026.V106-320", ("color", "v-106"), ("width", "320"))
        a_variant("N1542", "N1542.G119-CRYSTAL", ("color", "undyed"), ("embellishment", "crystal"))

    def _scan(self, **fields):
        data = {"commit": "true", "quantity": "30", "barcode": "KL39000009999",
                "reason": "opening", "purchase_price": "2.00", "purchase_currency": "USD",
                "sku": "1026.V106-320-CRYSTAL", "name": "1026 / V-106 KRİSTAL"}
        data.update(fields)
        return self.client.post(reverse("operating:warehouse_roll_scan", args=[self.warehouse.pk]), data)

    def test_the_values_box_says_what_the_variant_is(self):
        response = self._scan(catalog_values='[["color", "v-106"], ["width", "320"], ["embellishment", "crystal"]]',
                              catalog_base_product_id=str(self.base.product_id))
        self.assertEqual(response.status_code, 200, response.content)
        variant = WarehouseProduct.objects.get(sku="1026.V106-320-CRYSTAL").catalog_variant
        self.assertEqual(variant.product_id, self.base.product_id)
        self.assertEqual(dict(variant_attributes(variant)),
                         {"color": "v-106", "width": "320", "embellishment": "crystal"})

    def test_without_the_box_the_sku_is_read_not_made_one_colour(self):
        response = self._scan()
        self.assertEqual(response.status_code, 200, response.content)
        variant = ProductVariant.everywhere.get(variant_sku="1026.V106-320-CRYSTAL")
        self.assertEqual(variant.product_id, self.base.product_id)
        self.assertEqual(dict(variant_attributes(variant)),
                         {"color": "v-106", "width": "320", "embellishment": "crystal"})

    def test_without_the_box_a_part_with_two_meanings_is_not_guessed(self):
        a_variant("ODD", "ODD.CRYSTAL", ("fabric", "crystal"))
        response = self._scan()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertFalse(ProductVariant.everywhere.filter(variant_sku="1026.V106-320-CRYSTAL").exists())

    def test_an_emptied_box_is_refused_rather_than_guessed(self):
        response = self._scan(catalog_values="[]")
        self.assertEqual(response.status_code, 409, response.content)
        self.assertFalse(ProductVariant.everywhere.filter(variant_sku="1026.V106-320-CRYSTAL").exists())

    def test_the_scan_page_has_the_values_box(self):
        response = self.client.get(reverse("operating:warehouse_detail", args=[self.warehouse.pk]))
        self.assertContains(response, 'id="rsCatValues"')
        self.assertContains(response, "data-nvv")
        # "Type it in" switches the camera off; "Use camera" brings it back.
        self.assertContains(response, 'onclick="rsTypeItIn()"')
        self.assertContains(response, 'onclick="rsUseCamera()"')
