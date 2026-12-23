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
        self.assertEqual(original.partner_payment, partner)
        self.assertEqual(self._balance(self.l_drawer), Decimal("100.00"))
        self.assertEqual(self._balance(self.e_drawer), Decimal("5000.00"))
        self.assertFalse(CashTransactionEntry.objects.filter(book=self.laleli).exists())
        self.assertEqual(self._cash_ledger(self.laleli), Decimal("0"))

    def test_the_cancelled_half_still_says_where_it_came_from(self):
        original = self._payment(into=self.l_drawer)
        partner = original.partner_payment
        original.cancel()
        original.delete()
        partner.refresh_from_db()
        self.assertTrue(partner.is_mirror)
        self.assertEqual(partner.entered_in, (self.ergene, original.number))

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
        self.assertEqual(original.partner_payment.status, "cancelled")
        self.assertEqual(self._balance(self.l_drawer), Decimal("100.00"))
        self.assertEqual(self._clearing(self.laleli), Decimal("1107.89"))

    def test_naming_it_again_brings_the_same_half_back(self):
        original = self._payment(into=self.l_drawer)
        number = original.partner_payment.number
        original.mirror_cash_account = None
        original.save()
        original.resync_posted_movement()
        original.mirror_cash_account = self.l_drawer
        original.save()
        original.resync_posted_movement()
        self.assertEqual(Payment.objects.filter(book=self.laleli).count(), 1)
        partner = original.partner_payment
        self.assertEqual((partner.number, partner.status), (number, "confirmed"))
        self.assertEqual(self._balance(self.l_drawer), Decimal("1207.89"))
        self.assertEqual(self._clearing(self.laleli), Decimal("0"))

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


