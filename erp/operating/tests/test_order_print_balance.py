"""The customer's balance under an order sheet's total.

    Previous balance    $100.00
    This order          $390.00
    Balance due         $490.00

"Previous" is the balance just before the order's sale, as the account
page shows it; what came after the sale is listed under "Since this
order", a line each. "In credit" when we owe the customer, nothing at
zero.

Run:
    python manage.py test operating.tests.test_order_print_balance
"""
from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount, CurrentAccountMovement
from crm.models import Contact
from marketing.models import Product, ProductVariant

from operating.models import Order, OrderItem

User = get_user_model()


class OlegsAccount:
    """One open order for 390.00 on Oleg's Laleli account."""

    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        self.usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.laleli = Book.objects.create(name="Laleli Fabric")
        self.ergene = Book.objects.create(name="Ergene Fabric")
        self.oleg = Contact.objects.create(name="OLEG MOTUZENKO")
        self.crepe = Product.objects.create(title="Crepe", sku="KZL000315", price=10)
        self.black = ProductVariant.objects.create(product=self.crepe, variant_sku="KZL000315.BLACK")
        # 156.00 × 2.50 = 390.00
        self.order = self._order(self.laleli, self.oleg, "DK-284", Decimal("156.00"), Decimal("2.50"))
        self.account = self.order.current_account
        self.boss = User.objects.create_superuser("boss", "b@t.com", "pw")
        self.client.force_login(self.boss)

    def _order(self, book, contact, number, qty, price):
        account = None
        if contact:
            account, _ = CurrentAccount.objects.get_or_create(
                book=book, contact=contact,
                defaults=dict(code=f"C-{book.pk}-{contact.pk}", name=contact.name,
                              type="customer", default_currency=self.usd))
        order = Order.objects.create(order_number=number, current_account=account, contact=contact)
        OrderItem.objects.create(order=order, product=self.crepe, product_variant=self.black,
                                 quantity=qty, price=price)
        return order

    def _move(self, amount, movement_type="opening", order=None, account=None,
              on=date(2026, 10, 1), reference=""):
        account = account or self.account
        source = {}
        if order is not None:
            source = dict(source_type=ContentType.objects.get_for_model(Order), source_id=order.pk)
        CurrentAccountMovement.objects.create(
            current_account=account, book=account.book, date=on, reference=reference,
            amount=Decimal(amount), currency=self.usd, movement_type=movement_type, **source)
        account.recompute_balance(save=True)

    def _sheet(self, order=None):
        order = order or self.order
        return self.client.get(reverse("operating:order_print", args=[order.pk]), {"html": "1"})



