# to run this test, use the command:
# python manage.py test accounting.test_expense_list

import datetime
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from accounting.models import (
    Book,
    CashAccount,
    CurrencyCategory,
    EquityExpense,
    ExpenseCategory,
)


class EquityExpenseListTest(TestCase):
    """The book's expense page — reached from Book Detail → View Expenses."""

    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="expense_tester", password="pw"
        )
        self.client.force_login(self.user)

        self.try_ = CurrencyCategory.objects.create(code="TRY", name="Turkish Lira", symbol="₺")
        self.usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")

        self.book = Book.objects.create(name="Demfirat")
        self.other_book = Book.objects.create(name="Nejum")

        self.kasa = CashAccount.objects.create(
            book=self.book, name="Ziraat TRY", currency=self.try_, balance=Decimal("100000.00")
        )
        self.other_kasa = CashAccount.objects.create(
            book=self.other_book, name="Garanti USD", currency=self.usd, balance=Decimal("5000.00")
        )

        self.rent = ExpenseCategory.objects.create(name="Kira")

        # Two on our book, deliberately entered out of date order so the
        # newest-first ordering has something to actually do.
        self.older = EquityExpense.objects.create(
            book=self.book, category=self.rent, cash_account=self.kasa,
            currency=self.try_, amount=Decimal("12500.00"),
            date="2026-07-01", description="Temmuz ofis kirası",
        )
        self.newer = EquityExpense.objects.create(
            book=self.book, category=self.rent, cash_account=self.kasa,
            currency=self.try_, amount=Decimal("12500.00"),
            date="2026-08-01", description="Ağustos ofis kirası",
        )
        # A third on a DIFFERENT book — this one must never show up.
        self.foreign = EquityExpense.objects.create(
            book=self.other_book, category=None, cash_account=self.other_kasa,
            currency=self.usd, amount=Decimal("340.50"),
            date="2026-08-03", description="Sunucu kirası",
        )

    def url(self, book, month="all", **params):
        # These tests are about what the page lists, not which month it
        # opens on, so they ask for all time; the month tests are below.
        query = {"month": month, **params} if month else params
        return (reverse("accounting:equity_expense_list", kwargs={"pk": book.pk})
                + ("?" + urlencode(query) if query else ""))

    def test_page_renders(self):
        """The template exists — this is the bug the page shipped with."""
        response = self.client.get(self.url(self.book))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounting/equity_expense_list.html")

    def test_only_this_books_expenses_are_listed(self):
        response = self.client.get(self.url(self.book))
        listed = list(response.context["object_list"])
        self.assertEqual(listed, [self.newer, self.older])
        self.assertNotIn(self.foreign, listed)

    def test_other_book_sees_only_its_own(self):
        response = self.client.get(self.url(self.other_book))
        self.assertEqual(list(response.context["object_list"]), [self.foreign])

    def test_rows_render_their_values(self):
        response = self.client.get(self.url(self.book))
        html = response.content.decode()
        self.assertIn("Ağustos ofis kirası", html)
        self.assertIn("Kira", html)
        self.assertIn("Ziraat TRY", html)
        # Accounts are named for the place, not the currency ("Cash"), so
        # the code has to be printed beside the name to tell them apart.
        self.assertIn('<span class="ccy">TRY</span>', html)
        # Amounts are thousands-separated, not raw decimals.
        self.assertIn("₺12,500.00", html)
        self.assertNotIn("Sunucu kirası", html)

    def test_totals_are_per_currency_and_per_book(self):
        EquityExpense.objects.create(
            book=self.book, category=None, cash_account=self.kasa,
            currency=self.usd, amount=Decimal("40.00"), date="2026-08-05",
        )
        response = self.client.get(self.url(self.book))
        totals = {t["currency__code"]: (t["total"], t["count"]) for t in response.context["totals"]}
        # Lira and dollars stay apart; the other book's dollars stay out.
        self.assertEqual(totals, {
            "TRY": (Decimal("25000.00"), 2),
            "USD": (Decimal("40.00"), 1),
        })
        self.assertIn("₺25,000.00", response.content.decode())

    def test_empty_book_shows_a_message_not_a_row_of_na(self):
        empty = Book.objects.create(name="Boş Defter")
        response = self.client.get(self.url(empty))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["object_list"]), [])
        self.assertNotIn("N/A", response.content.decode())

    def test_login_required(self):
        self.client.logout()
        response = self.client.get(self.url(self.book))
        self.assertEqual(response.status_code, 302)
        self.assertIn(settings.LOGIN_URL, response["Location"])