class AnExpenseThePairedAccountPaid(_Pair):
    """Laleli records an expense Ergene paid: Laleli owes Ergene more, and
    the money left Ergene's drawer — so Ergene's books show a payment."""

    def _expense(self, amount="500.00", *, cash=None):
        from accounting.models import EquityExpense
        from accounting.views import post_expense
        expense = EquityExpense.objects.create(
            book=self.laleli, paid_by_current_account=self.l_account,
            mirror_cash_account=cash, currency=self.usd,
            amount=Decimal(amount), date=self.DAY, description="Rent")
        post_expense(self.laleli, expense)
        return expense

    def test_the_money_leaves_the_paying_drawer(self):
        self._expense(cash=self.e_drawer)
        self.assertEqual(self._balance(self.e_drawer), Decimal("4500.00"))
        partner = Payment.objects.get(book=self.ergene)
        self.assertEqual(partner.type, "payment")
        self.assertEqual(partner.current_account, self.e_account)
        self.assertTrue(partner.is_mirror)
        self.assertEqual(partner.entered_in[0], self.laleli)
        self.assertEqual(self._clearing(self.ergene), Decimal("0"))
        self.assertEqual(self._cash_ledger(self.ergene), Decimal("-500.00"))
        self.e_account.refresh_from_db()
        self.assertEqual(self.e_account.cached_balance, Decimal("500.00"))

    def test_the_paying_books_half_cannot_be_cancelled_there(self):
        self._expense(cash=self.e_drawer)
        with self.assertRaises(ValidationError):
            Payment.objects.get(book=self.ergene).cancel()

    def test_deleting_the_expense_puts_the_money_back(self):
        from accounting.views import unpost_expense
        expense = self._expense(cash=self.e_drawer)
        unpost_expense(expense)
        expense.delete()
        self.assertEqual(self._balance(self.e_drawer), Decimal("5000.00"))
        partner = Payment.objects.get(book=self.ergene)
        self.assertEqual(partner.status, "cancelled")
        self.assertTrue(partner.is_mirror)
        self.assertEqual(partner.entered_in, (self.laleli, "Rent"))
        self.assertFalse(CashTransactionEntry.objects.filter(book=self.ergene).exists())
        self.assertEqual(self._cash_ledger(self.ergene), Decimal("0"))

    def test_an_edit_leaves_one_payment_at_the_new_figure(self):
        from accounting.models import EquityExpense
        from accounting.views import post_expense, unpost_expense
        expense = self._expense(cash=self.e_drawer)
        number = Payment.objects.get(book=self.ergene).number
        unpost_expense(EquityExpense.objects.get(pk=expense.pk), keep_account_movement=True)
        expense.amount = Decimal("300.00")
        expense.save()
        post_expense(self.laleli, expense)
        partner = Payment.objects.get(book=self.ergene)
        self.assertEqual((partner.number, partner.status, partner.amount),
                         (number, "confirmed", Decimal("300.00")))
        self.assertEqual(self._balance(self.e_drawer), Decimal("4700.00"))
        self.assertEqual(self._cash_ledger(self.ergene), Decimal("-300.00"))

    def test_an_edit_onto_a_cash_account_takes_it_back(self):
        from accounting.models import EquityExpense
        from accounting.views import post_expense, unpost_expense
        CashAccount.objects.filter(pk=self.l_drawer.pk).update(balance=Decimal("1000.00"))
        expense = self._expense(cash=self.e_drawer)
        unpost_expense(EquityExpense.objects.get(pk=expense.pk), keep_account_movement=True)
        expense.paid_by_current_account = None
        expense.mirror_cash_account = None
        expense.cash_account = self.l_drawer
        expense.save()
        post_expense(self.laleli, expense)
        self.assertEqual(Payment.objects.get(book=self.ergene).status, "cancelled")
        self.assertEqual(self._balance(self.e_drawer), Decimal("5000.00"))
        self.assertEqual(self._balance(self.l_drawer), Decimal("500.00"))

    def test_a_dividend_paid_by_the_pair_leaves_its_drawer_too(self):
        from accounting.models import EquityDivident
        from accounting.views import post_cash_outflow
        dividend = EquityDivident.objects.create(
            book=self.laleli, paid_by_current_account=self.l_account,
            mirror_cash_account=self.e_drawer, currency=self.usd,
            amount=Decimal("200.00"), date=self.DAY)
        post_cash_outflow(self.laleli, dividend)
        self.assertEqual(self._balance(self.e_drawer), Decimal("4800.00"))

    def test_the_edit_page_keeps_the_same_payment(self):
        from accounting.models import EquityExpense, ExpenseCategory
        user = get_user_model().objects.create_superuser("mirzael", password="pw")
        user.member.books.set([self.ergene, self.laleli])
        self.client.force_login(user)
        expense = self._expense(cash=self.e_drawer)
        expense.category = ExpenseCategory.objects.create(name="Rent")
        expense.save()
        number = Payment.objects.get(book=self.ergene).number
        response = self.client.post(
            reverse("accounting:edit_equity_expense", kwargs={"pk": self.laleli.pk,
                                                               "expense_pk": expense.pk}),
            {"book": self.laleli.pk, "category": expense.category_id, "amount": "250.00",
             "date": "2026-12-22", "currency": self.usd.pk, "description": "Rent",
             "paid_by_current_account": self.l_account.pk,
             "mirror_cash_account": self.e_drawer.pk})
        self.assertEqual(response.status_code, 302, getattr(response, "context", None)
                         and response.context["form"].errors)
        self.assertEqual(EquityExpense.objects.get(pk=expense.pk).amount, Decimal("250.00"))
        partner = Payment.objects.get(book=self.ergene)
        self.assertEqual((partner.number, partner.amount), (number, Decimal("250.00")))
        self.assertEqual(self._balance(self.e_drawer), Decimal("4750.00"))

    def test_the_dividend_edit_page_keeps_the_same_payment(self):
        from accounting.models import EquityDivident
        from accounting.views import post_cash_outflow
        user = get_user_model().objects.create_superuser("mirzael", password="pw")
        user.member.books.set([self.ergene, self.laleli])
        self.client.force_login(user)
        dividend = EquityDivident.objects.create(
            book=self.laleli, paid_by_current_account=self.l_account,
            mirror_cash_account=self.e_drawer, currency=self.usd,
            amount=Decimal("200.00"), date=self.DAY)
        post_cash_outflow(self.laleli, dividend)
        number = Payment.objects.get(book=self.ergene).number
        response = self.client.post(
            reverse("accounting:edit_equity_dividend", kwargs={"pk": self.laleli.pk,
                                                                "source_pk": dividend.pk}),
            {"book": self.laleli.pk, "amount": "150.00", "date": "2026-12-22",
             "currency": self.usd.pk, "paid_by_current_account": self.l_account.pk,
             "mirror_cash_account": self.e_drawer.pk})
        self.assertEqual(response.status_code, 302, getattr(response, "context", None)
                         and response.context["form"].errors)
        partner = Payment.objects.get(book=self.ergene)
        self.assertEqual((partner.number, partner.amount), (number, Decimal("150.00")))
        self.assertEqual(self._balance(self.e_drawer), Decimal("4850.00"))


