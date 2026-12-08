# to run this test, use the command:
# python manage.py test marketing.tests.test_quote_share

"""The client's link to a quote: a page with a photo per line that
opens without signing in, shows nothing the team keeps to itself, and
stops opening once sharing is stopped."""
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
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
        self.assertNotContains(page, "K12195.S18")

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
        self.assertNotContains(page, 'id="qd-share-copy"')

    def test_a_wrong_secret_opens_nothing(self):
        self._share()
        self.assertEqual(Client().get(reverse("marketing:quote_shared", args=["not-the-secret"])).status_code, 404)

    def test_only_signed_in_people_can_share(self):
        response = Client().post(reverse("marketing:quote_share", args=[self.quote.pk]))
        self.assertIn(response.status_code, (302, 403))
        self.assertNotEqual(response.status_code, 200)
        self.quote.refresh_from_db()
        self.assertIsNone(self.quote.share_token)

    def test_language_switch(self):
        self._share()
        url = self._public_url()
        turkish = Client().get(url, {"lang": "tr"})
        self.assertContains(turkish, '<html lang="tr">')
        self.assertContains(turkish, "Teklif")
        english = Client().get(url, {"lang": "en"})
        self.assertContains(english, '<html lang="en">')
        self.assertContains(english, "Prepared for")
        # Anything else falls back to the website's language.
        other = Client().get(url, {"lang": "xx"})
        self.assertContains(other, f'<html lang="{getattr(settings, "STOREFRONT_LANGUAGE", "tr")}">')