class OrderPrintBalance(OlegsAccount, TestCase):

    def _only_balance(self, resp):
        balances = resp.context["order_balances"]
        self.assertEqual(len(balances), 1)
        return balances[0]

    def test_an_open_order_adds_to_what_was_owed(self):
        self._move("100.00")
        resp = self._sheet()
        bal = self._only_balance(resp)
        self.assertEqual((bal["previous"], bal["this_orders"], bal["after"]),
                         (Decimal("100.00"), Decimal("390.00"), Decimal("490.00")))
        self.assertContains(resp, "Previous balance")
        self.assertContains(resp, "Balance due")
        self.assertContains(resp, "$490.00")

    def test_a_shipped_order_is_not_counted_twice(self):
        """Once it ships its sale is on the account; "previous" must not
        carry it as well, or the sheet would bill it twice."""
        self._move("100.00")
        self._move("390.00", "order_sale", order=self.order)
        bal = self._only_balance(self._sheet())
        self.assertEqual((bal["previous"], bal["after"]), (Decimal("100.00"), Decimal("490.00")))

    def test_a_payment_already_made_is_counted(self):
        self._move("100.00")
        self._move("-200.00", "collection", order=self.order)
        bal = self._only_balance(self._sheet())
        self.assertEqual((bal["previous"], bal["after"]), (Decimal("-100.00"), Decimal("290.00")))

    def _since(self, bal):
        return [(line["label"], line["date"], line["amount"]) for line in bal["since"]]

    def test_a_payment_after_shipping_is_not_in_previous(self):
        """Sayit owed 403.44, bought, then paid 2,000: the sheet said he
        had been 1,596.56 in credit before the order."""
        self._move("403.44")
        self._move("390.00", "order_sale", order=self.order)
        self._move("-200.00", "collection", on=date(2026, 10, 1))
        resp = self._sheet()
        bal = self._only_balance(resp)
        self.assertEqual((bal["previous"], bal["after"]), (Decimal("403.44"), Decimal("593.44")))
        self.assertEqual(self._since(bal),
                         [("Payment received", date(2026, 10, 1), Decimal("-200.00"))])
        self.assertContains(resp, "Since this order")
        self.assertContains(resp, "Payment received · 01 Oct 2026")
        self.assertContains(resp, "-$200.00")

    def test_later_orders_have_their_own_line(self):
        self._move("100.00")
        self._move("390.00", "order_sale", order=self.order)
        later = self._order(self.laleli, self.oleg, "DK-300", Decimal("10"), Decimal("5"))
        self._move("50.00", "order_sale", order=later, on=date(2026, 10, 3), reference="DK-300")
        self._move("-40.00", "collection", on=date(2026, 10, 2))
        bal = self._only_balance(self._sheet())
        self.assertEqual(self._since(bal),
                         [("Payment received", date(2026, 10, 2), Decimal("-40.00")),
                          ("Order DK-300", date(2026, 10, 3), Decimal("50.00"))])
        self.assertEqual((bal["previous"], bal["after"]), (Decimal("100.00"), Decimal("500.00")))

    def test_a_later_order_shipped_twice_is_one_line(self):
        self._move("390.00", "order_sale", order=self.order)
        later = self._order(self.laleli, self.oleg, "DK-300", Decimal("10"), Decimal("5"))
        for amount, kind, day in (("50.00", "order_sale", 2), ("-50.00", "return_sale", 3),
                                  ("60.00", "order_sale", 4)):
            self._move(amount, kind, order=later, on=date(2026, 10, day), reference="DK-300")
        bal = self._only_balance(self._sheet())
        self.assertEqual(self._since(bal), [("Order DK-300", date(2026, 10, 4), Decimal("60.00"))])

    def test_a_later_order_taken_back_is_no_line(self):
        self._move("100.00")
        self._move("390.00", "order_sale", order=self.order)
        later = self._order(self.laleli, self.oleg, "DK-300", Decimal("10"), Decimal("5"))
        self._move("50.00", "order_sale", order=later, on=date(2026, 10, 2), reference="DK-300")
        self._move("-50.00", "return_sale", order=later, on=date(2026, 10, 3), reference="DK-300")
        resp = self._sheet()
        self.assertEqual(self._only_balance(resp)["since"], [])
        self.assertNotContains(resp, "Since this order")

    def test_an_order_shipped_again_counts_from_its_last_sale(self):
        """Reopened and shipped again: the account's row above the standing
        sale is what was owed before it, money paid in between included."""
        self._move("100.00")
        self._move("390.00", "order_sale", order=self.order)
        self._move("-390.00", "return_sale", order=self.order, on=date(2026, 10, 2))
        self._move("-30.00", "collection", on=date(2026, 10, 3))
        self._move("390.00", "order_sale", order=self.order, on=date(2026, 10, 4))
        bal = self._only_balance(self._sheet())
        self.assertEqual((bal["previous"], bal["since"], bal["after"]),
                         (Decimal("70.00"), [], Decimal("460.00")))

    def test_a_payment_in_another_book_since_is_listed_too(self):
        self._move("100.00")
        ergene_account = CurrentAccount.objects.create(
            book=self.ergene, contact=self.oleg, code="C-E", name=self.oleg.name,
            type="customer", default_currency=self.usd)
        self._move("50.00", account=ergene_account)
        self._move("390.00", "order_sale", order=self.order)
        self._move("-20.00", "collection", account=ergene_account, on=date(2026, 10, 2))
        bal = self._only_balance(self._sheet())
        self.assertEqual((bal["previous"], bal["after"]), (Decimal("150.00"), Decimal("520.00")))
        self.assertEqual([line["amount"] for line in bal["since"]], [Decimal("-20.00")])

    def test_a_combined_sheet_counts_from_the_first_to_ship(self):
        self._move("100.00")
        other = self._order(self.laleli, self.oleg, "DK-291", Decimal("10"), Decimal("5"))
        self._move("390.00", "order_sale", order=self.order)
        self._move("-20.00", "collection", on=date(2026, 10, 2))
        self._move("50.00", "order_sale", order=other, on=date(2026, 10, 3))
        resp = self.client.get(reverse("operating:order_print_combined"),
                               {"ids": f"{self.order.pk},{other.pk}", "html": "1"})
        bal = self._only_balance(resp)
        self.assertEqual((bal["previous"], bal["this_orders"], bal["after"]),
                         (Decimal("100.00"), Decimal("440.00"), Decimal("520.00")))
        self.assertEqual([line["amount"] for line in bal["since"]], [Decimal("-20.00")])
        self.assertContains(resp, "Since these orders")

    def test_when_we_owe_them_it_says_in_credit(self):
        self._move("-500.00", "collection")
        resp = self._sheet()
        bal = self._only_balance(resp)
        self.assertEqual(bal["after"], Decimal("-110.00"))
        self.assertContains(resp, "In credit")
        self.assertContains(resp, "$110.00")
        self.assertContains(resp, "$500.00 in credit")

    def test_nothing_prints_when_it_comes_to_zero(self):
        self._move("-390.00", "collection")
        resp = self._sheet()
        self.assertEqual(resp.context["order_balances"], [])
        self.assertNotContains(resp, "Previous balance")

    def test_nothing_prints_when_nothing_was_owed_before(self):
        """"Previous balance $0.00" and a Balance due equal to the total
        would only repeat the line above them."""
        resp = self._sheet()
        self.assertEqual(resp.context["order_balances"], [])
        self.assertNotContains(resp, "Previous balance")

    def test_an_order_with_no_customer_prints_no_balance(self):
        """A walk-in sale posts to the shared retail account — the shop's
        balance, not the customer's."""
        walk_in = self._order(self.laleli, None, "R-1", Decimal("1"), Decimal("5"))
        walk_in.current_account = self.account
        walk_in.save()
        self._move("100.00")
        self.assertEqual(self._sheet(walk_in).context["order_balances"], [])

    def test_a_sheet_across_books_adds_the_books_up(self):
        self._move("100.00")
        other = self._order(self.ergene, self.oleg, "DK-291", Decimal("19.50"), Decimal("4.50"))
        self._move("50.00", account=other.current_account)
        resp = self.client.get(reverse("operating:order_print_combined"),
                               {"ids": f"{self.order.pk},{other.pk}", "html": "1"})
        bal = self._only_balance(resp)
        self.assertEqual((bal["previous"], bal["this_orders"], bal["after"]),
                         (Decimal("150.00"), Decimal("477.75"), Decimal("627.75")))
        self.assertEqual({b["account"].book.name: b["previous"] for b in bal["books"]},
                         {"Laleli Fabric": Decimal("100.00"), "Ergene Fabric": Decimal("50.00")})
        self.assertContains(resp, "These orders")

    def test_one_order_counts_the_customers_other_books(self):
        """İnsar's Laleli order: what they owe in Ergene is owed too."""
        self._move("100.00")
        ergene_account = CurrentAccount.objects.create(
            book=self.ergene, contact=self.oleg, code="C-E", name=self.oleg.name,
            type="customer", default_currency=self.usd)
        self._move("922.75", account=ergene_account)
        resp = self._sheet()
        bal = self._only_balance(resp)
        self.assertEqual((bal["previous"], bal["after"]), (Decimal("1022.75"), Decimal("1412.75")))
        self.assertEqual([b["account"].book.name for b in bal["books"]],
                         ["Laleli Fabric", "Ergene Fabric"])
        self.assertContains(resp, "$1,022.75")
        self.assertContains(resp, "$1,412.75")

    def test_the_sheet_names_no_book(self):
        """The customer owes one business; a white-label sheet especially
        must not say which of ours the money sits in."""
        self._move("100.00")
        ergene_account = CurrentAccount.objects.create(
            book=self.ergene, contact=self.oleg, code="C-E", name=self.oleg.name,
            type="customer", default_currency=self.usd)
        self._move("922.75", account=ergene_account)
        resp = self._sheet()
        self.assertNotContains(resp, "Ergene Fabric")
        self.assertNotContains(resp, "$922.75")

    def test_a_book_the_printer_cannot_see_is_left_out(self):
        from authentication.models import Member
        self._move("100.00")
        ergene_account = CurrentAccount.objects.create(
            book=self.ergene, contact=self.oleg, code="C-E", name=self.oleg.name,
            type="customer", default_currency=self.usd)
        self._move("922.75", account=ergene_account)
        clerk = User.objects.create_user("clerk", "c@t.com", "pw")
        member, _ = Member.objects.get_or_create(user=clerk)
        member.books.add(self.laleli)
        from operating.order_balance import order_balances
        bal, = order_balances([self.order], {self.order.pk: Decimal("390.00")}, member)
        self.assertEqual((bal["previous"], bal["books"]), (Decimal("100.00"), []))

    def test_a_single_book_holding_a_balance_is_not_listed(self):
        self._move("100.00")
        CurrentAccount.objects.create(
            book=self.ergene, contact=self.oleg, code="C-E", name=self.oleg.name,
            type="customer", default_currency=self.usd)
        bal = self._only_balance(self._sheet())
        self.assertEqual(bal["books"], [])

    def test_the_excel_carries_the_same_figures(self):
        from openpyxl import load_workbook
        self._move("100.00")
        resp = self.client.get(reverse("operating:order_excel", args=[self.order.pk]))
        ws = load_workbook(BytesIO(resp.content)).active
        values = [[c for c in row if c is not None] for row in ws.iter_rows(values_only=True)]
        self.assertIn(["Previous balance", 100.0], values)
        self.assertIn(["This order", 390.0], values)
        self.assertIn(["Balance due", 490.0], values)

    def test_the_excel_lists_what_came_since(self):
        from openpyxl import load_workbook
        self._move("100.00")
        self._move("390.00", "order_sale", order=self.order)
        self._move("-200.00", "collection", on=date(2026, 10, 2))
        resp = self.client.get(reverse("operating:order_excel", args=[self.order.pk]))
        ws = load_workbook(BytesIO(resp.content)).active
        values = [[c for c in row if c not in (None, "")] for row in ws.iter_rows(values_only=True)]
        at = values.index(["Previous balance", 100.0])
        self.assertEqual(values[at:at + 5], [
            ["Previous balance", 100.0], ["This order", 390.0], ["Since this order"],
            ["Payment received · 02 Oct 2026", -200.0], ["Balance due", 290.0]])

    def test_the_combined_excel_sums_the_books(self):
        from openpyxl import load_workbook
        self._move("-500.00", "collection")
        other = self._order(self.ergene, self.oleg, "DK-291", Decimal("19.50"), Decimal("4.50"))
        self._move("30.00", account=other.current_account)
        resp = self.client.get(reverse("operating:order_excel_combined"),
                               {"ids": f"{self.order.pk},{other.pk}"})
        ws = load_workbook(BytesIO(resp.content)).active
        values = [[c for c in row if c is not None] for row in ws.iter_rows(values_only=True)]
        cells = {str(v) for row in values for v in row}
        self.assertFalse(cells & {"Laleli Fabric", "Ergene Fabric", "Laleli Fabric (in credit)"})
        self.assertIn(["Previous balance (in credit)", 470.0], values)
        self.assertIn(["Balance due", 7.75], values)


