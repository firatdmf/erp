"""{{ amount|money_in:symbol }}: the minus goes before the currency sign.

Writing the symbol and then a signed |money printed "$-445.53".

Run with:
    python manage.py test accounting.tests.test_money_in
"""
from decimal import Decimal

from django.test import SimpleTestCase
from django.utils import translation

from accounting.templatetags.accounts_tags import money_in


class MoneyInTest(SimpleTestCase):
    def test_a_negative_amount_puts_the_minus_before_the_sign(self):
        self.assertEqual(money_in(Decimal("-445.53"), "$"), "−$445.53")

    def test_a_positive_amount_has_no_sign(self):
        self.assertEqual(money_in(Decimal("2262.1"), "€"), "€2,262.10")

    def test_what_rounds_to_zero_is_not_negative(self):
        self.assertEqual(money_in(Decimal("-0.004"), "$"), "$0.00")

    def test_turkish_grouping(self):
        with translation.override("tr"):
            self.assertEqual(money_in(Decimal("-1234567.5"), "₺"), "−₺1.234.567,50")

    def test_nothing_stays_nothing(self):
        self.assertIsNone(money_in(None, "$"))