class TheExpenseFormAsks(_Pair):
    def _form(self, **extra):
        from accounting.forms import EquityExpenseForm
        from accounting.models import ExpenseCategory
        category = ExpenseCategory.objects.create(name="Rent")
        data = {"book": self.laleli.pk, "category": category.pk, "amount": "500.00",
                "date": "2026-12-22", "currency": self.usd.pk,
                "paid_by_current_account": self.l_account.pk, **extra}
        return EquityExpenseForm(data, book=self.laleli)

    def test_the_paying_books_cash_is_required(self):
        form = self._form()
        self.assertFalse(form.is_valid())
        self.assertIn("mirror_cash_account", form.errors)

    def test_a_cash_account_of_the_paying_book_is_accepted(self):
        form = self._form(mirror_cash_account=self.e_drawer.pk)
        self.assertTrue(form.is_valid(), form.errors)

    def test_this_books_own_cash_is_not_offered(self):
        form = self._form(mirror_cash_account=self.l_drawer.pk)
        self.assertFalse(form.is_valid())

    def test_an_account_that_is_not_paired_is_not_asked(self):
        other = CurrentAccount.objects.create(
            book=self.laleli, code="L2", name="Landlord", default_currency=self.usd)
        form = self._form(paid_by_current_account=other.pk)
        self.assertTrue(form.is_valid(), form.errors)


class _TransferPair(_Pair):
    def setUp(self):
        super().setUp()
        self.nadya = CurrentAccount.objects.create(
            book=self.ergene, code="E2", name="Nadya", default_currency=self.usd)
        self.l_nadya = CurrentAccount.objects.create(
            book=self.laleli, code="L2", name="Nadya", default_currency=self.usd)

    def _transfer(self, amount="900.00", *, cash=None, account=None, to=None):
        from accounting.models_accounts import CurrentAccountTransfer
        transfer = CurrentAccountTransfer.objects.create(
            book=self.ergene, date=self.DAY, from_current_account=self.nadya,
            to_current_account=to or self.e_account, amount=Decimal(amount), currency=self.usd,
            mirror_cash_account=cash, mirror_current_account=account)
        transfer.post()
        return transfer

    def _balance_of(self, account):
        account.refresh_from_db()
        return account.cached_balance


class ATransferOntoThePairedAccount(_TransferPair):
    """Ergene moves $900 of Nadya's debt onto its Laleli account. Laleli
    now owes Ergene $900 more — and says where that came from: Nadya paid
    Laleli in cash, or Laleli took her debt over."""

    def test_cash_lands_in_the_other_drawer(self):
        self._transfer(cash=self.l_drawer)
        self.assertEqual(self._balance(self.l_drawer), Decimal("1000.00"))
        partner = Payment.objects.get(book=self.laleli)
        self.assertEqual((partner.type, partner.amount, partner.current_account),
                         ("collection", Decimal("900.00"), self.l_account))
        self.assertTrue(partner.is_mirror)
        self.assertEqual(partner.entered_in[0], self.ergene)
        self.assertEqual(self._clearing(self.laleli), Decimal("0"))
        self.assertEqual(self._balance_of(self.l_account), Decimal("-900.00"))

    def test_a_debt_taken_over_lands_on_the_other_books_account(self):
        self._transfer(account=self.l_nadya)
        self.assertEqual(self._balance_of(self.l_nadya), Decimal("900.00"))
        self.assertEqual(self._balance_of(self.l_account), Decimal("-900.00"))
        self.assertEqual(self._clearing(self.laleli), Decimal("0"))
        self.assertEqual(self._balance(self.l_drawer), Decimal("100.00"))
        self.assertFalse(Payment.objects.filter(book=self.laleli).exists())

    def test_the_counterpart_is_locked(self):
        self._transfer(account=self.l_nadya)
        row = CurrentAccountMovement.objects.get(current_account=self.l_nadya)
        row.amount = Decimal("1.00")
        with self.assertRaises(ValidationError):
            row.save()
        with self.assertRaises(ValidationError):
            row.delete()

    def test_an_edit_follows_in_place(self):
        transfer = self._transfer(account=self.l_nadya)
        row = CurrentAccountMovement.objects.get(current_account=self.l_nadya)
        transfer.amount = Decimal("400.00")
        transfer.save()
        transfer.repost()
        self.assertEqual(CurrentAccountMovement.objects.get(current_account=self.l_nadya).pk, row.pk)
        self.assertEqual(self._balance_of(self.l_nadya), Decimal("400.00"))

    def test_switching_from_cash_to_an_account(self):
        transfer = self._transfer(cash=self.l_drawer)
        transfer.mirror_cash_account = None
        transfer.mirror_current_account = self.l_nadya
        transfer.save()
        transfer.repost()
        self.assertEqual(self._balance(self.l_drawer), Decimal("100.00"))
        self.assertEqual(Payment.objects.get(book=self.laleli).status, "cancelled")
        self.assertEqual(self._balance_of(self.l_nadya), Decimal("900.00"))
        self.assertEqual(self._clearing(self.laleli), Decimal("0"))

    def test_undo_takes_it_all_back(self):
        transfer = self._transfer(account=self.l_nadya)
        transfer.unpost()
        self.assertEqual(self._balance_of(self.l_nadya), Decimal("0.00"))
        self.assertEqual(self._balance_of(self.l_account), Decimal("0.00"))
        self.assertFalse(CurrentAccountMovement.objects.filter(book=self.laleli).exists())

    def test_moving_the_leg_off_the_paired_account_takes_the_mirror_back(self):
        other = CurrentAccount.objects.create(
            book=self.ergene, code="E3", name="Somebody", default_currency=self.usd)
        transfer = self._transfer(cash=self.l_drawer)
        transfer.to_current_account = other
        transfer.mirror_cash_account = None
        transfer.save()
        transfer.repost()
        self.assertEqual(self._balance_of(self.l_account), Decimal("0.00"))
        self.assertEqual(self._balance(self.l_drawer), Decimal("100.00"))
        self.assertFalse(CurrentAccountMovement.objects.filter(book=self.laleli).exists())


