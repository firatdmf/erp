"""The price a sales rep sees in place of a cost: the list price of that
cost — cost × the product's multiplier, rounded UP to the next 0.05.
Derived every time it is shown; nothing stores it."""
from decimal import Decimal

from django.test import SimpleTestCase

from erp.roles import sales_rep_price
from marketing.models import Product, ProductCategory


class SalesRepPrice(SimpleTestCase):
    def test_the_cost_at_the_products_multiplier(self):
        product = Product(price_multiplier="4/3")
        self.assertEqual(sales_rep_price(Decimal("2.20"), product), Decimal("2.95"))  # 2.933
        self.assertEqual(sales_rep_price(Decimal("3.60"), product), Decimal("4.80"))

    def test_the_groups_multiplier_when_the_product_has_none(self):
        product = Product(category=ProductCategory(pk=1, name="curtains", price_multiplier="3"))
        self.assertEqual(sales_rep_price(Decimal("2.40"), product), Decimal("7.20"))

    def test_no_cost_product_or_multiplier_is_no_price(self):
        self.assertIsNone(sales_rep_price(None, Product(price_multiplier="4/3")))
        self.assertIsNone(sales_rep_price(Decimal("2.20"), None))
        self.assertIsNone(sales_rep_price(Decimal("2.20"), Product()))
