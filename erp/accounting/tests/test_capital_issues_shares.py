"""Capital in a book with a share price issues its shares with it.

Almaty's cash payments from Aina were recorded as capital and left without
shares, because issuing them was a second step on the shares page that
nobody took. Now a book that has issued shares against a contribution has
a price (that contribution's value over its shares), and every later
contribution is issued shares at it when saved: a ShareIssuance of its own,
dated to the contribution and linked to it. Correcting the contribution
corrects the issue; deleting it removes the issue. A book with no such
issue behaves as before (test_capital_shares_default).

Run with:
    python manage.py test accounting.tests.test_capital_issues_shares
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import (Book, CashAccount, CurrencyCategory, EquityCapital,
                               ShareIssuance, StakeholderBook)
from accounting.services_shares import share_note, share_price
from authentication.models import Member


class CapitalIssuesSharesTest(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_superuser(username="share_tester", password="pw")
        self.client.force_login(self.user)
        self.usd = CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        self.book = Book.objects.create(name="Almaty", total_shares=1_000_000)
        self.cash = CashAccount.objects.create(
            book=self.book, name="Cash", currency=self.usd, balance=Decimal("0.00"))
        owner = User.objects.create_user(username="owner", password="pw")
        self.member = Member.objects.get(user=owner)
        self.holding = StakeholderBook.objects.create(member=self.member, book=self.book, shares=0)
        # The first issue sets the price: 1,000,000 shares for $1,000.
        self._post_capital("1000.00", date="2026-09-14")
        self.first = EquityCapital.objects.get()
        self.assertFalse(self.first.issuances.exists(), "no price yet, so nothing issued")
        ShareIssuance.objects.create(stakeholder=self.holding, shares=1_000_000,
                                     date="2026-09-14", reason="capital", capital=self.first)

    def _post_capital(self, amount, date="2026-11-10"):
        return self.client.post(
            reverse("accounting:add_equity_capital", kwargs={"pk": self.book.pk}),
            {"book": self.book.pk, "member": self.member.pk, "date_invested": date,
             "paid_in": "cash", "cash_account": self.cash.pk, "amount": amount})

    def _latest(self):
        return EquityCapital.objects.exclude(pk=self.first.pk).get()

    def test_the_price_is_the_first_issue(self):
        price, issue = share_price(self.book)
        self.assertEqual(price, Decimal("0.001"))
        self.assertEqual(issue.capital_id, self.first.pk)

    def test_a_contribution_issues_its_shares(self):
        r = self._post_capital("445.40")
        self.assertEqual(r.status_code, 302)
        capital = self._latest()
        issue = capital.issuances.get()
        self.assertEqual(issue.shares, 445_400)
        self.assertEqual(str(issue.date), "2026-11-10")
        self.assertEqual(issue.reason, "capital")
        self.assertEqual(issue.created_by, self.user.member)
        self.holding.refresh_from_db()
        self.book.refresh_from_db()
        self.assertEqual(self.holding.shares, 1_445_400)
        self.assertEqual(self.book.total_shares, 1_445_400, "a fully issued pool grows")

    def test_shares_round_to_a_whole_share(self):
        # Almaty's capital 41: $445.40 at 10,000,000 for $16,553.
        from accounting.services_shares import shares_for
        price = Decimal("16553") / Decimal(10_000_000)
        self.assertEqual(shares_for(Decimal("445.40"), price), 269_075)

    def test_the_form_says_so_before_saving(self):
        r = self.client.get(reverse("accounting:add_equity_capital", kwargs={"pk": self.book.pk}))
        self.assertContains(r, "0.0010000 USD a share")
        self.assertIn("14.09.2026", share_note(self.book))

    def test_correcting_the_amount_corrects_the_shares(self):
        self._post_capital("445.40")
        capital = self._latest()
        r = self.client.post(
            reverse("accounting:edit_equity_capital",
                    kwargs={"pk": self.book.pk, "source_pk": capital.pk}),
            {"book": self.book.pk, "member": self.member.pk, "date_invested": "2026-11-11",
             "paid_in": "cash", "cash_account": self.cash.pk, "amount": "500.00",
             "currency": self.usd.pk})
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["form"].errors)
        issue = capital.issuances.get()
        self.assertEqual(issue.shares, 500_000)
        self.assertEqual(str(issue.date), "2026-11-11")
        self.holding.refresh_from_db()
        self.book.refresh_from_db()
        self.assertEqual(self.holding.shares, 1_500_000)
        self.assertEqual(self.book.total_shares, 1_500_000)

    def test_deleting_the_contribution_takes_its_shares(self):
        self._post_capital("445.40")
        capital = self._latest()
        self.client.post(reverse("accounting:delete_equity_capital",
                                 kwargs={"pk": self.book.pk, "source_pk": capital.pk}))
        self.assertFalse(EquityCapital.objects.filter(pk=capital.pk).exists())
        self.assertFalse(ShareIssuance.objects.filter(shares=445_400).exists())
        self.holding.refresh_from_db()
        self.book.refresh_from_db()
        self.assertEqual(self.holding.shares, 1_000_000)
        self.assertEqual(self.book.total_shares, 1_000_000)

    def test_a_pool_with_room_is_drawn_on_first(self):
        self.book.total_shares = 2_000_000
        self.book.save(update_fields=["total_shares"])
        self._post_capital("445.40")
        self.book.refresh_from_db()
        self.assertEqual(self.book.total_shares, 2_000_000)

    def test_shares_split_by_hand_are_left_alone(self):
        self._post_capital("445.40")
        capital = self._latest()
        ShareIssuance.objects.create(stakeholder=self.holding, shares=-100, date="2026-11-12",
                                     reason="correction", capital=capital)
        from accounting.services_shares import sync_capital_shares
        self.assertIsNone(sync_capital_shares(capital))
        self.assertEqual(sorted(capital.issuances.values_list("shares", flat=True)),
                         [-100, 445_400])
