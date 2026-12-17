"""A purchase bought for a customer hints what that customer last paid.

Under each row's sale price the purchase form shows the price the variant
was last sold at on the customer's orders, read from
warehouse_customer_last_prices. The supplier's last price comes with the
variant list (suppliers_of) and needs no endpoint.
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount
from crm.models import Contact
from marketing.models import Product
from operating.models import Order, OrderItem, Warehouse


class CustomerLastPrices(TestCase):
    def setUp(self):
        self.usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Laleli Fabric")
        self.other_book = Book.objects.create(name="Ergene")
        self.wh = Warehouse.objects.create(name="Laleli depo", accounting_book=self.book)
        self.heda = Contact.objects.create(name="Heda")
        self.account = CurrentAccount.objects.create(
            book=self.book, code="91070", name="Heda", type="customer",
            contact=self.heda, default_currency=self.usd)
        self.product = Product.objects.create(title="Havana", sku="HAVANA")
        self.white = self.product.variants.create(variant_sku="HAVANA.WHITE-300", variant_price=2)
        self.cream = self.product.variants.create(variant_sku="HAVANA.CREAM-300", variant_price=2)
        user = get_user_model().objects.create_user(username="clerk_lp", password="pw")
        user.member.books.add(self.book)
        self.client.force_login(user)

    def _sold(self, variant, price, on, status="shipped", account=None):
        order = Order.objects.create(contact=self.heda, current_account=account or self.account,
                                     currency=self.usd, status=status, order_date=on)
        OrderItem.objects.create(order=order, product=self.product, product_variant=variant,
                                 quantity=10, price=Decimal(price))
        return order

    def _ask(self, warehouse=None, **params):
        url = reverse("operating:warehouse_customer_last_prices", args=[(warehouse or self.wh).pk])
        return self.client.get(url, params).json()["prices"]

    def test_the_latest_order_price_per_variant(self):
        self._sold(self.white, "1.50", date(2026, 11, 17))
        last = self._sold(self.white, "1.60", date(2026, 12, 15))
        self._sold(self.cream, "1.40", date(2026, 10, 1))
        prices = self._ask(type="contact", pk=self.heda.pk)
        self.assertEqual(prices["HAVANA.WHITE-300"],
                         {"price": 1.6, "currency": "USD", "date": "15.12.2026",
                          "order": last.order_number or str(last.pk)})
        self.assertEqual(prices["HAVANA.CREAM-300"]["price"], 1.4)

    def test_a_cancelled_order_sold_nothing(self):
        self._sold(self.white, "1.50", date(2026, 11, 17))
        self._sold(self.white, "0.90", date(2026, 12, 15), status="cancelled")
        self.assertEqual(self._ask(type="contact", pk=self.heda.pk)["HAVANA.WHITE-300"]["price"], 1.5)

    def test_the_order_the_purchase_is_for_names_the_customer(self):
        order = self._sold(self.white, "1.60", date(2026, 12, 15), status="pending")
        self.assertEqual(self._ask(order=order.pk)["HAVANA.WHITE-300"]["price"], 1.6)

    def test_only_the_warehouse_book(self):
        elsewhere = CurrentAccount.objects.create(
            book=self.other_book, code="E-HEDA", name="Heda", type="customer",
            contact=self.heda, default_currency=self.usd)
        order = self._sold(self.white, "1.60", date(2026, 12, 15), account=elsewhere)
        self.assertEqual(self._ask(type="contact", pk=self.heda.pk), {})
        self.assertEqual(self._ask(order=order.pk), {})
        other_wh = Warehouse.objects.create(name="Ergene depo", accounting_book=self.other_book)
        resp = self.client.get(reverse("operating:warehouse_customer_last_prices", args=[other_wh.pk]),
                               {"order": order.pk})
        self.assertTrue(resp.status_code != 200 or resp.json()["prices"] == {})
