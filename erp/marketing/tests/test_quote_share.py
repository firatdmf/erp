# to run this test, use the command:
# python manage.py test marketing.tests.test_quote_share

"""The client's link to a quote: a page with a photo per line that
opens without signing in, shows nothing the team keeps to itself, and
stops opening once sharing is stopped."""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from crm.models import Contact
from marketing.models import (Product, ProductFile, ProductVariant, ProductVariantAttribute,
                              ProductVariantAttributeValue, Quote, QuoteItem)


class QuoteShareTest(TestCase):
    def setUp(self):
        self.usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Laleli Fabric")
        self.customer = Contact.objects.create(name="Umit Sarihan")
        self.product = Product.objects.create(title="K12195", sku="K12195")
        self.cream = ProductVariant.objects.create(product=self.product, variant_sku="K12195.S18")
        self.white = ProductVariant.objects.create(product=self.product, variant_sku="K12195.S16")
        color = ProductVariantAttribute.objects.create(name="color")
        self.cream.product_variant_attribute_values.add(ProductVariantAttributeValue.objects.create(
            product_variant_attribute=color, product_variant_attribute_value="dark cream"))
        self.product_photo = ProductFile.objects.create(
            product=self.product, file_url="https://cdn.example/k12195/whole.avif", file_type="image")
        self.white_photo = ProductFile.objects.create(
            product=self.product, product_variant=self.white,
            file_url="https://cdn.example/k12195/white.avif", file_type="image")
        self.quote = Quote.objects.create(
            book=self.book, contact=self.customer, currency=self.usd,
            date=date.today(), valid_until=date.today() + timedelta(days=30),
            notes="Delivery in 2 weeks.", internal_notes="Cost price, do not discount.")
        QuoteItem.objects.create(quote=self.quote, line_no=1, product=self.product,
                                 product_variant=self.cream, quantity=Decimal("40"), unit="m",
                                 price=Decimal("4.00"))
        QuoteItem.objects.create(quote=self.quote, line_no=2, product=self.product,
                                 product_variant=self.white, quantity=Decimal("10"), unit="m",
                                 price=Decimal("4.50"))
        self.admin = get_user_model().objects.create_superuser(
            username="firat_share", password="pw", email="share@example.com")
        self.client.force_login(self.admin)

    def _share(self, **data):
        return self.client.post(reverse("marketing:quote_share", args=[self.quote.pk]), data)

    def _public_url(self):
        self.quote.refresh_from_db()
        return reverse("marketing:quote_shared", args=[self.quote.share_token])

    def test_sharing_makes_a_secret_link_shown_on_the_quote_page(self):
        self.assertIsNone(self.quote.share_token)
        self.assertEqual(self._share().status_code, 302)
        url = self._public_url()
        self.assertGreaterEqual(len(self.quote.share_token), 20)
        page = self.client.get(reverse("marketing:quote_detail", args=[self.quote.pk]))
        self.assertContains(page, url)
        self.assertContains(page, 'id="qd-share-copy"')

    def test_the_page_makes_the_link_in_place(self):
        # Asked from script, the answer is the link itself, not a reload.
        r = self.client.post(reverse("marketing:quote_share", args=[self.quote.pk]),
                             HTTP_ACCEPT="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["url"].endswith(self._public_url()))
        page = self.client.get(reverse("marketing:quote_detail", args=[self.quote.pk]))
        self.assertContains(page, '<div class="qd-share" id="qd-share">')
        self.assertContains(page, 'id="qd-share-make" hidden')

    def test_sharing_again_keeps_the_same_link(self):
        self._share()
        first = self._public_url()
        self._share()
        self.assertEqual(self._public_url(), first)

    def test_client_opens_it_without_signing_in(self):
        self._share()
        page = Client().get(self._public_url(), {"lang": "en"})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, self.quote.number)
        self.assertContains(page, "Umit Sarihan")
        self.assertContains(page, "$4.00")
        self.assertContains(page, "$205.00")  # 40 × 4.00 + 10 × 4.50
        self.assertContains(page, "dark cream")
        self.assertContains(page, "Delivery in 2 weeks.")
        self.assertEqual(page["X-Robots-Tag"], "noindex, nofollow")

    def test_cards_name_the_variant_sku(self):
        self._share()
        page = Client().get(self._public_url())
        self.assertContains(page, "K12195.S18")
        self.assertContains(page, "K12195.S16")

    def test_a_quote_with_quantities_keeps_a_card_per_line(self):
        self._share()
        page = Client().get(self._public_url()).content.decode()
        self.assertEqual(page.count('<article class="card">'), 2)

    def test_each_line_shows_its_variants_photo_else_the_products(self):
        self._share()
        page = Client().get(self._public_url()).content.decode()
        # The cream line has no photo of its own: the product's. The white
        # line has one: its own.
        self.assertIn(self.product_photo.file_url, page)
        self.assertIn(self.white_photo.file_url, page)

    def test_nothing_the_team_keeps_reaches_the_client(self):
        self._share()
        page = Client().get(self._public_url())
        self.assertNotContains(page, "Cost price, do not discount.")
        self.assertNotContains(page, "Laleli Fabric")

    def test_turkish_page_writes_turkish_numbers(self):
        self._share()
        page = Client().get(self._public_url(), {"lang": "tr"})
        self.assertContains(page, "$4,00")

    def test_stopping_sharing_closes_the_old_link(self):
        self._share()
        url = self._public_url()
        self._share(action="stop")
        self.quote.refresh_from_db()
        self.assertIsNone(self.quote.share_token)
        self.assertEqual(Client().get(url).status_code, 404)
        page = self.client.get(reverse("marketing:quote_detail", args=[self.quote.pk]))
        self.assertContains(page, '<div class="qd-share" id="qd-share" hidden>')

    def test_a_wrong_secret_opens_nothing(self):
        self._share()
        self.assertEqual(Client().get(reverse("marketing:quote_shared", args=["not-the-secret"])).status_code, 404)

    def test_only_signed_in_people_can_share(self):
        response = Client().post(reverse("marketing:quote_share", args=[self.quote.pk]))
        self.assertIn(response.status_code, (302, 403))
        self.assertNotEqual(response.status_code, 200)
        self.quote.refresh_from_db()
        self.assertIsNone(self.quote.share_token)

    def test_past_its_date_the_photos_stay_and_the_prices_go(self):
        self.quote.valid_until = date.today() - timedelta(days=1)
        self.quote.save()
        self._share()
        page = Client().get(self._public_url(), {"lang": "en"})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, self.product_photo.file_url)
        self.assertContains(page, "These prices expired on")
        self.assertNotContains(page, "$")
        self.assertNotContains(page, "4.00")
        self.assertNotContains(page, "Delivery in 2 weeks.")

    def test_on_its_last_day_the_prices_still_show(self):
        self.quote.valid_until = date.today()
        self.quote.save()
        self._share()
        page = Client().get(self._public_url(), {"lang": "en"})
        self.assertContains(page, "$4.00")
        self.assertNotContains(page, "These prices expired on")

    def test_values_read_in_the_pages_language(self):
        from marketing.models import CatalogWording
        CatalogWording.objects.create(kind="value", scope="color", key="dark cream",
                                      language="tr", text="Koyu Krem")
        CatalogWording.objects.create(kind="name", key="color", language="tr", text="Renk")
        self._share()
        turkish = Client().get(self._public_url(), {"lang": "tr"})
        self.assertContains(turkish, "<dt>Renk</dt><dd>Koyu Krem</dd>", html=False)
        self.assertNotContains(turkish, "dark cream")
        # No English wording: the name and value read as stored.
        english = Client().get(self._public_url(), {"lang": "en"})
        self.assertContains(english, "<dt>Color</dt><dd>dark cream</dd>", html=False)
        self.assertContains(english, "<dt>SKU</dt><dd>K12195.S18</dd>", html=False)

    def test_each_variant_shows_its_stock_per_warehouse_live(self):
        from operating.models import Warehouse, WarehouseProduct
        shop = Warehouse.objects.create(name="Laleli (Fabrika)", accounting_book=self.book)
        mill = Warehouse.objects.create(name="Ergene Fabrika",
                                        accounting_book=Book.objects.create(name="Ergene"))
        row = WarehouseProduct.objects.create(warehouse=shop, name="K12195", catalog_variant=self.cream,
                                              quantity=Decimal("40.3"))
        WarehouseProduct.objects.create(warehouse=mill, name="K12195", catalog_variant=self.cream,
                                        quantity=Decimal("120"))
        self._share()
        page = Client().get(self._public_url(), {"lang": "en"}).content.decode()
        self.assertIn("<summary>160.30 m</summary>", page)
        self.assertIn("40.30 m <i>[Laleli (Fabrika)]</i>", page)
        self.assertIn("120 m <i>[Ergene Fabrika]</i>", page)
        self.assertIn("Out of stock", page)  # the white variant has none
        detail = self.client.get(reverse("marketing:quote_detail", args=[self.quote.pk]))
        self.assertContains(detail, "<b>120 m</b> <i>[Ergene Fabrika]</i>", html=False)
        self.assertContains(detail, "<b>160.30 m</b></summary>", html=False)
        # Live: a sale shows at once.
        row.quantity = Decimal("10")
        row.save()
        page = Client().get(self._public_url(), {"lang": "en"}).content.decode()
        self.assertIn("10 m <i>[Laleli (Fabrika)]</i>", page)
        self.assertIn("<summary>130 m</summary>", page)
        # In one warehouse only: the line itself, nothing to open.
        WarehouseProduct.objects.filter(warehouse=mill).delete()
        page = Client().get(self._public_url(), {"lang": "en"}).content.decode()
        self.assertIn('<span class="stock one">10 m <i>[Laleli (Fabrika)]</i></span>', page)
        self.assertNotIn('<details class="stock">', page)

    def test_language_switch(self):
        self._share()
        url = self._public_url()
        turkish = Client().get(url, {"lang": "tr"})
        self.assertContains(turkish, '<html lang="tr">')
        self.assertContains(turkish, "Teklif")
        english = Client().get(url, {"lang": "en"})
        self.assertContains(english, '<html lang="en">')
        self.assertContains(english, "Prepared for")
        # No pick, or one the ERP doesn't speak: English.
        self.assertContains(Client().get(url), '<html lang="en">')
        self.assertContains(Client().get(url, {"lang": "xx"}), '<html lang="en">')