class TheTransferFormAsks(_TransferPair):
    def _form(self, **extra):
        from accounting.forms import CurrentAccountTransferForm
        data = {"book": self.ergene.pk, "date": "2026-12-23", "amount": "900.00",
                "currency": self.usd.pk, "from_current_account": self.nadya.pk,
                "to_current_account": self.e_account.pk, **extra}
        return CurrentAccountTransferForm(data, book=self.ergene)

    def test_an_answer_is_required(self):
        form = self._form()
        self.assertFalse(form.is_valid())
        self.assertIn("mirror_cash_account", form.errors)

    def test_a_cash_account_or_an_account_is_accepted(self):
        self.assertTrue(self._form(mirror_cash_account=self.l_drawer.pk).is_valid())
        self.assertTrue(self._form(mirror_current_account=self.l_nadya.pk).is_valid())

    def test_not_both(self):
        form = self._form(mirror_cash_account=self.l_drawer.pk,
                          mirror_current_account=self.l_nadya.pk)
        self.assertFalse(form.is_valid())

    def test_this_books_own_cash_is_not_offered(self):
        self.assertFalse(self._form(mirror_cash_account=self.e_drawer.pk).is_valid())

    def test_the_paired_account_itself_is_not_offered(self):
        self.assertFalse(self._form(mirror_current_account=self.l_account.pk).is_valid())

    def test_a_transfer_between_ordinary_accounts_is_not_asked(self):
        other = CurrentAccount.objects.create(
            book=self.ergene, code="E3", name="Somebody", default_currency=self.usd)
        form = self._form(to_current_account=other.pk, mirror_cash_account=self.l_drawer.pk)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["mirror_cash_account"])

    def test_the_page_posts_it(self):
        user = get_user_model().objects.create_superuser("mirzael", password="pw")
        user.member.books.set([self.ergene, self.laleli])
        self.client.force_login(user)
        url = reverse("accounting:make_in_transfer", kwargs={"pk": self.ergene.pk})
        page = self.client.get(url + "?mode=current_account")
        self.assertContains(page, 'name="mirror_current_account"')
        self.assertContains(page, 'data-partner-book="%d"' % self.laleli.pk)
        # Laleli's figures are not Ergene's to see: names only.
        CashAccount.objects.filter(pk=self.l_drawer.pk).update(balance=Decimal("4321.98"))
        CurrentAccount.objects.filter(pk=self.l_nadya.pk).update(cached_balance=Decimal("8765.43"))
        page = self.client.get(url + "?mode=current_account").content.decode()
        self.assertNotIn("4321", page)
        self.assertNotIn("8765", page)
        self.client.post(url, {"mode": "current_account", "book": self.ergene.pk,
                               "date": "2026-12-23", "amount": "900.00", "currency": self.usd.pk,
                               "from_current_account": self.nadya.pk,
                               "to_current_account": self.e_account.pk,
                               "mirror_current_account": self.l_nadya.pk})
        self.assertEqual(self._balance_of(self.l_nadya), Decimal("900.00"))