class OrderPrintSku(OlegsAccount, TestCase):
    """The product cell carries the variant's SKU — the code a customer
    reorders by — and the parent's only where the variant has none."""

    def test_the_variant_sku_is_printed_once(self):
        resp = self._sheet()
        self.assertContains(resp, "KZL000315.BLACK", count=1)
        self.assertNotContains(resp, '<div class="sku">KZL000315</div>')

    def test_a_variant_with_no_sku_shows_the_parents(self):
        ProductVariant.objects.filter(pk=self.black.pk).update(variant_sku="")
        self.assertContains(self._sheet(), '<div class="sku">KZL000315</div>')


class PrintMenuChoices(OlegsAccount, TestCase):
    """The chevron on the order page's Print and Excel: ?balance=0 leaves
    the balance off, ?white_label=1 leaves the business's name off."""

    def test_no_balance_leaves_it_off_the_sheet(self):
        self._move("100.00")
        resp = self.client.get(reverse("operating:order_print", args=[self.order.pk]),
                               {"html": "1", "balance": "0"})
        self.assertEqual(resp.context["order_balances"], [])
        self.assertNotContains(resp, "Previous balance")

    def test_white_label_prints_no_name(self):
        self._move("100.00")
        resp = self.client.get(reverse("operating:order_print", args=[self.order.pk]),
                               {"html": "1", "white_label": "1"})
        self.assertNotContains(resp, 'class="brand"')
        self.assertNotContains(resp, 'class="nejum"')
        # The balance stays: white label takes the name off, nothing else.
        self.assertContains(resp, 'class="balance"')

    def test_a_plain_click_still_prints_both(self):
        self._move("100.00")
        resp = self._sheet()
        self.assertContains(resp, 'class="brand"')
        self.assertContains(resp, 'class="balance"')

    def test_the_combined_sheet_takes_the_same_choices(self):
        self._move("100.00")
        resp = self.client.get(reverse("operating:order_print_combined"),
                               {"ids": str(self.order.pk), "html": "1",
                                "balance": "0", "white_label": "1"})
        self.assertEqual(resp.context["order_balances"], [])
        self.assertNotContains(resp, 'class="brand"')

    def test_the_excel_takes_the_same_choices(self):
        from openpyxl import load_workbook
        self._move("100.00")
        resp = self.client.get(reverse("operating:order_excel", args=[self.order.pk]),
                               {"balance": "0", "white_label": "1"})
        ws = load_workbook(BytesIO(resp.content)).active
        values = [c for row in ws.iter_rows(values_only=True) for c in row if c is not None]
        self.assertNotIn("Previous balance", values)
        self.assertFalse(ws.cell(1, 1).value)
        self.assertFalse(ws.oddFooter.center.text)

    def test_the_order_page_offers_the_choices(self):
        resp = self.client.get(reverse("operating:order_detail", args=[self.order.pk]))
        self.assertContains(resp, 'data-print-options="balance plain"', count=2)
        self.assertContains(resp, "White label, no balance")

    def test_the_contact_pages_order_card_offers_them_too(self):
        """Order history's Print selected and Excel: links pointed at the
        ticked orders by script, so they start with no address at all."""
        resp = self.client.get(reverse("crm:contact_detail", kwargs={"pk": self.oleg.pk}))
        self.assertContains(resp, 'data-print-options="balance plain"', count=2)
        self.assertContains(resp, 'data-base-href="%s"' % reverse("operating:order_print_combined"))
        self.assertContains(resp, 'data-base-href="%s"' % reverse("operating:order_excel_combined"))
        self.assertContains(resp, "White label, no balance")
