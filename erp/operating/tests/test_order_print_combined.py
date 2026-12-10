"""Several of one customer's orders on one printable sheet.

A customer who buys from two divisions holds an account in each book —
that is how the ledger is built, and it is right: their money posts in
two places. But they are one person, and asking them to read three
separate sheets for three orders is the ledger's shape leaking onto the
customer's desk.

So: tick the orders on the contact page, print them together. The sheet
records NOTHING — no invoice, no ledger row — which is exactly what lets
it cross books: the receivable stays on each order, in the book it
belongs to, and this is only the page the customer reads.

Run:
    python manage.py test operating.test_order_print_combined
"""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount
from crm.models import Contact
from marketing.models import Product, ProductVariant

from operating.models import Order, OrderItem

User = get_user_model()


class OlegOrders:
    """Three orders for one customer across two books — the split that
    sent this customer three documents. Shared by the printed sheet and
    the Excel of it, which are one document in two formats."""

    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        self.usd = CurrencyCategory.objects.create(
            code="USD", name="US Dollar", symbol="$")
        self.laleli = Book.objects.create(name="Laleli Fabric")
        self.ergene = Book.objects.create(name="Ergene Fabric")

        self.oleg = Contact.objects.create(name="OLEG MOTUZENKO")
        self.someone_else = Contact.objects.create(name="BURSA TEKSTIL")

        self.crepe = Product.objects.create(title="Crepe", sku="KZL000315", price=10)
        self.crepe_black = ProductVariant.objects.create(
            product=self.crepe, variant_sku="KZL000315.BLACK")

        # Two Laleli orders and one from the factory — the split that
        # sent this customer three documents.
        self.laleli_a = self._order(self.laleli, self.oleg, "DK-284",
                                    Decimal("156.00"), Decimal("2.50"))
        self.laleli_b = self._order(self.laleli, self.oleg, "DK-275",
                                    Decimal("40.00"), Decimal("4.41"))
        self.ergene_a = self._order(self.ergene, self.oleg, "DK-291",
                                    Decimal("19.50"), Decimal("4.50"))

        self.boss = User.objects.create_superuser("boss", "b@t.com", "pw")
        self.client.force_login(self.boss)
        self.url = reverse(self.url_name)

    def _order(self, book, contact, number, qty, price):
        current_account, _ = CurrentAccount.objects.get_or_create(
            book=book, contact=contact,
            defaults=dict(code=f"C-{book.pk}-{contact.pk}", name=contact.name,
                          type="customer", default_currency=self.usd))
        order = Order.objects.create(order_number=number, current_account=current_account,
                                     contact=contact)
        OrderItem.objects.create(order=order, product=self.crepe,
                                 product_variant=self.crepe_black,
                                 quantity=qty, price=price)
        return order

    def _get(self, *orders):
        ids = ",".join(str(o.pk) for o in orders)
        resp = self.client.get(self.url, {"ids": ids})
        # A print link stamps itself with the time first; follow that one
        # redirect, not a sign-in one.
        if resp.status_code == 302 and "at=" in resp["Location"]:
            resp = self.client.get(resp["Location"])
        return resp

    def _html(self, *orders):
        """The sheet as the PAGE it is rendered from.

        The address itself now serves a PDF — bytes no assertion can read
        — so anything checking what the document SAYS asks for ?html=1,
        which is the same template, rendered the same way, one step
        before WeasyPrint gets it."""
        ids = ",".join(str(o.pk) for o in orders)
        return self.client.get(self.url, {"ids": ids, "html": "1"})


