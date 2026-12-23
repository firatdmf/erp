"""A payment between the two books moves cash in both, when it went there.

Ergene paid Laleli 1,107.89 from its drawer (PAY-2026-000024). The mirror
put it on Laleli's Ergene account and parked the other side in
Inter-company Clearing, so Laleli's drawer never showed the money it
held. A payment on the paired account is money handed over, so it now
names the other book's cash account the money went through. Paying
something of the other book's is recorded in that book, not here.
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from accounting.models import (Book, CashAccount, CashTransactionEntry,
                               CurrencyCategory)
from accounting.models_accounts import (CurrentAccount, CurrentAccountMovement,
                                        Payment)
from accounting.models_ledger import ChartAccount
from accounting.services_ledger import ensure_chart
from accounting.services_mirror import pair_accounts


class _Pair(TestCase):
    DAY = date(2026, 12, 22)

    def setUp(self):
        self.usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.ergene = Book.objects.create(name="Ergene", base_currency=self.usd)
        self.laleli = Book.objects.create(name="Laleli", base_currency=self.usd)
        ensure_chart()
        self.e_drawer = CashAccount.objects.create(
            book=self.ergene, name="Drawer", currency=self.usd, balance=Decimal("5000.00"))
        self.l_drawer = CashAccount.objects.create(
            book=self.laleli, name="Drawer", currency=self.usd, balance=Decimal("100.00"))
        self.e_account = CurrentAccount.objects.create(
            book=self.ergene, code="E1", name="DEMFIRAT | LALELI", default_currency=self.usd)
        self.l_account = CurrentAccount.objects.create(
            book=self.laleli, code="L1", name="DEMFIRAT | ERGENE", default_currency=self.usd)
        pair_accounts(self.e_account, self.l_account)

    def _payment(self, amount="1107.89", *, into=None, type_="payment", method="cash",
                 confirm=True):
        payment = Payment.objects.create(
            current_account=self.e_account, book=self.ergene,
            number=f"PAY-{Payment.objects.count() + 1}", type=type_, method=method,
            status="draft", date=self.DAY, amount=Decimal(amount), currency=self.usd,
            cash_account=self.e_drawer, mirror_cash_account=into)
        if confirm:
            payment.confirm()
        return payment

    def _balance(self, cash):
        cash.refresh_from_db()
        return cash.balance

    def _clearing(self, book):
        return ChartAccount.objects.get(code="1950").balance(book)

    def _cash_ledger(self, book):
        return ChartAccount.objects.get(code="1000").balance(book)


class HandedOverLandsInTheOtherDrawer(_Pair):
    def test_the_money_shows_in_both_drawers(self):
        self._payment(into=self.l_drawer)
        self.assertEqual(self._balance(self.e_drawer), Decimal("3892.11"))
        self.assertEqual(self._balance(self.l_drawer), Decimal("1207.89"))

    def test_the_other_book_gets_a_collection_of_its_own(self):
        original = self._payment(into=self.l_drawer)
        partner = Payment.objects.get(book=self.laleli)
        self.assertEqual(partner.type, "collection")
        self.assertEqual(partner.status, "confirmed")
        self.assertEqual(partner.mirror_of, original)
        self.assertEqual(partner.cash_account, self.l_drawer)
        self.assertEqual(partner.amount, Decimal("1107.89"))
        self.assertEqual(partner.posted_movement.mirror_of, original.posted_movement)
        self.assertEqual(original.partner_payment, partner)
        self.assertTrue(CashTransactionEntry.objects.filter(
            book=self.laleli, cash_account=self.l_drawer, amount=Decimal("1107.89"),
            is_amount_positive=True).exists())

    def test_the_ledger_says_cash_not_clearing(self):
        self._payment(into=self.l_drawer)
        self.assertEqual(self._clearing(self.laleli), Decimal("0"))
        self.assertEqual(self._cash_ledger(self.laleli), Decimal("1107.89"))
        self.assertEqual(self._cash_ledger(self.ergene), Decimal("-1107.89"))

    def test_both_accounts_still_mirror(self):
        self._payment(into=self.l_drawer)
        self.l_account.refresh_from_db()
        self.e_account.refresh_from_db()
        self.assertEqual(self.e_account.cached_balance, Decimal("1107.89"))
        self.assertEqual(self.l_account.cached_balance, Decimal("-1107.89"))

    def test_a_collection_takes_it_out_of_the_other_drawer(self):
        self._payment("40.00", into=self.l_drawer, type_="collection")
        self.assertEqual(self._balance(self.e_drawer), Decimal("5040.00"))
        self.assertEqual(self._balance(self.l_drawer), Decimal("60.00"))
        self.assertEqual(Payment.objects.get(book=self.laleli).type, "payment")


class NoCashAccountWaitsInClearing(_Pair):
    def test_a_cheque_reaches_no_drawer(self):
        payment = self._payment(method="check")
        self.assertFalse(payment.needs_mirror_choice)
        self.assertEqual(self._balance(self.l_drawer), Decimal("100.00"))
        self.assertFalse(Payment.objects.filter(book=self.laleli).exists())
        self.assertEqual(self._clearing(self.laleli), Decimal("1107.89"))


class TheOriginalKeepsTheOtherHalfInStep(_Pair):
    def test_cancelling_gives_the_money_back(self):
        original = self._payment(into=self.l_drawer)
        partner = original.partner_payment
        original.cancel()
        partner.refresh_from_db()
        self.assertEqual(partner.status, "cancelled")
        self.assertEqual(self._balance(self.l_drawer), Decimal("100.00"))
        self.assertEqual(self._balance(self.e_drawer), Decimal("5000.00"))
        self.assertFalse(CashTransactionEntry.objects.filter(book=self.laleli).exists())
        self.assertEqual(self._cash_ledger(self.laleli), Decimal("0"))

    def test_an_edited_amount_follows(self):
        original = self._payment(into=self.l_drawer)
        original.amount = Decimal("1000.00")
        original.save()
        original.resync_posted_movement()
        self.assertEqual(original.partner_payment.amount, Decimal("1000.00"))
        self.assertEqual(self._balance(self.l_drawer), Decimal("1100.00"))
        self.assertEqual(self._cash_ledger(self.laleli), Decimal("1000.00"))

    def test_clearing_the_cash_account_takes_it_back_out(self):
        original = self._payment(into=self.l_drawer)
        original.mirror_cash_account = None
        original.save()
        original.resync_posted_movement()
        self.assertIsNone(original.partner_payment)
        self.assertEqual(self._balance(self.l_drawer), Decimal("100.00"))
        self.assertEqual(self._clearing(self.laleli), Decimal("1107.89"))

    def test_the_other_half_cannot_be_cancelled_on_its_own(self):
        partner = self._payment(into=self.l_drawer).partner_payment
        with self.assertRaises(ValidationError):
            partner.cancel()


class TheFormAsks(_Pair):
    def setUp(self):
        super().setUp()
        user = get_user_model().objects.create_user("mirzael", password="pw")
        user.member.books.set([self.ergene, self.laleli])
        user.member.default_book = self.ergene
        user.member.save(update_fields=["default_book"])
        self.client.force_login(user)

    def _post(self, **extra):
        data = {"account": self.e_account.pk, "type": "payment", "method": "cash",
                "date": "2026-12-22", "amount": "1107.89", "currency": self.usd.pk,
                "cash_account": self.e_drawer.pk, "auto_confirm": "1", **extra}
        return self.client.post(
            reverse("accounts:payment_create", kwargs={"book_id": self.ergene.pk}),
            data, follow=True)

    def test_the_picker_offers_the_other_books_cash(self):
        response = self.client.get(
            reverse("accounts:payment_create", kwargs={"book_id": self.ergene.pk})
            + f"?account={self.e_account.pk}")
        self.assertContains(response, 'name="mirror_cash_account"')
        self.assertContains(response, f'value="{self.l_drawer.pk}"')

    def test_no_answer_stays_a_draft(self):
        response = self._post()
        payment = Payment.objects.get(book=self.ergene)
        self.assertEqual(payment.status, "draft")
        texts = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue([t for t in texts if "other book" in t], texts)

    def test_a_cash_account_confirms_into_it(self):
        self._post(mirror_cash_account=self.l_drawer.pk)
        self.assertEqual(Payment.objects.get(book=self.ergene).status, "confirmed")
        self.assertEqual(self._balance(self.l_drawer), Decimal("1207.89"))

    def test_the_picker_offers_no_way_round_it(self):
        response = self.client.get(
            reverse("accounts:payment_create", kwargs={"book_id": self.ergene.pk})
            + f"?account={self.e_account.pk}")
        self.assertNotContains(response, 'value="behalf"')
        self._post(mirror_cash_account="behalf")
        self.assertFalse(Payment.objects.exists())

    def test_a_cash_account_of_this_book_is_refused(self):
        self._post(mirror_cash_account=self.e_drawer.pk)
        self.assertFalse(Payment.objects.exists())

    def test_the_other_half_has_no_edit_page(self):
        partner = self._payment(into=self.l_drawer).partner_payment
        response = self.client.get(reverse("accounts:payment_edit", kwargs={"pk": partner.pk}))
        self.assertRedirects(response, reverse("accounts:payment_detail", kwargs={"pk": partner.pk}),
                             fetch_redirect_response=False)