class PriceListTest(TestCase):
    """A quote ticked "Price list" is prices per unit: no quantities,
    amounts or total anywhere the client or the team reads it, and it
    can't become an order."""

    def setUp(self):
        CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Laleli Fabric")
        self.customer = Contact.objects.create(name="Umit Sarihan")
        self.product = Product.objects.create(title="K12195", sku="K12195")
        ProductVariant.objects.create(product=self.product, variant_sku="K12195.S18")
        ProductVariant.objects.create(product=self.product, variant_sku="K12195.S16")
        self.admin = get_user_model().objects.create_superuser(
            username="firat_pl", password="pw", email="pl@example.com")
        self.client.force_login(self.admin)

    def _save(self, price_list=True, **over):
        import json
        body = {
            "book_id": self.book.pk,
            "customer": {"type": "contact", "pk": self.customer.pk},
            "currency": "USD", "date": "2026-12-08", "valid_until": "2027-01-08",
            "notes": "", "internal_notes": "", "price_list": price_list,
            "items": [
                {"sku": "K12195.S18", "quantity": "", "unit": "m", "price": "4.00"},
                {"sku": "K12195.S16", "quantity": "37", "unit": "m", "price": "4.50"},
            ],
        }
        body.update(over)
        r = self.client.post(reverse("marketing:quote_create"), data=json.dumps(body),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return Quote.objects.get(pk=r.json()["quote_id"])

    def test_lines_are_kept_without_a_quantity(self):
        quote = self._save()
        self.assertTrue(quote.price_list)
        self.assertEqual([it.price for it in quote.items.order_by("line_no")],
                         [Decimal("4.00"), Decimal("4.50")])
        self.assertEqual({it.quantity for it in quote.items.all()}, {Decimal("1")})

    def test_an_ordinary_quote_still_needs_quantities(self):
        quote = self._save(price_list=False)
        self.assertFalse(quote.price_list)
        self.assertEqual([it.quantity for it in quote.items.all()], [Decimal("37")])

    def test_pages_show_prices_but_no_amounts_or_total(self):
        quote = self._save()
        detail = self.client.get(reverse("marketing:quote_detail", args=[quote.pk]))
        self.assertContains(detail, "Price list")
        self.assertNotContains(detail, '<div class="qd-totals">')
        printed = self.client.get(reverse("marketing:quote_print", args=[quote.pk]), {"html": "1"})
        self.assertContains(printed, "Price list: prices per unit.")
        self.assertContains(printed, "$4.50")
        self.assertNotContains(printed, 'class="grand"')
        listed = self.client.get(reverse("marketing:quote_list"))
        self.assertContains(listed, "Price list")
        self.client.post(reverse("marketing:quote_share", args=[quote.pk]))
        quote.refresh_from_db()
        shared = Client().get(reverse("marketing:quote_shared", args=[quote.share_token]))
        self.assertContains(shared, "$4.50")
        self.assertNotContains(shared, 'class="amount"')
        self.assertNotContains(shared, 'class="sum"')

    def test_variants_of_one_product_share_a_card(self):
        other = Product.objects.create(title="K24115", sku="K24115")
        ProductVariant.objects.create(product=other, variant_sku="K24115.S13")
        ProductFile.objects.create(product=self.product, file_type="image",
                                   file_url="https://cdn.example/k12195/whole.avif")
        quote = self._save(items=[
            {"sku": "K12195.S18", "quantity": "", "unit": "m", "price": "4.00"},
            {"sku": "K24115.S13", "quantity": "", "unit": "m", "price": "5.50"},
            {"sku": "K12195.S16", "quantity": "", "unit": "m", "price": "4.50"},
        ])
        self.client.post(reverse("marketing:quote_share", args=[quote.pk]))
        quote.refresh_from_db()
        page = Client().get(reverse("marketing:quote_shared", args=[quote.share_token]),
                            {"lang": "en"}).content.decode()
        # Two products, two cards; K12195's card lists both its variants.
        self.assertEqual(page.count('<article class="card">'), 2)
        self.assertEqual(page.count("https://cdn.example/k12195/whole.avif"), 2)  # data-full + src
        first = page.index("K12195.S18")
        self.assertLess(first, page.index("K12195.S16"))
        self.assertLess(page.index("K12195.S16"), page.index("K24115.S13"))
        for price in ("$4.00", "$4.50", "$5.50"):
            self.assertIn(price, page)

    def test_a_price_list_cannot_become_an_order(self):
        quote = self._save()
        self.assertFalse(quote.can_convert)
        self.client.post(reverse("marketing:quote_convert", args=[quote.pk]))
        quote.refresh_from_db()
        self.assertIsNone(quote.order_id)
        self.assertEqual(quote.status, "draft")