class CombinedOrderSheet(OlegOrders, TestCase):
    url_name = "operating:order_print_combined"

    # ── what it prints ────────────────────────────────────────────────
    def test_it_totals_every_order_on_the_sheet(self):
        """156.00×2.50 + 40.00×4.41 + 19.50×4.50 = 390.00 + 176.40 + 87.75."""
        resp = self._html(self.laleli_a, self.laleli_b, self.ergene_a)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["order_total"], Decimal("654.15"))
        self.assertEqual(resp.context["order_total_quantity"], Decimal("215.50"))
        self.assertContains(resp, "$654.15")

    def test_each_order_is_named_above_its_own_lines(self):
        """Three orders on one page, and the customer can still tell
        which line came from which."""
        resp = self._html(self.laleli_a, self.laleli_b, self.ergene_a)
        for number in ("DK-284", "DK-275", "DK-291"):
            self.assertContains(resp, number)
        self.assertEqual([g["order"].pk for g in resp.context["order_groups"]],
                         [self.laleli_a.pk, self.laleli_b.pk, self.ergene_a.pk])

    def test_the_masthead_names_every_order(self):
        """A single order's sheet prints its number under the brand. This
        one covers three, so it names all three the way a split order is
        named on its page — never one number alone, which would look like
        it spoke for all of them."""
        import re
        html = self._html(self.laleli_a, self.laleli_b, self.ergene_a).content.decode()
        header = re.search(r'<table class="hdr".*?</table>', html, re.S)
        self.assertIsNotNone(header, "the print header is gone")
        self.assertIn("DK-284 &amp; DK-275 &amp; DK-291", header.group(0))

    def test_it_spans_books(self):
        """The whole point. An Invoice cannot do this — its book is the
        book its money posts to — but this sheet posts nothing."""
        resp = self._get(self.laleli_a, self.ergene_a)
        self.assertEqual(resp.status_code, 200)
        books = {g["order"].current_account.book.name for g in resp.context["order_groups"]}
        self.assertEqual(books, {"Laleli Fabric", "Ergene Fabric"})

    def test_it_writes_nothing(self):
        """No invoice is raised and no ledger row written. The
        receivable already sits on each order; a document that posted
        again would claim the same money twice."""
        from accounting.models_accounts import CurrentAccountMovement, Invoice
        before = (Invoice.objects.count(), CurrentAccountMovement.objects.count())
        self._get(self.laleli_a, self.laleli_b, self.ergene_a)
        self.assertEqual(
            (Invoice.objects.count(), CurrentAccountMovement.objects.count()), before)

    # ── what it refuses ───────────────────────────────────────────────
    def test_two_customers_cannot_share_a_sheet(self):
        """The orders are named by id in a URL anyone can retype. One
        sheet is addressed to one customer."""
        theirs = self._order(self.laleli, self.someone_else, "DK-999",
                             Decimal("10"), Decimal("1"))
        resp = self._get(self.laleli_a, theirs)
        self.assertEqual(resp.status_code, 400)

    def test_an_order_with_no_customer_is_not_printable(self):
        """(None, None, None) matches (None, None, None), so without
        this an unattached order would combine with any other."""
        nobody = Order.objects.create(order_number="DK-NOACCOUNT")
        resp = self._get(nobody)
        self.assertEqual(resp.status_code, 400)

    def test_no_orders_picked(self):
        self.assertEqual(self.client.get(self.url).status_code, 400)
        self.assertEqual(self.client.get(self.url, {"ids": "x"}).status_code, 400)

    def test_a_missing_order_is_not_silently_dropped(self):
        """Printing two of the three asked for would be a wrong total on
        a document the customer is handed."""
        resp = self.client.get(self.url, {"ids": f"{self.laleli_a.pk},9999999"})
        self.assertEqual(resp.status_code, 404)

    def test_a_signed_out_visitor_gets_nothing(self):
        """The sheet carries a customer's prices. Every order with a
        current account is already refused — member_can_use_book says no to a
        viewer with no member — and this covers the one without."""
        self.client.logout()
        resp = self._get(self.laleli_a)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/authentication/signin", resp["Location"])

    def test_a_book_the_viewer_is_not_assigned_is_refused(self):
        """The rule book_guarded applies to an order page, asked here
        per order — a sheet may legitimately span books, but only the
        viewer's own."""
        laleli_only = User.objects.create_user("laleli_only", password="pw")
        laleli_only.member.books.add(self.laleli)
        laleli_only.member.default_book = self.laleli
        laleli_only.member.save()
        self.client.force_login(laleli_only)

        self.assertEqual(self._get(self.laleli_a, self.laleli_b).status_code, 200)
        self.assertEqual(self._get(self.laleli_a, self.ergene_a).status_code, 404)


