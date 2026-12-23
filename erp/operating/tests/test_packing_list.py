"""Packing list: item numbering and the product-group column.

Lives outside tests.py because that module currently fails to import
(a stale `from .models import Product` that no longer resolves), which
would take these down with it.
"""
import re
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book
from marketing.models import (Product, ProductCategory, ProductVariant,
                              ProductVariantAttribute,
                              ProductVariantAttributeValue)
from operating.models import (Order, OrderItem, OrderStockReservation, Pack, Warehouse,
                     WarehouseProduct, WarehouseProductItem)
from operating.views import (_long_date, _pack_roll_rows, _product_group_label,
                    _variant_label)


class PackingListColumns(TestCase):
    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        # The printed list is behind the sign-in (LoginWallMiddleware).
        self.client.force_login(
            User.objects.create_superuser("lister", "l@t.com", "pw"))
        fabric = ProductCategory.objects.create(name="fabric")
        self.colour = ProductVariantAttribute.objects.create(name="colour")
        # Group names are stored slugged; the printed column un-slugs them.
        linen = ProductCategory.objects.create(name="bed_linen")
        wh = Warehouse.objects.create(name="Test WH",
            accounting_book=Book.objects.get_or_create(name="Laleli Fabric")[0])
        self.order = Order.objects.create(order_number="DK0000270")

        # Two packages of two rolls each — enough to prove the item
        # number keeps counting across a package boundary.
        for pack_no in (1, 2):
            pack = Pack.objects.create(order=self.order, pack_number=pack_no)
            for i, cat in enumerate((fabric, linen)):
                product = Product.objects.create(
                    title=f"Bergamo {pack_no}{i}", sku=f"SKU-{pack_no}{i}",
                    category=cat, price=10)
                variant = ProductVariant.objects.create(
                    product=product, variant_sku=f"V-{pack_no}{i}")
                if cat is fabric:
                    # Fabric is sold by colour, so its variant names one.
                    # (attribute, value) is a shared lookup row.
                    value, _ = ProductVariantAttributeValue.objects.get_or_create(
                        product_variant_attribute=self.colour,
                        product_variant_attribute_value="light cream")
                    variant.product_variant_attribute_values.add(value)
                item = OrderItem.objects.create(
                    order=self.order, product=product, quantity=1, price=10,
                    product_variant=variant)
                wp = WarehouseProduct.objects.create(
                    warehouse=wh, name=product.title, sku=product.sku, quantity=50)
                roll = WarehouseProductItem.objects.create(unit_cost_base=Decimal("1"),
                    product=wp, quantity=Decimal("50.00"),
                    quantity_remaining=Decimal("50.00"), barcode=f"BC{pack_no}{i}")
                OrderStockReservation.objects.create(
                    order=self.order, order_item=item, stock_item=roll,
                    warehouse_product=wp, quantity=Decimal("32.45"), pack=pack)

    def test_rows_carry_the_product_group(self):
        pack = self.order.packs.get(pack_number=1)
        groups = [r["product_group"] for r in _pack_roll_rows(pack)]
        self.assertEqual(groups, ["Fabric", "Bed linen"])

    def test_an_ungrouped_product_falls_back_to_a_dash(self):
        Product.objects.update(category=None)
        pack = self.order.packs.get(pack_number=1)
        self.assertEqual([r["product_group"] for r in _pack_roll_rows(pack)], ["-", "-"])

    def test_item_numbers_run_across_packages_not_within_them(self):
        self.client.force_login(
            User.objects.create_superuser("t", "t@t.com", "pw"))
        resp = self.client.get(
            reverse("operating:order_packing_list", kwargs={"pk": self.order.pk}))
        self.assertEqual(resp.status_code, 200)
        rows = [r for p in resp.context["packs"] for r in p.rows]
        self.assertEqual([r["item_no"] for r in rows], [1, 2, 3, 4])

    def test_rows_carry_the_variant(self):
        """Attribute values are stored in lower case (`light cream`); the
        column prints them the way the warehouse picker does."""
        pack = self.order.packs.get(pack_number=1)
        self.assertEqual([r["variant"] for r in _pack_roll_rows(pack)],
                         ["Light Cream", "-"])

    def test_a_product_with_no_variants_prints_a_dash(self):
        self.assertEqual(_variant_label(None), "-")

    def test_multiple_attributes_are_joined(self):
        v = ProductVariant.objects.create(
            product=Product.objects.first(), variant_sku="V-MULTI")
        width = ProductVariantAttribute.objects.create(name="width")
        for attr, value in ((self.colour, "dark beige"), (width, "150cm")):
            row, _ = ProductVariantAttributeValue.objects.get_or_create(
                product_variant_attribute=attr,
                product_variant_attribute_value=value)
            v.product_variant_attribute_values.add(row)
        self.assertEqual(_variant_label(v), "Dark Beige / 150Cm")

    def test_the_pdf_opens_in_a_tab_instead_of_downloading(self):
        resp = self.client.get(
            reverse("operating:order_packing_list_pdf", kwargs={"pk": self.order.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertTrue(resp["Content-Disposition"].startswith("inline;"))
        self.assertTrue(resp.content.startswith(b"%PDF"))

    def test_a_package_taller_than_a_page_runs_onto_the_next(self):
        """Order 297 failed with a LayoutError: its package 6 was one
        merged cell taller than a page. Every page now opens on the
        package number."""
        from reportlab.platypus import Table
        pack = self.order.packs.get(pack_number=1)
        reservation = pack.stock_reservations.first()
        for i in range(60):
            reservation.pk = None
            reservation.save()
        firsts = []
        real_draw = Table.draw

        def draw(tbl):
            if len(tbl._colWidths) == 8:
                cell = tbl._cellvalues[1][0]
                para = cell[0] if isinstance(cell, (list, tuple)) else cell
                firsts.append(para.getPlainText() if para else "")
            return real_draw(tbl)

        with patch.object(Table, "draw", draw):
            resp = self.client.get(reverse("operating:order_packing_list_pdf",
                                           kwargs={"pk": self.order.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertGreater(len(firsts), 1)
        self.assertTrue(all(f.startswith("1") for f in firsts), firsts)

    def _pdf_barcode_cells(self):
        """Build the PDF and return (column width, [(code, font size)])."""
        from reportlab.platypus import SimpleDocTemplate, Table
        captured = []
        real_build = SimpleDocTemplate.build

        def build(doc, story, *a, **kw):
            captured.extend(story)
            return real_build(doc, story, *a, **kw)

        with patch.object(SimpleDocTemplate, "build", build):
            self.client.get(reverse("operating:order_packing_list_pdf",
                                    kwargs={"pk": self.order.pk}))
        tbl = next(f for f in captured if isinstance(f, Table) and len(f._colWidths) == 8)
        cells = []
        for row in tbl._cellvalues[1:]:
            cell = row[5]
            para = cell[0] if isinstance(cell, (list, tuple)) else cell
            cells.append((para.getPlainText(), para.style.fontSize, para.style.fontName,
                          para.style.wordWrap))
        return tbl._colWidths[5], cells

    def test_every_barcode_fits_its_column(self):
        """A barcode cannot wrap. LZK0300003477 is 26mm at 9pt and used
        to spill out of a 28mm column (18mm once padded)."""
        from reportlab.pdfbase.pdfmetrics import stringWidth
        codes = ["LZK0300003477", "8690000000001", "Z14200001609",
                 "W" * 30]   # far longer than anything on file
        for roll, code in zip(WarehouseProductItem.objects.order_by("pk"), codes):
            roll.barcode = code
            roll.save(update_fields=["barcode"])
        width, cells = self._pdf_barcode_cells()
        self.assertEqual(sorted(c[0] for c in cells), sorted(codes))
        for code, size, font, wrap in cells:
            with self.subTest(code=code):
                if code == "W" * 30:
                    # Too long for any column: smaller, and allowed to break.
                    self.assertLess(size, 9)
                    self.assertEqual(wrap, "CJK")
                else:
                    self.assertEqual(size, 9)
                    self.assertLessEqual(stringWidth(code, font, size) + 10, width)

    def test_the_longest_barcode_on_file_still_fits_on_one_line(self):
        from reportlab.pdfbase.pdfmetrics import stringWidth
        code = "LZK030000347712345"   # 18 characters, the longest in prod
        roll = WarehouseProductItem.objects.order_by("pk").first()
        roll.barcode = code
        roll.save(update_fields=["barcode"])
        width, cells = self._pdf_barcode_cells()
        _, size, font, wrap = next(c for c in cells if c[0] == code)
        self.assertEqual(size, 9)
        self.assertLessEqual(stringWidth(code, font, size) + 10, width)

    def test_the_table_still_spans_the_page(self):
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Table
        captured = []
        real_build = SimpleDocTemplate.build
        with patch.object(SimpleDocTemplate, "build",
                          lambda d, s, *a, **k: (captured.extend(s), real_build(d, s, *a, **k))):
            self.client.get(reverse("operating:order_packing_list_pdf",
                                    kwargs={"pk": self.order.pk}))
        tbl = next(f for f in captured if isinstance(f, Table) and len(f._colWidths) == 8)
        self.assertAlmostEqual(sum(tbl._colWidths), 180 * mm, places=3)

    def test_the_excel_is_the_downloadable_editable_copy(self):
        resp = self.client.get(
            reverse("operating:export_packing_list_excel", kwargs={"pk": self.order.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp["Content-Disposition"].startswith("attachment;"))

        import io
        import openpyxl
        ws = openpyxl.load_workbook(io.BytesIO(resp.content)).active
        self.assertEqual(ws["A1"].value, "DEMFIRAT\u00ae | Karven Home Collection")
        self.assertEqual(ws["A2"].value, f"Packing List {self.order.pk}")
        self.assertEqual(
            [c.value for c in ws[7]],
            ["Pack", "No", "Product", "Variant", "Product Group", "SKU",
             "Barcode", "Meters", "Net kg", "Gross kg"])
        # One merged block per package, down its own items.
        self.assertIn("A8:A9", [str(m) for m in ws.merged_cells.ranges])
        tail = [[c for c in row if c is not None]
                for row in ws.iter_rows(min_row=ws.max_row - 4, values_only=True)]
        # No GSM and no sack weighed: the weights are blanks, not zeros.
        self.assertEqual(tail, [["Total Packages", 2], ["Total Items", 4],
                                ["Total Meters", 129.8], ["Total Net kg", "-"],
                                ["Total Gross kg", "-"]])

    def test_totals_say_items_not_rolls(self):
        """"Rolls" only makes sense for fabric; the same list also
        carries curtains and bed linen."""
        import io
        import openpyxl
        resp = self.client.get(
            reverse("operating:export_packing_list_excel", kwargs={"pk": self.order.pk}))
        ws = openpyxl.load_workbook(io.BytesIO(resp.content)).active
        text = " ".join(str(c.value) for row in ws.iter_rows() for c in row)
        self.assertIn("Total Items", text)
        self.assertNotIn("Rolls", text)


class LongDate(TestCase):
    def test_english_reads_month_day_year(self):
        from datetime import date
        self.assertEqual(_long_date(date(2026, 8, 20), False), "August 20, 2026")

    def test_turkish_reads_day_month_year(self):
        from datetime import date
        from django.utils import translation
        # The month's name follows the active language, as on the page.
        with translation.override("tr"):
            self.assertEqual(_long_date(date(2026, 8, 20), True), "20 A\u011fustos 2026")


class BrandHeader(TestCase):
    """Every document an order produces signs with the name held on the
    ledger BOOK, not the short BRAND_NAME used for UI chrome."""

    LOCKUP = "DEMFIRAT® | Karven Home Collection"

    def setUp(self):
        from accounting.models import Book
        self.book = Book.objects.create(name="DEMFIRAT",
                                        brand_name=self.LOCKUP)
        self.order = Order.objects.create(order_number="DK0000270")
        self.client.force_login(
            User.objects.create_superuser("b", "b@b.com", "pw"))

    def test_the_brand_headline_prints_in_the_brand_colour(self):
        """#944F05 — the same colour the warehouse product sheet already
        signs with. It is a brand decision, not a styling detail, so a
        redesign of this stylesheet should have to say so out loud."""
        printed = self.client.get(
            reverse("operating:order_print", kwargs={"pk": self.order.pk}),
            {"html": "1"},
        ).content.decode()
        brand_rule = re.search(r"\.hdr \.brand \{[^}]*\}", printed)
        self.assertIsNotNone(brand_rule, "the brand headline rule is gone")
        self.assertIn("#944F05", brand_rule.group(0))

    def _header(self, order):
        printed = self.client.get(
            reverse("operating:order_print", kwargs={"pk": order.pk}),
            {"html": "1"},
        ).content.decode()
        header = re.search(r'<table class="hdr".*?</table>', printed, re.S)
        self.assertIsNotNone(header, "the print header is gone")
        # The house's address prints between the name and the number; these
        # tests are about the two of them (see the address's own test).
        header = re.sub(r'<div class="house-addr">.*?</div>', " ", header.group(0), flags=re.S)
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", header)).strip()

    def test_the_house_address_prints_under_the_name(self):
        from erp.models import BrandProfile
        profile = BrandProfile.get()
        profile.address = "Ergene 1. OSB Mah. D100 Cad. No 38\nErgene / Tekirdağ"
        profile.save()
        printed = self.client.get(reverse("operating:order_print", kwargs={"pk": self.order.pk}),
                                  {"html": "1"}).content.decode()
        self.assertIn('<div class="house-addr">Ergene 1. OSB Mah. D100 Cad. No 38<br>Ergene / Tekirdağ</div>',
                      printed)

    def test_the_sheet_names_itself_under_the_brand(self):
        """The number under the brand, alone — the chip on the right says
        it is an order, so the line does not say it twice."""
        header = self._header(self.order)
        self.assertIn(f"{self.LOCKUP} DK0000270", header)
        self.assertNotIn("Order DK0000270", header)
        self.assertTrue(header.endswith("ORDER"), header)

    def test_an_order_with_no_number_of_its_own_is_named_by_id(self):
        """The orders that predate ORD- numbering: they were never given
        one and are not being given one now, so the id is the only
        reference they have. It takes a # — that is what marks it as an id
        rather than a reference someone assigned."""
        legacy = Order.objects.create()
        Order.objects.filter(pk=legacy.pk).update(order_number=None)
        legacy.refresh_from_db()
        self.assertIn(f"{self.LOCKUP} #{legacy.pk} ", self._header(legacy))

    def test_a_real_order_number_is_not_given_a_hash(self):
        """"Order #DK0000270" reads as a mistake: the hash belongs to a
        raw id, and an assigned reference is already formatted."""
        self.assertNotIn("#DK0000270", self._header(self.order))

    def test_editing_the_book_changes_every_document(self):
        """The point of moving this onto the book: one edit, and the
        order print, its Excel and the packing list all follow."""
        import io
        import openpyxl
        self.book.brand_name = "KARVEN | Contract Textiles"
        self.book.save(update_fields=["brand_name"])

        printed = self.client.get(
            reverse("operating:order_print", kwargs={"pk": self.order.pk}),
            {"html": "1"},
        ).content.decode()
        self.assertIn("KARVEN | Contract Textiles", printed)
        self.assertNotIn(self.LOCKUP, printed)

        for name in ("order_excel", "export_packing_list_excel"):
            ws = openpyxl.load_workbook(io.BytesIO(self.client.get(
                reverse(f"operating:{name}", kwargs={"pk": self.order.pk})
            ).content)).active
            self.assertEqual(ws["A1"].value, "KARVEN | Contract Textiles", name)

    def test_a_blank_book_name_falls_back_to_the_brand_default(self):
        self.book.brand_name = ""
        self.book.save(update_fields=["brand_name"])
        self.assertEqual(self.book.effective_brand_name, self.LOCKUP)

    def test_the_printable_order_defaults_to_the_lockup(self):
        resp = self.client.get(
            reverse("operating:order_print", kwargs={"pk": self.order.pk}),
            {"html": "1"})
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn(self.LOCKUP, body)
        # Not shouted: the old template ran BRAND_NAME through |upper.
        self.assertNotIn("KARVEN HOME COLLECTION", body)

    def test_the_order_excel_signs_the_same_way(self):
        import io
        import openpyxl
        resp = self.client.get(
            reverse("operating:order_excel", kwargs={"pk": self.order.pk}))
        self.assertEqual(resp.status_code, 200)
        ws = openpyxl.load_workbook(io.BytesIO(resp.content)).active
        self.assertEqual(ws["A1"].value, self.LOCKUP)

    def test_the_packing_list_signs_the_same_way(self):
        import io
        import openpyxl
        resp = self.client.get(
            reverse("operating:export_packing_list_excel",
                    kwargs={"pk": self.order.pk}))
        ws = openpyxl.load_workbook(io.BytesIO(resp.content)).active
        self.assertEqual(ws["A1"].value, self.LOCKUP)


class OrderPrintProductType(TestCase):
    """The printed ORDER identifies its lines the way the packing list
    does — kind of goods and variant NAME. It used to show neither: a
    customer reading it could not tell that "MT-3016" was fabric, nor
    that "MRK00061" was the beige-silver they ordered."""

    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        self.order = Order.objects.create(order_number="DK0000289")
        self.product = Product.objects.create(
            title="MT-3016", sku="MT-3016", price=10,
            category=ProductCategory.objects.create(name="fabric"))
        self.variant = ProductVariant.objects.create(
            product=self.product, variant_sku="MRK00061")
        value, _ = ProductVariantAttributeValue.objects.get_or_create(
            product_variant_attribute=ProductVariantAttribute.objects.create(
                name="colour"),
            product_variant_attribute_value="bej-gumus")
        self.variant.product_variant_attribute_values.add(value)
        OrderItem.objects.create(order=self.order, product=self.product,
                                 quantity=Decimal("81.10"), price=10,
                                 product_variant=self.variant)
        self.client.force_login(
            User.objects.create_superuser("p", "p@t.com", "pw"))

    def _resp(self):
        # ?html=1 — the address itself serves a PDF, and these assertions
        # read the document's markup.
        resp = self.client.get(
            reverse("operating:order_print", kwargs={"pk": self.order.pk}),
            {"html": "1"})
        self.assertEqual(resp.status_code, 200)
        return resp

    def _items(self):
        return self._resp().context["order_items"]

    def _page(self):
        return self._resp().content.decode()

    def test_the_line_says_what_kind_of_goods_it_is(self):
        self.assertEqual(self._items()[0].product_group_label, "Fabric")

    def test_it_reads_the_same_word_the_packing_list_prints(self):
        """Both documents go through _product_group_label, so a customer
        holding the order and the packing list never sees two names for
        one kind of goods."""
        self.assertEqual(self._items()[0].product_group_label,
                         _product_group_label(self.product))

    def test_a_slugged_group_loses_its_underscore(self):
        self.product.category = ProductCategory.objects.create(
            name="ready-made_curtain")
        self.product.save()
        self.assertEqual(self._items()[0].product_group_label,
                         "Ready-made curtain")

    def test_an_unclassified_product_leaves_its_column_empty(self):
        """Both documents have a Group column to fill now. The helper
        still hands back None rather than "-" — the template is what
        decides how an empty cell reads."""
        self.product.category = None
        self.product.save()
        self.assertIsNone(self._items()[0].product_group_label)

    def test_the_line_names_the_variant_AND_gives_its_code(self):
        """The name is what the customer ordered ("Bej-Gumus"); the code
        is what they quote back to order it again. The name once
        replaced the code, which left them nothing to check the colour
        against — both print now, in columns of their own."""
        page = self._page()
        self.assertEqual(self._items()[0].variant_label, "Bej-Gumus")
        self.assertIn("Bej-Gumus", page)
        self.assertIn("MRK00061", page)

    def test_the_variant_reads_the_same_as_on_the_packing_list(self):
        self.assertEqual(self._items()[0].variant_label,
                         _variant_label(self.variant))

    def test_a_variant_with_no_name_drops_the_chip(self):
        self.variant.product_variant_attribute_values.clear()
        self.assertIsNone(self._items()[0].variant_label)

    def test_the_product_and_its_sku_each_hold_a_column(self):
        """The title IS the SKU on 894 of 920 warehouse products. Folded
        onto one line that read "MT-3016 MT-3016", so the SKU was
        suppressed; under a column headed SKU it is the column doing its
        job, and suppressing it would leave a hole in the table."""
        self.assertIn("MT-3016", self._page())

    def test_a_named_product_prints_its_name_and_the_variants_code(self):
        """Under the name goes the variant's SKU, the code the customer
        reorders by — not the parent's, which on most of the catalog
        only repeats the title (see order_print.html)."""
        self.product.title = "Bergamo"
        self.product.save()
        page = self._page()
        self.assertIn("Bergamo", page)
        self.assertIn("MRK00061", page)

    def _query_count(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as cap:
            self._items()
        return len(cap)

    def _add_lines(self, n, start=0):
        for i in range(start, start + n):
            p = Product.objects.create(title=f"P{i}", sku=f"S{i}", price=1,
                                       category=self.product.category)
            v = ProductVariant.objects.create(product=p, variant_sku=f"V{i}")
            v.product_variant_attribute_values.add(
                *self.variant.product_variant_attribute_values.all())
            OrderItem.objects.create(order=self.order, product=p, quantity=1,
                                     price=1, product_variant=v)

    def test_extra_lines_do_not_each_cost_their_own_queries(self):
        """Product group and variant attributes are pulled with the lines
        (select_related + prefetch_related), so a six-line order costs
        the same as an eleven-line one. Without them every line fetched
        its own category and its own attribute M2M.

        Both measurements are taken after the page has been rendered
        once: the first render also pays one-off costs (session, content
        types) that would otherwise swamp the comparison."""
        self._add_lines(5)
        self._items()                      # warm the one-off queries
        before = self._query_count()
        self._add_lines(5, start=5)
        self.assertEqual(self._query_count(), before)