class EquityExpenseListFiltersTest(TestCase):
    """The list opens on this month, like the orders list, and narrows to
    one expense type on request."""

    def setUp(self):
        user = get_user_model().objects.create_superuser(username="f", password="pw")
        self.client.force_login(user)
        try_ = CurrencyCategory.objects.create(code="TRY", name="Turkish Lira", symbol="₺")
        self.book = Book.objects.create(name="Demfirat")
        kasa = CashAccount.objects.create(book=self.book, name="Cash", currency=try_)
        self.rent = ExpenseCategory.objects.create(name="Rent")
        self.food = ExpenseCategory.objects.create(name="Food")

        self.this_month = timezone.localdate().replace(day=1)
        self.last_month = (self.this_month - datetime.timedelta(days=1)).replace(day=1)

        def expense(category, day, amount):
            return EquityExpense.objects.create(
                book=self.book, category=category, cash_account=kasa,
                currency=try_, amount=Decimal(amount), date=day)

        self.rent_now = expense(self.rent, self.this_month, "100.00")
        self.food_now = expense(self.food, self.this_month, "20.00")
        self.loose_now = expense(None, self.this_month, "5.00")
        self.rent_before = expense(self.rent, self.last_month, "90.00")

    def get(self, **params):
        url = reverse("accounting:equity_expense_list", kwargs={"pk": self.book.pk})
        return self.client.get(url, params)

    def test_opens_on_this_month(self):
        response = self.get()
        self.assertEqual(set(response.context["object_list"]),
                         {self.rent_now, self.food_now, self.loose_now})
        self.assertTrue(response.context["period_is_current"])
        # Back one month is offered (there is an expense there); forward is not.
        self.assertEqual(response.context["prev_month"], self.last_month)
        self.assertIsNone(response.context["next_month"])

    def test_a_named_month_and_all_time(self):
        response = self.get(month=self.last_month.strftime("%Y-%m"))
        self.assertEqual(list(response.context["object_list"]), [self.rent_before])
        self.assertIsNone(response.context["prev_month"])
        self.assertEqual(len(self.get(month="all").context["object_list"]), 4)

    def test_filter_by_type_keeps_the_month(self):
        response = self.get(category=self.rent.pk)
        self.assertEqual(list(response.context["object_list"]), [self.rent_now])
        totals = list(response.context["totals"])
        self.assertEqual(totals[0]["total"], Decimal("100.00"))
        # Chips count the month, whatever type is picked.
        chips = {c["label"]: c["count"] for c in response.context["category_chips"]}
        self.assertEqual(chips, {"Rent": 1, "Food": 1, "No category": 1})
        self.assertEqual(response.context["all_categories_count"], 3)
        # The month arrows carry the type along.
        self.assertIn(f"category={self.rent.pk}", response.context["prev_link"])

    def test_no_category(self):
        response = self.get(category="none")
        self.assertEqual(list(response.context["object_list"]), [self.loose_now])

    def test_a_type_with_nothing_this_month_stays_shown(self):
        other = ExpenseCategory.objects.create(name="Travel")
        response = self.get(category=other.pk)
        self.assertEqual(list(response.context["object_list"]), [])
        chip = [c for c in response.context["category_chips"] if c["on"]]
        self.assertEqual([(c["label"], c["count"]) for c in chip], [("Travel", 0)])
        self.assertContains(response, "No expenses of this type in this period.")

    def test_rubbish_params_fall_back_to_the_defaults(self):
        response = self.get(month="soon", category="x")
        self.assertTrue(response.context["period_is_current"])
        self.assertEqual(response.context["category_on"], "")
        self.assertEqual(len(response.context["object_list"]), 3)