class CombinedOrderExcel(OlegOrders, TestCase):
    """The same sheet as a spreadsheet."""

    url_name = "operating:order_excel_combined"

    def _book(self, *orders):
        import openpyxl
        from io import BytesIO
        resp = self._get(*orders)
        self.assertEqual(resp.status_code, 200)
        return openpyxl.load_workbook(BytesIO(resp.content)).active

    AMOUNT = 9  # the last column — see COMBINED_HEADS

    @staticmethod
    def _total_row(ws):
        """The TOTAL row — the table's last. The customer's balance is
        written under it, outside the table (see test_order_print_balance)."""
        return next(r for r in range(1, ws.max_row + 1)
                    if ws.cell(r, 1).value == "TOTAL")

    def test_it_comes_to_what_the_printed_sheet_comes_to(self):
        ws = self._book(self.laleli_a, self.laleli_b, self.ergene_a)
        self.assertEqual(ws.cell(self._total_row(ws), self.AMOUNT).value, 654.15)

    def test_money_is_a_number_a_spreadsheet_can_add(self):
        """The point of exporting is to do arithmetic on it, so the
        figures are numbers with a display format — not text that only
        looks like money."""
        ws = self._book(self.laleli_a)
        # int or float — openpyxl reads a whole number back as an int.
        # What matters is that it is not a string that looks like money.
        cell = ws.cell(self._total_row(ws), self.AMOUNT)
        self.assertIsInstance(cell.value, (int, float))
        # A number FORMAT — the sign and separators are display, and
        # what the cell holds is a figure arithmetic can reach.
        self.assertIn("#,##0.00", cell.number_format)

    def test_money_wears_its_sign_as_a_format_not_as_text(self):
        """"$2.45" the cell SHOWS, 2.45 the cell HOLDS. A figure
        carrying its currency as text has to be stripped before it can
        be summed, which is the one thing a spreadsheet is for."""
        ws = self._book(self.laleli_a)
        cell = ws.cell(self._total_row(ws), self.AMOUNT)
        self.assertEqual(cell.number_format, '"$"#,##0.00')
        self.assertIsInstance(cell.value, (int, float))
        for row in ws.iter_rows(min_row=1, values_only=True):
            for v in row:
                if isinstance(v, str):
                    self.assertNotIn("0.00 USD", v)

    def test_the_heading_still_names_the_currency(self):
        """More than one currency signs itself "$"."""
        heads = [c.value for c in self._book(self.laleli_a)[10]]
        self.assertIn("Price (USD)", heads)
        self.assertIn("Amount (USD)", heads)

    def test_a_long_product_name_breaks_across_lines_in_its_column(self):
        """The cells wrap already, but openpyxl writes no row heights
        and Excel then leaves the row one line tall, so a 40-character
        name ran off the side of its column instead of breaking inside
        it."""
        long_name = Product.objects.create(
            title="GREK TAŞLI VE İNCİ EKRU İNCİ BEYAZ ZEMİN",
            sku="HKN00011", price=10)
        OrderItem.objects.create(order=self.laleli_a, product=long_name,
                                 product_variant=ProductVariant.objects.create(
                                     product=long_name, variant_sku="HKN00011.1"),
                                 quantity=Decimal("150"), price=Decimal("4.50"))
        ws = self._book(self.laleli_a)
        row = next(r for r in range(11, ws.max_row + 1)
                   if str(ws.cell(r, 1).value or "").startswith("GREK"))
        # Broken where the rule says, not where the column happens to
        # run out: four words a line, so eight words come out square.
        self.assertEqual(ws.cell(row, 1).value,
                         "GREK TAŞLI VE İNCİ\nEKRU İNCİ BEYAZ ZEMİN")
        self.assertTrue(ws.cell(row, 1).alignment.wrap_text)
        self.assertGreaterEqual(ws.row_dimensions[row].height or 0, 27)
        # A short name is left alone rather than padded to match.
        short = next(r for r in range(11, ws.max_row + 1)
                     if ws.cell(r, 1).value == "Crepe")
        self.assertIsNone(ws.row_dimensions[short].height)

    def test_a_name_of_four_words_or_fewer_is_left_whole(self):
        four = Product.objects.create(title="Ekru Grek Taşlı İnci",
                                      sku="PIL01", price=1)
        OrderItem.objects.create(order=self.laleli_a, product=four,
                                 product_variant=ProductVariant.objects.create(
                                     product=four, variant_sku="PIL01.1"),
                                 quantity=Decimal("1"), price=Decimal("1"))
        titles = [self._book(self.laleli_a).cell(r, 1).value
                  for r in range(11, 40)]
        self.assertIn("Ekru Grek Taşlı İnci", titles)

    def test_the_total_row_stands_out_from_the_lines_it_totals(self):
        """At the foot of thirty half-bold rows, bold alone is not a
        difference anyone sees."""
        ws = self._book(self.laleli_a, self.laleli_b, self.ergene_a)
        last = self._total_row(ws)
        line = last - 1
        for c in range(1, 10):
            total, item = ws.cell(last, c), ws.cell(line, c)
            self.assertEqual(total.fill.fgColor.rgb, "FFF3F6F8")
            self.assertEqual(total.border.top.style, "medium")
            self.assertEqual(total.border.bottom.style, "double")
            self.assertNotEqual(total.fill.fgColor.rgb, item.fill.fgColor.rgb)
        self.assertGreater(ws.cell(last, 9).font.size, ws.cell(line, 9).font.size)

    def test_it_prints_onto_a_page(self):
        """Nine columns do not fit a portrait page, and a sheet that
        spills its last two columns onto pages of their own is not a
        document anyone can hand over."""
        ws = self._book(self.laleli_a, self.laleli_b, self.ergene_a)
        self.assertEqual(ws.page_setup.orientation, "landscape")
        self.assertTrue(ws.sheet_properties.pageSetUpPr.fitToPage)
        self.assertEqual(ws.page_setup.fitToWidth, 1)
        # 0 means "as many pages tall as it takes" — only the WIDTH is
        # being forced onto one page.
        self.assertEqual(ws.page_setup.fitToHeight, 0)
        # The column headings repeat, so page two can be read at all.
        self.assertTrue(ws.print_title_rows)

    def test_rows_added_after_the_total_still_print(self):
        """A print area was set here once, ending at the totals row, so
        a "Previous Balance" line typed underneath it printed as
        nothing at all. The sheet is handed over to be worked in: what
        prints must be what it holds, not what it held when it was
        made."""
        ws = self._book(self.laleli_a, self.ergene_a)
        # openpyxl reads an unset area back as "", not None.
        self.assertFalse(ws.print_area)

    def test_every_column_is_as_wide_as_its_content_and_no_wider(self):
        """Fixed widths were guesses, generous where they should have
        been tight and tight where a heading needed room."""
        from openpyxl.utils import get_column_letter
        from operating.order_excel import _display_len
        long_name = Product.objects.create(
            title="GREK TAŞLI VE İNCİ EKRU İNCİ BEYAZ ZEMİN",
            sku="HKN00011", price=10)
        OrderItem.objects.create(order=self.laleli_a, product=long_name,
                                 product_variant=ProductVariant.objects.create(
                                     product=long_name, variant_sku="HKN00011.1"),
                                 quantity=Decimal("150"), price=Decimal("4.50"))
        ws = self._book(self.laleli_a)
        head = 10

        for c in range(1, 10):
            width = ws.column_dimensions[get_column_letter(c)].width
            # As it READS: "156.00 m" is what a quantity cell shows.
            widest = max(_display_len(ws.cell(r, c))
                         for r in range(head, self._total_row(ws) + 1))
            # Wide enough for what is in it...
            self.assertGreaterEqual(width, widest)
            # ...and not wide enough to be holding room for anything
            # else. The heading gets three characters more than its
            # label for the filter's dropdown, which sits in the cell.
            self.assertLessEqual(width, widest + 5)

        # "Group" holds "Fabric"; "Product" holds four words of a name.
        self.assertLess(ws.column_dimensions["E"].width,
                        ws.column_dimensions["A"].width)

    def test_a_heading_is_not_hidden_behind_its_own_filter_arrow(self):
        """"Price (USD)" is eleven characters in a column whose figures
        are seven, so the column is sized by the heading — and the
        dropdown sits on top of the last of it."""
        ws = self._book(self.laleli_a)
        self.assertGreaterEqual(ws.column_dimensions["H"].width,
                                len("Price (USD)") + 3)

    def test_the_wordmark_gets_a_row_tall_enough_to_hold_it(self):
        """20pt type in a row sized for 11pt loses its descenders under
        the row beneath."""
        self.assertGreaterEqual(self._book(self.laleli_a).row_dimensions[1].height, 26)

    def test_it_is_delivered_as_a_spreadsheet(self):
        resp = self._get(self.laleli_a)
        self.assertIn("spreadsheetml.sheet", resp["Content-Type"])
        self.assertIn("attachment;", resp["Content-Disposition"])
        self.assertIn("OLEG MOTUZENKO", resp["Content-Disposition"])

    def test_it_refuses_what_the_printed_sheet_refuses(self):
        """Both go through select_combined_orders — a rule enforced in
        only one of two formats is not a rule."""
        theirs = self._order(self.laleli, self.someone_else, "DK-999",
                             Decimal("10"), Decimal("1"))
        self.assertEqual(self._get(self.laleli_a, theirs).status_code, 400)
        self.assertEqual(self.client.get(self.url).status_code, 400)
        self.assertEqual(
            self.client.get(self.url,
                            {"ids": f"{self.laleli_a.pk},9999999"}).status_code, 404)

    def test_a_signed_out_visitor_gets_nothing(self):
        self.client.logout()
        self.assertEqual(self._get(self.laleli_a).status_code, 302)

    def test_it_carries_the_variant_name_and_both_codes(self):
        ws = self._book(self.laleli_a)
        heads = [ws.cell(r, c).value
                 for r in range(1, ws.max_row + 1) for c in range(1, 10)]
        for h in ("Product", "SKU", "Variant", "Variant SKU", "Group",
                  "Quantity", "Packs"):
            self.assertIn(h, heads)


