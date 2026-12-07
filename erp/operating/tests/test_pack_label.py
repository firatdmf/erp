"""The mini packing list stuck on each package: its contents added up per
SKU, and the label PDFs for one package and for the whole order."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book
from marketing.models import Product, ProductCategory, ProductVariant
from operating import pack_label
from operating.models import (Order, OrderItem, OrderStockReservation, Pack, Warehouse,
                              WarehouseProduct, WarehouseProductItem)


class PackLabel(TestCase):
    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        self.wh = Warehouse.objects.create(name="Fabrika",
            accounting_book=Book.objects.get_or_create(name="Laleli Fabric")[0])
        self.order = Order.objects.create(order_number="ORD-2026-000347")
        self.pack1 = Pack.objects.create(order=self.order, pack_number=1)
        self.pack2 = Pack.objects.create(order=self.order, pack_number=2)

        bergamo = self._line("Bergamo", "BRG-01", "m")
        towel = self._line("Towel", "TWL-WHITE", "piece", tracking="variant")
        self._reserve(bergamo, "BC1", Decimal("40.00"), self.pack1)
        self._reserve(bergamo, "BC2", Decimal("12.50"), self.pack1)
        self._reserve(towel, "BC3", Decimal("22"), self.pack1)
        self._reserve(bergamo, "BC4", Decimal("25.00"), self.pack2)

        self.client.force_login(User.objects.create_superuser("packer", "p@a.b", "pw"))

    def _line(self, title, sku, unit, tracking="item"):
        # The label adds up by the variant's SKU, which is the warehouse's.
        product = Product.objects.create(
            title=title, sku=sku.split("-")[0], price=10, unit=unit, tracking=tracking,
            category=ProductCategory.objects.get_or_create(name="fabric")[0])
        variant = ProductVariant.objects.create(product=product, variant_sku=sku)
        wp = WarehouseProduct.objects.create(
            warehouse=self.wh, name=title, sku=sku, quantity=Decimal("100.00"),
            catalog_variant=variant)
        item = OrderItem.objects.create(order=self.order, product=product,
                                        product_variant=variant,
                                        quantity=Decimal("100.00"), price=10)
        return item, wp

    def _reserve(self, line, barcode, quantity, pack):
        item, wp = line
        roll = WarehouseProductItem.objects.create(unit_cost_base=Decimal("1"),
            product=wp, quantity=quantity, quantity_remaining=quantity, barcode=barcode)
        OrderStockReservation.objects.create(
            order=self.order, order_item=item, stock_item=roll,
            warehouse_product=wp, quantity=quantity, pack=pack)

    def test_rolls_of_one_sku_are_added_up(self):
        lines = pack_label._pack_lines(self.pack1)
        self.assertEqual([(l["sku"], l["items"], l["quantity"]) for l in lines],
                         [("BRG-01", 2, Decimal("52.50")), ("TWL-WHITE", 1, Decimal("22"))])
        self.assertEqual(pack_label._describe(2, Decimal("52.50"), "m", "roll", "item"), "2 rolls · 52.50 m")
        self.assertEqual(pack_label._total(lines), "2 rolls · 52.50 m · 22 pcs")

    def test_one_package_prints_one_label(self):
        resp = self.client.get(reverse("operating:pack_label", kwargs={"pack_pk": self.pack1.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertEqual(resp.content.count(b"/Type /Page\n"), 1)

    def test_the_qr_opens_the_package_on_the_packing_list(self):
        captured = []
        real = pack_label.labels_pdf_bytes

        def spy(packs, title, link=None, brand=None):
            captured.extend(link(p) for p in packs)
            return real(packs, title, link=link, brand=brand)

        with patch.object(pack_label, "labels_pdf_bytes", spy):
            self.client.get(reverse("operating:pack_label", kwargs={"pack_pk": self.pack1.pk}))
        url = reverse("operating:order_packing_list", kwargs={"pk": self.order.pk})
        self.assertEqual(captured, [f"http://testserver{url}#pack-{self.pack1.pk}"])
        page = self.client.get(url)
        self.assertContains(page, f'id="pack-{self.pack1.pk}"')

    def test_the_order_prints_a_label_per_package(self):
        resp = self.client.get(reverse("operating:order_pack_labels", kwargs={"pk": self.order.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content.count(b"/Type /Page\n"), 2)

    def test_an_empty_package_gets_no_label_and_is_not_counted(self):
        # Made between the two full ones and never filled: the order's
        # print skips it, and the full ones read 1 / 2 and 2 / 2.
        self.pack2.pack_number = 3
        self.pack2.save(update_fields=["pack_number"])
        Pack.objects.create(order=self.order, pack_number=2)
        drawn, _ = self._printed(reverse("operating:order_pack_labels", kwargs={"pk": self.order.pk}))
        self.assertEqual([t for t in drawn if " / " in t], ["1 / 2", "2 / 2"])
        self.assertNotIn("Empty", drawn)

    def test_a_package_holding_only_an_unscanned_line_still_gets_a_label(self):
        pack3 = Pack.objects.create(order=self.order, pack_number=3)
        variant = ProductVariant.objects.first()
        OrderItem.objects.create(order=self.order, product=variant.product,
                                 product_variant=variant,
                                 quantity=Decimal("1"), price=10, pack=pack3)
        drawn, _ = self._printed(reverse("operating:order_pack_labels", kwargs={"pk": self.order.pk}))
        self.assertEqual([t for t in drawn if " / " in t], ["1 / 3", "2 / 3", "3 / 3"])

    def test_an_order_with_nothing_packed_prints_its_first_package(self):
        OrderStockReservation.objects.filter(order=self.order).update(pack=None)
        resp = self.client.get(reverse("operating:order_pack_labels", kwargs={"pk": self.order.pk}))
        self.assertEqual(resp.content.count(b"/Type /Page\n"), 1)

    def test_an_empty_package_printed_on_its_own_keeps_its_number(self):
        empty = Pack.objects.create(order=self.order, pack_number=3)
        drawn, _ = self._printed(reverse("operating:pack_label", kwargs={"pack_pk": empty.pk}))
        self.assertIn("3 / 3", drawn)
        self.assertIn("Empty", drawn)

    def test_a_package_too_full_for_one_label_runs_onto_a_second(self):
        with patch.object(pack_label, "LINES_PER_LABEL", 1):
            pdf = pack_label.labels_pdf_bytes([self.pack1], title="t")
        self.assertEqual(pdf.count(b"/Type /Page\n"), 2)

    def _printed(self, url):
        """What a label print link draws, with every business named Karven:
        (the texts drawn, the books brand_name_for was asked about)."""
        from reportlab.pdfgen.canvas import Canvas
        drawn = []
        real = Canvas.drawString

        def spy(canvas, x, y, text, *args, **kwargs):
            drawn.append(text)
            return real(canvas, x, y, text, *args, **kwargs)

        with patch("accounting.services_accounts.brand_name_for",
                   return_value="Karven") as brand_name_for, \
                patch.object(Canvas, "drawString", spy):
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        return drawn, [call.args[0] for call in brand_name_for.call_args_list]

    def _right_aligned(self, url):
        """The texts a label print link draws right-aligned."""
        from reportlab.pdfgen.canvas import Canvas
        drawn = []
        real = Canvas.drawRightString

        def spy(canvas, x, y, text, *args, **kwargs):
            drawn.append(text)
            return real(canvas, x, y, text, *args, **kwargs)

        with patch.object(Canvas, "drawRightString", spy):
            self.assertEqual(self.client.get(url).status_code, 200)
        return drawn

    def test_a_weighed_package_label_carries_its_weight(self):
        self.pack1.gross_kg = Decimal("24.5")
        self.pack1.save(update_fields=["gross_kg"])
        url = reverse("operating:order_pack_labels", kwargs={"pk": self.order.pk})
        drawn = self._right_aligned(url)
        self.assertIn("24.50 kg", drawn)
        # The package not weighed shows no weight at all, not "0 kg".
        self.assertEqual([t for t in drawn if t.endswith(" kg")], ["24.50 kg"])

    def test_a_heavy_package_of_many_still_shows_its_whole_weight(self):
        self.pack1.gross_kg = Decimal("999.99")
        self.pack1.pack_number = 99
        self.pack1.save(update_fields=["gross_kg", "pack_number"])
        drawn = self._right_aligned(
            reverse("operating:pack_label", kwargs={"pack_pk": self.pack1.pk}))
        self.assertIn("999.99 kg", drawn)

    def test_a_package_label_carries_the_business_name(self):
        url = reverse("operating:pack_label", kwargs={"pack_pk": self.pack1.pk})
        self.assertIn("Karven", self._printed(url)[0])

    def test_a_white_label_package_label_carries_no_name(self):
        url = reverse("operating:pack_label", kwargs={"pack_pk": self.pack1.pk})
        drawn, _ = self._printed(url + "?white_label=1")
        self.assertNotIn("Karven", drawn)
        self.assertIn("ORD-2026-000347", drawn)

    def test_a_package_label_can_carry_a_name_typed_in(self):
        url = reverse("operating:order_pack_labels", kwargs={"pk": self.order.pk})
        drawn, asked = self._printed(url + "?brand=Oleg+Home")
        self.assertEqual(drawn.count("Oleg Home"), 2)
        self.assertNotIn("Karven", drawn)
        self.assertEqual(asked, [])

    def test_a_barcode_label_carries_its_warehouse_business_name(self):
        wp = WarehouseProduct.objects.get(sku="BRG-01")
        url = reverse("operating:warehouse_product_label",
                      kwargs={"warehouse_pk": self.wh.pk, "product_pk": wp.pk})
        drawn, asked = self._printed(url)
        self.assertEqual(drawn.count("Karven"), 3)  # a label per roll
        self.assertEqual(asked, [self.wh.accounting_book])  # looked up once

    def test_a_barcode_label_prints_white_label_or_a_typed_name(self):
        wp = WarehouseProduct.objects.get(sku="BRG-01")
        url = reverse("operating:warehouse_product_label",
                      kwargs={"warehouse_pk": self.wh.pk, "product_pk": wp.pk})
        drawn, _ = self._printed(url + "?white_label=1")
        self.assertNotIn("Karven", drawn)
        self.assertIn("BRG-01", drawn)
        drawn, _ = self._printed(url + "?brand=Oleg+Home")
        self.assertEqual(drawn.count("Oleg Home"), 3)
        self.assertNotIn("Karven", drawn)
