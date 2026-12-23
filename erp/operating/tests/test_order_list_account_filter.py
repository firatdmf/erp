"""The order list narrows to one current account with ?account=<id>.

The account page's Recent Orders "All" opens the list that way, over all
time, and the list names the account with a way back to every order.
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount
from operating.models import Order


class OrderListAccountFilter(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(username="ol", password="pw", email="ol@x.io")
        self.client.force_login(user)
        usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Laleli Fabric", base_currency=usd)
        user.member.books.add(self.book)
        self.nick = CurrentAccount.objects.create(book=self.book, code="ACC-1661", name="Nick Greece",
                                                  type="customer", default_currency=usd)
        other = CurrentAccount.objects.create(book=self.book, code="ACC-1662", name="Someone Else",
                                              type="customer", default_currency=usd)
        Order.objects.create(order_number="ORD-NICK-1", current_account=self.nick)
        Order.objects.create(order_number="ORD-OTHER-1", current_account=other)

    def _list(self, query):
        return self.client.get(reverse("operating:order_list_scoped", args=[self.book.pk]) + query)

    def test_the_list_keeps_only_that_accounts_orders(self):
        response = self._list(f"?account={self.nick.pk}&month=all")
        numbers = [o.order_number for o in response.context["orders"]]
        self.assertEqual(numbers, ["ORD-NICK-1"])
        self.assertContains(response, 'class="ord-account-chip"')
        # The month links keep the account.
        self.assertContains(response, f'href="?account={self.nick.pk}&amp;month=all"')

    def test_without_the_filter_every_order_shows(self):
        response = self._list("?month=all")
        self.assertEqual(len(response.context["orders"]), 2)
        self.assertNotContains(response, 'class="ord-account-chip"')

    def test_the_account_pages_all_link_opens_the_filtered_list(self):
        response = self.client.get(reverse("accounts:detail", args=[self.nick.pk]))
        self.assertContains(
            response,
            reverse("operating:order_list_scoped", args=[self.book.pk])
            + f"?account={self.nick.pk}&month=all")