class SingleOrderPrintUnchanged(TestCase):
    """The one-order sheet builds its rows through the same helper now.
    It must still print exactly what it printed before — one order needs
    no per-order heading above its lines."""

    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        book = Book.objects.create(name="Laleli Fabric")
        current_account = CurrentAccount.objects.create(
            book=book, code="C-1", name="Oleg", type="customer",
            default_currency=usd)
        self.order = Order.objects.create(order_number="DK-284", current_account=current_account,
                                          contact=Contact.objects.create(name="OLEG"))
        crepe = Product.objects.create(title="Crepe", sku="KZL000315", price=10)
        OrderItem.objects.create(
            order=self.order, product=crepe,
            product_variant=ProductVariant.objects.create(
                product=crepe, variant_sku="KZL000315.BLACK"),
            quantity=Decimal("156.00"), price=Decimal("2.50"))
        self.client.force_login(User.objects.create_superuser("boss", "b@t.com", "pw"))

    def test_it_still_prints_its_total(self):
        resp = self.client.get(
            reverse("operating:order_print", kwargs={"pk": self.order.pk}),
            {"html": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["order_total"], Decimal("390.00"))
        self.assertContains(resp, "$390.00")

    def test_it_carries_no_group_heading(self):
        resp = self.client.get(
            reverse("operating:order_print", kwargs={"pk": self.order.pk}),
            {"html": "1"})
        self.assertEqual(len(resp.context["order_groups"]), 1)
        self.assertNotContains(resp, 'class="grp"')


class OrderUnitsAndPacks(TestCase):
    """A line says what its quantity is counted in and what its packs
    are: cloth is meters on rolls, curtain sets are pieces in boxes."""

    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.order = Order.objects.create(order_number="DK-296",
                                          contact=Contact.objects.create(name="OLEG"))
        self.crepe = Product.objects.create(title="Crepe", sku="KZL000315", price=10,
                                            unit="m", pack_type="roll")
        OrderItem.objects.create(order=self.order, product=self.crepe,
                                 product_variant=ProductVariant.objects.create(
                                     product=self.crepe, variant_sku="KZL000315.BLACK"),
                                 quantity=Decimal("156.00"), price=Decimal("2.50"))
        self.client.force_login(User.objects.create_superuser("boss", "b@t.com", "pw"))

    def _print(self, **params):
        return self.client.get(
            reverse("operating:order_print", kwargs={"pk": self.order.pk}),
            {"html": "1", **params})

    def _excel(self):
        import openpyxl
        from io import BytesIO
        resp = self.client.get(
            reverse("operating:order_excel", kwargs={"pk": self.order.pk}))
        self.assertEqual(resp.status_code, 200)
        return openpyxl.load_workbook(BytesIO(resp.content)).active

    def test_fabric_prints_in_meters(self):
        resp = self._print()
        # Tied with a non-breaking space: the quantity column is narrow
        # enough that a plain space put the "m" on a line of its own.
        self.assertContains(resp, "156.00&nbsp;m")
        self.assertEqual(resp.context["order_total_unit"], "m")

    def test_mixed_units_total_names_no_unit(self):
        sets = Product.objects.create(title="Curtain set", sku="CS1", price=10,
                                      unit="piece", pack_type="box")
        OrderItem.objects.create(order=self.order, product=sets,
                                 product_variant=ProductVariant.objects.create(
                                     product=sets, variant_sku="CS1.1"),
                                 quantity=Decimal("4"), price=Decimal("20"))
        resp = self._print()
        self.assertContains(resp, "4.00&nbsp;pcs")
        self.assertEqual(resp.context["order_total_unit"], "")

    def test_pack_count_names_the_pack(self):
        from operating.order_excel import _packs_format
        self.assertEqual(_packs_format("roll"), '[=1]0" roll";#,##0" rolls"')
        self.assertEqual(_packs_format(None), '[=1]0" pack";#,##0" packs"')

    def test_excel_quantity_shows_meters_and_stays_a_number(self):
        ws = self._excel()
        row = next(r for r in ws.iter_rows() if r[0].value == "Crepe")
        self.assertEqual(row[3].value, 156)
        self.assertEqual(row[3].number_format, '#,##0.00" m"')
        self.assertEqual(row[4].number_format, '[=1]0" roll";#,##0" rolls"')
        self.assertEqual(row[5].number_format, '"$"#,##0.00')
        self.assertEqual(row[6].value, 390)


class OrderPrintIsAPdf(TestCase):
    """The order sheet is rendered to a PDF here, not left to whichever
    browser the reader happened to open it in.

    What the reader used to get was Chrome's idea of the page — its URL
    and page number stamped across the margins unless they knew to turn
    that off, and nothing useful at all from a phone. Now the same file
    arrives for everyone, the way the packing list always has.
    """

    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.order = Order.objects.create(order_number="DK-284",
                                          contact=Contact.objects.create(name="OLEG"))
        crepe = Product.objects.create(title="Crepe", sku="KZL000315", price=10)
        OrderItem.objects.create(
            order=self.order, product=crepe,
            product_variant=ProductVariant.objects.create(
                product=crepe, variant_sku="KZL000315.BLACK"),
            quantity=Decimal("156.00"), price=Decimal("2.50"))
        self.client.force_login(User.objects.create_superuser("boss", "b@t.com", "pw"))
        self.url = reverse("operating:order_print", kwargs={"pk": self.order.pk})

    def test_the_print_address_serves_a_pdf(self):
        resp = self.client.get(self.url, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertTrue(resp.content.startswith(b"%PDF-"))

    def test_it_opens_in_a_tab_under_the_customer_and_order_number(self):
        """Inline, not an attachment: a document to read, and to hand on
        from there — the Excel export is the one you download. The
        customer first, so a saved copy says whose it is."""
        resp = self.client.get(self.url, follow=True)
        today = timezone.localdate().isoformat()
        self.assertRegex(resp["Content-Disposition"],
                         rf'^inline; filename="OLEG - order_DK-284 {today} ([1-9]|1[0-2])\.[0-5]\d [AP]M\.pdf"$')

    def test_each_print_gets_an_address_of_its_own(self):
        """A phone reopened the file it had downloaded from the same link
        weeks before. The link is sent on to itself stamped with now; a
        stamp older than a minute is renewed; the page (?html=1) keeps
        its address."""
        import time
        from urllib.parse import parse_qs, urlparse
        first = self.client.get(self.url)
        self.assertEqual(first.status_code, 302)
        self.assertIn("no-store", first["Cache-Control"])
        at = parse_qs(urlparse(first["Location"]).query)["at"][0]
        self.assertLessEqual(abs(int(at) - time.time()), 5)
        self.assertEqual(self.client.get(first["Location"])["Content-Type"], "application/pdf")
        stale = self.client.get(self.url, {"at": str(int(time.time()) - 3600)})
        self.assertEqual(stale.status_code, 302)
        self.assertNotIn(f"at={int(time.time()) - 3600}", stale["Location"])
        self.assertEqual(self.client.get(self.url, {"html": "1"}).status_code, 200)

    def test_no_browser_keeps_a_copy(self):
        """A phone that kept an earlier copy showed its figures instead
        of today's; the PDF and the page alike are never cached."""
        for params in ({}, {"html": "1"}):
            resp = self.client.get(self.url, params, follow=True)
            self.assertIn("no-store", resp["Cache-Control"])

    def test_the_page_itself_is_still_reachable(self):
        """?html=1 — how the design is worked on, and the way back if a
        PDF ever comes out wrong."""
        resp = self.client.get(self.url, {"html": "1"})
        self.assertEqual(resp["Content-Type"], "text/html; charset=utf-8")
        self.assertContains(resp, "DK-284")

    def test_a_host_that_cannot_render_still_serves_the_document(self):
        """WeasyPrint needs Pango as a system library. Where it is
        missing the reader gets the page and their browser's print
        dialog — the old behaviour — rather than a 500 on the document
        they are trying to hand to a customer."""
        with patch("erp.pdf_render.render_pdf", side_effect=OSError("no pango")):
            resp = self.client.get(self.url, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/html; charset=utf-8")
        # The auto-print script is what makes the fallback usable.
        self.assertContains(resp, "window.print()")


class WhoTheCustomerIs(TestCase):
    """The card says what kind of customer it is with the icon the side
    menu uses for them, not with the word CONTACT or COMPANY."""

    # lucide 0.460.0, the version base.html loads — drawn inline because
    # nothing runs lucide.createIcons() on the way to a PDF.
    USERS = 'd="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"'
    BUILDING = 'd="M6 22V4a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v18Z"'

    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.product = Product.objects.create(title="Crepe", sku="KZL000315", price=10)
        self.variant = ProductVariant.objects.create(
            product=self.product, variant_sku="KZL000315.BLACK")
        self.client.force_login(User.objects.create_superuser("boss", "b@t.com", "pw"))

    def _order_for(self, **who):
        order = Order.objects.create(order_number="DK-284", **who)
        OrderItem.objects.create(order=order, product=self.product,
                                 product_variant=self.variant,
                                 quantity=Decimal("156.00"), price=Decimal("2.50"))
        return self.client.get(
            reverse("operating:order_print", kwargs={"pk": order.pk}), {"html": "1"})

    def test_a_contact_gets_the_contacts_icon(self):
        resp = self._order_for(contact=Contact.objects.create(name="OLEG"))
        self.assertContains(resp, self.USERS)
        self.assertNotContains(resp, self.BUILDING)
        # The word it replaces is gone from the card.
        self.assertNotContains(resp, '<div class="role">Contact</div>', html=False)

    def test_a_company_gets_the_companies_icon(self):
        from crm.models import Company
        resp = self._order_for(company=Company.objects.create(name="BURSA TEKSTIL"))
        self.assertContains(resp, self.BUILDING)
        self.assertNotContains(resp, self.USERS)


class TheCreditAtTheFootOfEveryPage(TestCase):
    """The Nejum credit is drawn in the page's bottom MARGIN.

    It used to be `position: fixed`, which repeats on every page but
    reserves no room, so on a document that ran to two pages the last
    lines of the table and the credit were printed over each other.
    """

    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.order = Order.objects.create(order_number="DK-284",
                                          contact=Contact.objects.create(name="OLEG"))
        crepe = Product.objects.create(title="Crepe", sku="KZL000315", price=10)
        OrderItem.objects.create(
            order=self.order, product=crepe,
            product_variant=ProductVariant.objects.create(
                product=crepe, variant_sku="KZL000315.BLACK"),
            quantity=Decimal("156.00"), price=Decimal("2.50"))
        self.client.force_login(User.objects.create_superuser("boss", "b@t.com", "pw"))

    def _rendered(self, is_pdf):
        from django.template.loader import render_to_string
        from operating.views import OrderPrint

        request = self.client.get(
            reverse("operating:order_print", kwargs={"pk": self.order.pk}),
            {"html": "1"}).wsgi_request
        view = OrderPrint()
        view.request, view.object, view.kwargs = request, self.order, {"pk": self.order.pk}
        return render_to_string("operating/order_print.html",
                                {**view.get_context_data(object=self.order),
                                 "is_pdf": is_pdf}, request=request)

    def test_the_page_keeps_a_margin_for_it(self):
        html = self._rendered(is_pdf=True)
        self.assertIn("@bottom-center { content: element(nejum); }", html)
        self.assertIn("position: running(nejum)", html)
        # One figure on all four sides, and the body adds none of its
        # own — a padding pads the start and end of the flow once, so
        # page two began hard against the top edge while page one had
        # room. Both are what keeps every page's margins identical.
        self.assertIn("@page { margin: 12mm; }", html)
        self.assertIn("body { padding: 0; }", html)
        # The declaration, not the word: the stylesheet's comment still
        # explains what it used to be.
        self.assertNotIn("position: fixed;", html)

    def test_it_starts_on_page_one(self):
        """A running element appears from the page it is REACHED on, so
        at the foot of the document it printed on the last page alone."""
        html = self._rendered(is_pdf=True)
        self.assertLess(html.index('class="nejum"'), html.index('class="hdr"'))

    def test_the_fallback_keeps_it_under_the_footer(self):
        """No margin boxes in a browser, so there it stays in the flow,
        where a reader expects it — once, at the end."""
        html = self._rendered(is_pdf=False)
        self.assertGreater(html.index('class="nejum"'), html.index('class="foot"'))
