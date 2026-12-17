"""A customer who already has an order not shipped yet.

Muhammet Mira's purchase was received for him on 24.11 and made a second
order beside the one still open, so the two had to be merged by hand (O31).
The order form and a purchase bought for a customer now say which of the
customer's orders are still open — pending or packaging alike, each with
its status — and whoever is typing picks one to add to, or starts a new one.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount
from crm.models import Company, Contact
from operating.models import Order, Warehouse


class OpenOrdersBase(TestCase):
    def setUp(self):
        self.usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Laleli Fabric")
        self.other_book = Book.objects.create(name="Ergene")
        self.wh = Warehouse.objects.create(name="Laleli depo", accounting_book=self.book)
        self.mira = Contact.objects.create(name="Muhammet Mira")
        self.account = CurrentAccount.objects.create(
            book=self.book, code="C-MIRA", name="Muhammet Mira", type="customer",
            contact=self.mira, default_currency=self.usd)
        user = get_user_model().objects.create_user(username="clerk_oo", password="pw")
        user.member.books.add(self.book)
        self.client.force_login(user)

    def _order(self, status, account=None, contact=None):
        return Order.objects.create(contact=contact or self.mira,
                                    current_account=account or self.account,
                                    currency=self.usd, status=status)

    def _ask(self, contact=None, book=None, **extra):
        params = {"book": (book or self.book).pk, "type": "contact",
                  "pk": (contact or self.mira).pk, **extra}
        return self.client.get(reverse("operating:customer_open_orders"), params).json()["orders"]


class TheOrderFormIsTold(OpenOrdersBase):
    def test_pending_and_packaging_orders_are_offered_with_their_status(self):
        pending = self._order("pending")
        packing = self._order("packaging")
        self._order("shipped")
        self._order("cancelled")
        rows = self._ask()
        self.assertEqual([r["pk"] for r in rows], [pending.pk, packing.pk])
        self.assertEqual([r["status"] for r in rows], ["pending", "packaging"])
        self.assertEqual(rows[0]["edit_url"], reverse("operating:edit_order", args=[pending.pk]))

    def test_nothing_when_every_order_has_shipped(self):
        self._order("shipped")
        self.assertEqual(self._ask(), [])

    def test_only_this_customers_account_in_this_book(self):
        someone = Contact.objects.create(name="Anna Lugansk")
        theirs = CurrentAccount.objects.create(
            book=self.book, code="C-ANNA", name="Anna Lugansk", type="customer",
            contact=someone, default_currency=self.usd)
        self._order("pending", account=theirs, contact=someone)
        elsewhere = CurrentAccount.objects.create(
            book=self.other_book, code="C-MIRA-E", name="Muhammet Mira", type="customer",
            contact=self.mira, default_currency=self.usd)
        self._order("pending", account=elsewhere)
        self.assertEqual(self._ask(), [])

    def test_a_book_the_reader_does_not_hold_says_nothing(self):
        elsewhere = CurrentAccount.objects.create(
            book=self.other_book, code="C-MIRA-E", name="Muhammet Mira", type="customer",
            contact=self.mira, default_currency=self.usd)
        self._order("pending", account=elsewhere)
        self.assertEqual(self._ask(book=self.other_book), [])

    def test_follows_the_charge_to_choice(self):
        shop = Company.objects.create(name="Mira Trans")
        self.mira.company = shop
        self.mira.save()
        shops = CurrentAccount.objects.create(
            book=self.book, code="C-SHOP", name="Mira Trans", type="customer",
            company=shop, default_currency=self.usd)
        on_shop = self._order("pending", account=shops)
        own = self._order("pending")
        self.assertEqual([r["pk"] for r in self._ask()], [on_shop.pk])
        self.assertEqual([r["pk"] for r in self._ask(personally="1")], [own.pk])

    def test_the_new_order_form_carries_the_notice_and_the_edit_form_does_not(self):
        page = self.client.get(reverse("operating:create_order"), {"book": self.book.pk})
        self.assertContains(page, 'id="co-open-orders"')
        order = self._order("pending")
        edit = self.client.get(reverse("operating:edit_order", args=[order.pk]))
        if edit.status_code == 200:
            self.assertNotContains(edit, 'id="co-open-orders"')


class APurchaseIsTold(OpenOrdersBase):
    def test_the_warehouse_book_decides(self):
        pending = self._order("pending")
        url = reverse("operating:warehouse_customer_open_orders", args=[self.wh.pk])
        rows = self.client.get(url, {"type": "contact", "pk": self.mira.pk}).json()["orders"]
        self.assertEqual([r["pk"] for r in rows], [pending.pk])
        other_wh = Warehouse.objects.create(name="Ergene depo", accounting_book=self.other_book)
        url = reverse("operating:warehouse_customer_open_orders", args=[other_wh.pk])
        resp = self.client.get(url, {"type": "contact", "pk": self.mira.pk})
        self.assertTrue(resp.status_code == 404 or resp.json()["orders"] == [])
