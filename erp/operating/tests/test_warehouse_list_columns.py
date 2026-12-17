"""What the warehouse product list says about cost and about place.

Two claims the columns have to keep:

* Unit cost is the quantity-weighted average of the stock standing on the
  floor — the same figure the Total beside it is built from. It used to be
  the SKU's last-purchase price, so a row read "$5.00 x 100 m = $400" and
  nobody could tell which of the two numbers was lying.
* A combined (ortak) warehouse pools several members' shelves into one
  list, so every row has to say which shelf it came off.

Run with:
    python manage.py test operating.test_warehouse_list_columns
"""
import re
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory

from operating.models import Warehouse, WarehouseProduct, WarehouseProductItem


def _cell(html, label):
    """The text of the row cell carrying this data-label, tags stripped.

    Scoped rather than a bare assertIn: the page is full of money and of
    warehouse names, and a substring match would happily pass on somebody
    else's.
    """
    m = re.search(r'<td[^>]*data-label="%s"[^>]*>(.*?)</td>' % label,
                  html, re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1))).strip() if m else None


class UnitCostIsTheWeightedAverage(TestCase):
    def setUp(self):
        usd = CurrencyCategory.objects.create(
            code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Ergene Fabric", base_currency=usd)
        self.wh = Warehouse.objects.create(
            name="Ergene Fabrika", accounting_book=self.book)
        # cost_usd is the LAST purchase price — deliberately far from what
        # the stock on the floor actually cost, so a column reading from it
        # cannot pass by accident.
        self.wp = WarehouseProduct.objects.create(
            warehouse=self.wh, name="seta grey", sku="SETA-1",
            quantity=Decimal("300"), cost_usd=Decimal("9.99"),
            purchase_price=Decimal("9.99"), purchase_currency="USD")

        user = get_user_model().objects.create_user("wh", password="pw")
        user.member.books.add(self.book)
        user.member.default_book = self.book
        user.member.save()
        self.client.force_login(user)

    def _top(self, meters, cost, code):
        return WarehouseProductItem.objects.create(
            product=self.wp, quantity=Decimal(meters),
            quantity_remaining=Decimal(meters), barcode=f"BC-{code}",
            status="in_stock",
            unit_cost_base=Decimal(cost) if cost is not None else None)

    def _list(self, **params):
        resp = self.client.get(
            reverse("operating:warehouse_detail", args=[self.wh.pk]), params)
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_it_averages_by_meter_not_by_stock_item(self):
        """A 5 m remnant must not weigh as much as a 295 m bolt."""
        self._top("295", "4.00", "a")
        self._top("5", "20.00", "b")
        # (295 x 4 + 5 x 20) / 300 = 4.2667. A plain mean of the two items
        # would report 12.00 — nearly triple.
        self.assertEqual(_cell(self._list(), "Unit cost"), "$4.27")

    def test_it_is_not_the_skus_last_purchase_price(self):
        self._top("300", "4.00", "a")
        html = self._list()
        self.assertEqual(_cell(html, "Unit cost"), "$4.00")
        self.assertNotIn("$9.99", html)

    def test_unit_cost_times_stock_comes_to_the_total_beside_it(self):
        """The whole point: one row, one arithmetic."""
        self._top("300", "4.00", "a")
        html = self._list()
        self.assertEqual(_cell(html, "Unit cost"), "$4.00")
        self.assertEqual(_cell(html, "Total"), "$1,200.00")

    def test_the_sign_is_the_owning_books_currency(self):
        try_ = CurrencyCategory.objects.create(
            code="TRY", name="Turkish Lira", symbol="₺")
        self.book.base_currency = try_
        self.book.save(update_fields=["base_currency"])
        self._top("300", "4.00", "a")
        self.assertEqual(_cell(self._list(), "Unit cost"), "₺4.00")

    def test_the_most_valuable_stock_comes_first_by_default(self):
        """Quantity x cost, not name: 10 m at $50 outranks 300 m at $1."""
        self._top("300", "1.00", "a")
        dear = WarehouseProduct.objects.create(
            warehouse=self.wh, name="zzz silk", sku="ZSILK-1",
            quantity=Decimal("10"))
        WarehouseProductItem.objects.create(
            product=dear, quantity=Decimal("10"),
            quantity_remaining=Decimal("10"), barcode="BC-silk",
            status="in_stock", unit_cost_base=Decimal("50.00"))
        self.assertEqual(_cell(self._list(), "Total"), "$500.00")
        # The grouped header's first Total is its quantity: the silk's 10 m.
        self.assertIn("10.00 m", _cell(self._list(view="grouped"), "Total"))

    def test_the_grouped_view_agrees_with_the_flat_one(self):
        self._top("295", "4.00", "a")
        self._top("5", "20.00", "b")
        self.assertEqual(_cell(self._list(view="grouped"), "Unit cost"),
                         "~$4.27")


class CombinedWarehouseSaysWhichShelf(TestCase):
    def setUp(self):
        usd = CurrencyCategory.objects.create(
            code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Laleli Fabric", base_currency=usd)
        self.store = Warehouse.objects.create(
            name="Laleli", location="Fatih / İstanbul", accounting_book=self.book)
        self.factory = Warehouse.objects.create(
            name="Laleli Fabrika", location="Ergene / Tekirdağ",
            accounting_book=self.book)
        self.combined = Warehouse.objects.create(
            name="Ortak Perde Depo", kind="combined")
        self.combined.combined_sources.set([self.store, self.factory])

        user = get_user_model().objects.create_user("wh", password="pw")
        user.member.books.add(self.book)
        user.member.default_book = self.book
        user.member.save()
        self.client.force_login(user)

    def _stock(self, warehouse, sku, name="seta grey"):
        wp = WarehouseProduct.objects.create(
            warehouse=warehouse, name=name, sku=sku,
            quantity=Decimal("50"), cost_usd=Decimal("4.00"))
        WarehouseProductItem.objects.create(
            product=wp, quantity=Decimal("50"), quantity_remaining=Decimal("50"),
            barcode=f"BC-{sku}", status="in_stock",
            unit_cost_base=Decimal("4.0000"))
        return wp

    def _list(self, warehouse, **params):
        resp = self.client.get(
            reverse("operating:warehouse_detail", args=[warehouse.pk]), params)
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def _locations(self, html):
        return [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
            for c in re.findall(
                r'<td[^>]*data-label="Location"[^>]*>(.*?)</td>', html, re.S)
        ]

    def test_every_row_names_the_member_it_stands_in(self):
        self._stock(self.store, "A")
        self._stock(self.factory, "B")
        self.assertEqual(sorted(self._locations(self._list(self.combined))),
                         ["Laleli", "Laleli Fabrika"])

    def test_the_column_carries_the_members_address(self):
        self._stock(self.store, "A")
        self.assertIn('title="Fatih / İstanbul"', self._list(self.combined))

    def test_a_plain_warehouse_does_not_grow_the_column(self):
        """Every row would say the same thing — a column of one answer."""
        self._stock(self.store, "A")
        html = self._list(self.store)
        self.assertEqual(self._locations(html), [])
        # The heading, not the word: "Location" also labels the warehouse's
        # own address in the sidebar, which stays either way.
        self.assertNotIn("<th>Location</th>", html)

    def test_a_grouped_row_names_every_member_the_product_straddles(self):
        self._stock(self.store, "A")
        self._stock(self.factory, "B")
        cell = self._locations(self._list(self.combined, view="grouped"))
        self.assertEqual(len(cell), 1)          # one main product
        self.assertIn("Laleli", cell[0])
        self.assertIn("Laleli Fabrika", cell[0])

    def test_the_rows_still_span_the_table(self):
        """The extra column has to reach the full-width cells too, or the
        expanded stock items and the pager sit short of the last column."""
        wp = self._stock(self.store, "A")
        resp = self.client.get(reverse(
            "operating:warehouse_product_rolls", args=[self.combined.pk, wp.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertIn('colspan="7"', resp.content.decode())

    def test_the_movements_page_lists_the_members_movements(self):
        """The combined warehouse owns no products, so its ledger is its
        members' — each linked under its own warehouse and named by it."""
        from operating.models import StockMovement
        wp = self._stock(self.factory, "A")
        roll = wp.stock_items.get()
        StockMovement.objects.create(product=wp, stock_item=roll, movement_type="in",
                                     quantity=Decimal("50"), reason="Received")
        html = self.client.get(reverse(
            "operating:warehouse_movements", args=[self.combined.pk])).content.decode()
        self.assertIn(reverse("operating:warehouse_product_detail",
                              args=[self.factory.pk, wp.pk]), html)
        self.assertIn("Laleli Fabrika</span>", html)
        self.assertIn(f'<option value="{wp.pk}"', html)
        # The stock item is named in the reader's language, not as "top".
        self.assertIn(f">roll #{roll.pk} · BC-A<", html)


class TheListDoesNotJoinTheStockItems(TestCase):
    """The stock-item COUNT on each row must not be a join.

    Count("stock_items") is a reverse-relation aggregate, so Django adds a
    LEFT JOIN and groups the row by every other selected column. Those
    other columns are the correlated subqueries behind stock_value,
    stock_quantity and reserved — which then run once per JOINED STOCK
    ITEM instead of once per product. On the combined warehouse (2,011
    products over 8,343 stock items) that was 3,157 ms of server work
    against 193 ms for the same page built with a subquery.

    The counts come out identical either way, so nothing about the
    RESULT can catch a regression here — only the shape of the query
    can. Hence a test on the SQL rather than on the numbers.

    The same trap, and the same fix, is documented in warehouse_search_q.
    """

    def setUp(self):
        usd = CurrencyCategory.objects.create(
            code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Laleli Fabric", base_currency=usd)
        self.wh = Warehouse.objects.create(
            name="Laleli Fabrika", accounting_book=self.book)
        self.wp = WarehouseProduct.objects.create(
            warehouse=self.wh, name="seta grey", sku="SETA-1",
            quantity=Decimal("30"))
        for n in range(3):
            WarehouseProductItem.objects.create(
                product=self.wp, quantity=Decimal("10"),
                quantity_remaining=Decimal("10"), barcode=f"BC-{n}",
                status="in_stock", unit_cost_base=Decimal("4"))

        user = get_user_model().objects.create_user("wh2", password="pw")
        user.member.books.add(self.book)
        user.member.default_book = self.book
        user.member.save()
        self.client.force_login(user)

    def _list_sql(self, **params):
        from django.test.utils import CaptureQueriesContext
        from django.db import connection
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse(
                "operating:warehouse_detail", args=[self.wh.pk]), params)
            self.assertEqual(resp.status_code, 200)
        return [" ".join(q["sql"].split()).lower() for q in ctx.captured_queries]

    def _product_selects(self, sqls):
        """The queries that build the product list — the ones selecting
        warehouseproduct rows with the cost subqueries attached."""
        return [s for s in sqls
                if "from \"operating_warehouseproduct\"" in s
                and "unit_cost_base" in s]

    def test_the_outer_row_query_does_not_group_by(self):
        """Only the OUTER query matters. Each correlated subquery carries a
        GROUP BY of its own, correctly — it is the outer one, added by a
        reverse-relation Count(), that forces the subqueries to be
        re-evaluated per joined row."""
        rows = self._product_selects(self._list_sql())
        self.assertTrue(rows, "no product list query was captured")
        for sql in rows:
            outer = sql.rsplit('from "operating_warehouseproduct"', 1)[-1]
            self.assertNotIn("group by", outer)

    def test_the_row_query_does_not_join_the_stock_item_table(self):
        rows = self._product_selects(self._list_sql())
        self.assertTrue(rows, "no product list query was captured")
        for sql in rows:
            self.assertNotIn(
                'inner join "operating_warehouseproductitem"', sql)
            self.assertNotIn(
                'left outer join "operating_warehouseproductitem"', sql)

    def test_the_count_it_reports_is_still_right(self):
        html = self._list_html()
        self.assertIn("3", html)
        from operating.views_warehouse import stock_item_count_subquery
        got = (WarehouseProduct.objects.filter(pk=self.wp.pk)
               .annotate(n=stock_item_count_subquery()).first().n)
        self.assertEqual(got, 3)

    def test_a_consumed_stock_item_is_not_counted(self):
        from operating.views_warehouse import stock_item_count_subquery
        self.wp.stock_items.filter(barcode="BC-0").update(status="consumed")
        got = (WarehouseProduct.objects.filter(pk=self.wp.pk)
               .annotate(n=stock_item_count_subquery()).first().n)
        self.assertEqual(got, 2)

    def test_a_product_with_no_stock_items_counts_zero_not_null(self):
        """Coalesce, not a bare Subquery: a null would render as an empty
        cell where the old join wrote 0."""
        from operating.views_warehouse import stock_item_count_subquery
        empty = WarehouseProduct.objects.create(
            warehouse=self.wh, name="empty", sku="EMPTY-1",
            quantity=Decimal("0"))
        got = (WarehouseProduct.objects.filter(pk=empty.pk)
               .annotate(n=stock_item_count_subquery()).first().n)
        self.assertEqual(got, 0)

    def _list_html(self):
        resp = self.client.get(reverse(
            "operating:warehouse_detail", args=[self.wh.pk]))
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()


class CombinedWarehouseMergesTheSameSku(TestCase):
    """A combined (ortak) page shows one SKU once, however many members
    hold it — the Location column saying where, and how much, and the
    expanded rolls saying which member each one stands in."""

    def setUp(self):
        self.usd = CurrencyCategory.objects.create(
            code="USD", name="US Dollar", symbol="$")
        self.laleli_book = Book.objects.create(name="Laleli", base_currency=self.usd)
        self.ergene_book = Book.objects.create(name="Ergene", base_currency=self.usd)
        self.store = Warehouse.objects.create(name="Laleli", accounting_book=self.laleli_book)
        self.factory = Warehouse.objects.create(name="Ergene Fabrika",
                                                accounting_book=self.ergene_book)
        self.combined = Warehouse.objects.create(name="Ortak Perde Depo", kind="combined")
        self.combined.combined_sources.set([self.store, self.factory])

        user = get_user_model().objects.create_user("wh3", password="pw")
        user.member.books.add(self.laleli_book, self.ergene_book)
        user.member.default_book = self.laleli_book
        user.member.save()
        self.client.force_login(user)

    def _stock(self, warehouse, sku, meters, cost, name="GRİ SİMLİ"):
        wp = WarehouseProduct.objects.create(
            warehouse=warehouse, name=name, sku=sku, quantity=Decimal(meters))
        WarehouseProductItem.objects.create(
            product=wp, quantity=Decimal(meters), quantity_remaining=Decimal(meters),
            barcode=f"BC-{warehouse.pk}-{sku}", status="in_stock",
            unit_cost_base=Decimal(cost))
        return wp

    def _list(self, **params):
        resp = self.client.get(
            reverse("operating:warehouse_detail", args=[self.combined.pk]), params)
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def _rows(self, html):
        return re.findall(r'<tr class="wh-vrow[^"]*".*?</tr>', html, re.S)

    def test_the_same_sku_in_two_members_is_one_row(self):
        self._stock(self.store, "K24614.G47", "100", "4.00")
        self._stock(self.factory, "K24614.G47", "300", "2.00")
        rows = self._rows(self._list())
        self.assertEqual(len(rows), 1)
        self.assertEqual(_cell(rows[0], "Stock").split(" m")[0], "400.00")
        # (100 x 4 + 300 x 2) / 400 = 2.50, over both members' rolls.
        self.assertEqual(_cell(rows[0], "Unit cost"), "$2.50")
        self.assertEqual(_cell(rows[0], "Total"), "$1,000.00")

    def test_the_location_names_each_member_with_its_share(self):
        self._stock(self.store, "K24614.G47", "100", "4.00")
        self._stock(self.factory, "K24614.G47", "300", "2.00")
        loc = _cell(self._rows(self._list())[0], "Location")
        # Most stock first.
        self.assertEqual(loc, "Ergene Fabrika 300.00 m Laleli 100.00 m")

    def test_each_member_links_to_its_own_product_page(self):
        a = self._stock(self.store, "K24614.G47", "100", "4.00")
        b = self._stock(self.factory, "K24614.G47", "300", "2.00")
        row = self._rows(self._list())[0]
        for wp in (a, b):
            self.assertIn(reverse("operating:warehouse_product_detail",
                                  args=[wp.warehouse_id, wp.pk]), row)

    def test_a_name_another_member_uses_is_shown_under_it(self):
        self._stock(self.store, "2052ABEYAZ", "100", "4.00", name="2052-GÜMÜŞ A.BEYAZ")
        self._stock(self.factory, "2052ABEYAZ", "300", "2.00", name="2052-ALTIN A.BEYAZ")
        name = _cell(self._rows(self._list())[0], "Name")
        self.assertEqual(name, "2052-ALTIN A.BEYAZ 2052-GÜMÜŞ A.BEYAZ")

    def test_rows_with_no_sku_are_not_merged(self):
        self._stock(self.store, "", "10", "1.00")
        self._stock(self.factory, "", "20", "1.00")
        self.assertEqual(len(self._rows(self._list())), 2)

    def test_stock_in_another_currency_is_not_added_in(self):
        try_ = CurrencyCategory.objects.create(code="TRY", name="Lira", symbol="₺")
        self.ergene_book.base_currency = try_
        self.ergene_book.save()
        self._stock(self.store, "K24614.G47", "100", "4.00")
        self._stock(self.factory, "K24614.G47", "300", "80.00")
        self.assertEqual(len(self._rows(self._list())), 2)

    def _lira_factory(self, usd_per_lira="0.025"):
        """Ergene costs in lira, at a rate the books already hold for today
        — so the test never asks a rate source."""
        from datetime import date
        from accounting import services
        from accounting.models import CurrencyExchangeRate
        try_ = CurrencyCategory.objects.create(code="TRY", name="Lira", symbol="₺")
        self.ergene_book.base_currency = try_
        self.ergene_book.save()
        CurrencyExchangeRate.objects.create(
            from_currency="TRY", to_currency="USD",
            rate=Decimal(usd_per_lira), date=date.today())
        services._RATE_MEMO.clear()

    def test_money_sorts_compare_lira_and_dollars_in_dollars(self):
        """₺10,000 at 0.025 is $250, so the $500 of silk leads — on the
        bare numbers the lira row came first."""
        self._lira_factory()
        self._stock(self.store, "SILK", "10", "50.00", name="SILK")
        self._stock(self.factory, "SETA", "100", "100.00", name="SETA")
        for view in ("variants", "grouped"):
            with self.subTest(view=view):
                html = self._list(view=view)
                self.assertLess(html.index("SILK"), html.index("SETA"))
        # Unit cost: $50 a meter beats ₺100 ($2.50) a meter.
        html = self._list(sort="price_desc")
        self.assertLess(html.index("SILK"), html.index("SETA"))
        html = self._list(sort="price_asc")
        self.assertLess(html.index("SETA"), html.index("SILK"))

    def test_rows_still_print_in_their_own_currency(self):
        self._lira_factory()
        self._stock(self.factory, "SETA", "100", "100.00", name="SETA")
        self.assertEqual(_cell(self._rows(self._list())[0], "Total"), "₺10,000.00")

    def test_a_group_spanning_currencies_totals_in_the_base_currency(self):
        """One product in a lira member and a dollar member is ONE group,
        its total said in the base currency: $500 + ₺10,000 at 0.025 =
        ~$750 — not the bare 10,500 the two used to add up to."""
        self._lira_factory()
        self._stock(self.store, "K24614.G47", "10", "50.00")
        self._stock(self.factory, "K24614.G48", "100", "100.00")
        html = self._list(view="grouped")
        self.assertEqual(html.count('class="wh-grp"'), 1)
        self.assertEqual(re.findall(r'<span class="cost-usd"[^>]*>([^<]+)</span>', html),
                         ["~$750.00"])
        # (500 + 250) / 110 m
        self.assertEqual(_cell(html, "Unit cost"), "~$6.82")

    def test_expanding_the_group_shows_each_variant_in_its_own_currency(self):
        self._lira_factory()
        self._stock(self.store, "K24614.G47", "10", "50.00")
        self._stock(self.factory, "K24614.G48", "100", "100.00")
        html = self.client.get(
            reverse("operating:warehouse_group_variants", args=[self.combined.pk]),
            {"base": "K24614"}).content.decode()
        self.assertIn("$500.00", html)
        self.assertIn("₺10,000.00", html)

    def test_a_one_currency_group_prints_its_exact_figures(self):
        self._stock(self.store, "K24614.G47", "10", "50.00")
        self._stock(self.factory, "K24614.G48", "100", "1.00")
        html = self._list(view="grouped")
        self.assertEqual(re.findall(r'<span class="cost-usd"[^>]*>([^<]+)</span>', html),
                         ["$600.00"])

    def test_the_export_sorts_the_same_way(self):
        from operating.warehouse_excel import _filtered_products
        self._lira_factory()
        self._stock(self.store, "SILK", "10", "50.00", name="SILK")
        self._stock(self.factory, "SETA", "100", "100.00", name="SETA")
        self.assertEqual(
            [p.sku for p in _filtered_products(self.combined, "", "value_desc")],
            ["SILK", "SETA"])

    def test_every_sort_still_pages_by_sku(self):
        self._stock(self.store, "A", "100", "4.00")
        self._stock(self.factory, "A", "300", "2.00")
        self._stock(self.factory, "B", "50", "9.00")
        for sort in ("value_desc", "name_asc", "name_desc", "qty_desc", "qty_asc",
                     "price_desc", "price_asc", "recent"):
            with self.subTest(sort=sort):
                self.assertEqual(len(self._rows(self._list(sort=sort))), 2)
        rows = self._rows(self._list(sort="price_desc"))
        self.assertIn("$9.00", _cell(rows[0], "Unit cost"))
        # By default the SKU holding the most money leads: A's 400 + 600
        # across both members beats B's 450.
        rows = self._rows(self._list())
        self.assertIn("$1,000.00", _cell(rows[0], "Total"))

    def test_the_rolls_come_per_member(self):
        a = self._stock(self.store, "K24614.G47", "100", "4.00")
        b = self._stock(self.factory, "K24614.G47", "300", "2.00")
        resp = self.client.get(
            reverse("operating:warehouse_merged_rolls", args=[self.combined.pk]),
            {"ids": f"{a.pk},{b.pk}"})
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertEqual(html.count('class="wh-rolls-section"'), 2)
        # Most stock first, each section under its member's name.
        self.assertLess(html.index("Ergene Fabrika"), html.index("Laleli"))
        self.assertLess(html.index(f"BC-{self.factory.pk}-"), html.index(f"BC-{self.store.pk}-"))

    def test_the_merged_rolls_stay_inside_the_combined_warehouse(self):
        outsider = Warehouse.objects.create(name="Almaty", accounting_book=self.laleli_book)
        wp = self._stock(outsider, "K24614.G47", "10", "4.00")
        resp = self.client.get(
            reverse("operating:warehouse_merged_rolls", args=[self.combined.pk]),
            {"ids": str(wp.pk)})
        self.assertEqual(resp.status_code, 404)

    def test_an_opened_group_merges_the_same_way(self):
        self._stock(self.store, "K24614.G47", "100", "4.00")
        self._stock(self.factory, "K24614.G47", "300", "2.00")
        from operating.views_warehouse import _warehouse_base_expr
        base = (WarehouseProduct.objects.annotate(base=_warehouse_base_expr())
                .values_list("base", flat=True).first())
        resp = self.client.get(
            reverse("operating:warehouse_group_variants", args=[self.combined.pk]),
            {"base": base})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self._rows(resp.content.decode())), 1)

    def test_a_plain_warehouse_still_lists_its_own_rows(self):
        self._stock(self.store, "A", "100", "4.00")
        resp = self.client.get(reverse("operating:warehouse_detail", args=[self.store.pk]))
        self.assertEqual(len(self._rows(resp.content.decode())), 1)


class RowsShowTheVariantsOwnPhoto(TestCase):
    """A row's thumbnail is its catalog variant's first photo in the
    storefront's order, by sequence. A variant
    with no photo of its own shows an empty frame, not its product's."""

    def setUp(self):
        from marketing.models import Product, ProductFile, ProductVariant
        usd = CurrencyCategory.objects.create(
            code="USD", name="US Dollar", symbol="$")
        book = Book.objects.create(name="Ergene Fabric", base_currency=usd)
        self.wh = Warehouse.objects.create(name="Ergene Fabrika", accounting_book=book)
        product = Product.objects.create(title="GREK", sku="GREK")
        ProductFile.objects.create(product=product, file_url="https://cdn.test/parent.avif")
        shown = ProductVariant.objects.create(product=product, variant_sku="GREK.WHITE")
        ProductFile.objects.create(product_variant=shown, file_url="https://cdn.test/second.avif",
                                   sequence=0)
        ProductFile.objects.create(product_variant=shown, file_url="https://cdn.test/white.avif",
                                   sequence=1)
        bare = ProductVariant.objects.create(product=product, variant_sku="GREK.ECRU")
        for v in (shown, bare):
            WarehouseProduct.objects.create(
                warehouse=self.wh, name=v.variant_sku, sku=v.variant_sku,
                catalog_variant=v, quantity=Decimal("10"))

        user = get_user_model().objects.create_user("wh", password="pw")
        user.member.books.add(book)
        user.member.default_book = book
        user.member.save()
        self.client.force_login(user)

    def _check(self, html):
        # The thumbnail is the first photo by sequence; the viewer holds
        # every photo of the variant in that order; the product's own photo
        # is nowhere.
        self.assertIn('src="https://cdn.test/second.avif"', html)
        self.assertLess(html.index("second.avif"), html.index("white.avif"))
        self.assertNotIn("parent.avif", html)
        self.assertEqual(html.count("wh-thumb is-empty"), 1)

    def test_first_photo_shown_and_parent_photo_never(self):
        self._check(self.client.get(
            reverse("operating:warehouse_detail", args=[self.wh.pk])).content.decode())

    def test_rows_under_a_main_product_show_it_too(self):
        self._check(self.client.get(
            reverse("operating:warehouse_group_variants", args=[self.wh.pk]),
            {"base": "GREK"}).content.decode())


class NamesBreakAfterPlus(TestCase):
    def test_a_break_after_each_plus_and_the_rest_escaped(self):
        from operating.templatetags.operating_tags import wrap_at_plus
        self.assertEqual(wrap_at_plus("PERLA+<b>MİRLE"),
                         "PERLA+<wbr>&lt;b&gt;MİRLE")
        self.assertEqual(wrap_at_plus(None), "")
