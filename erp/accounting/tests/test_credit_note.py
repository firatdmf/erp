"""A credit note is the printout of a credit that takes back a sale.

Like an invoice it stores nothing: it is built from the account movement
every time — a discount given to a customer, or a sales return — with the
movement's id as its number (CN-<id>), its description as the reason and
its reference as the invoice it is against.
"""
from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from accounting.invoice_doc import build_credit_note_doc
from accounting.models import Book, CurrencyCategory
from accounting.models_accounts import CurrentAccount, CurrentAccountMovement


class CreditNoteBase(TestCase):
    def setUp(self):
        self.eur = CurrencyCategory.objects.create(code="EUR", name="Euro", symbol="€")
        self.book = Book.objects.create(name="Laleli Fabric", brand_name="Karven Home Collection")
        self.customer = CurrentAccount.objects.create(
            book=self.book, code="C-601", name="Delta Interiors", type="customer",
            default_currency=self.eur)
        self.credit = self._movement("discount", "-441.50",
                                     description="Defective goods",
                                     reference="Invoice #: FRT2026000000090")

        self.user = User.objects.create_user("staff_credit_note", password="pw")
        self.user.member.books.add(self.book)
        self.user.member.default_book = self.book
        self.user.member.save()
        self.client.force_login(self.user)

    def _movement(self, movement_type, amount, **extra):
        return CurrentAccountMovement.objects.create(
            current_account=self.customer, book=self.book, date=date(2026, 12, 8),
            movement_type=movement_type, amount=Decimal(amount), currency=self.eur,
            exchange_rate=Decimal("1.08650000"), **extra)


class WhichRowsAreCreditNotes(CreditNoteBase):

    def test_a_credit_that_takes_back_a_sale_is_one(self):
        self.assertTrue(self.credit.is_credit_note)
        self.assertTrue(self._movement("return_sale", "-100.00").is_credit_note)

    def test_a_debit_is_not(self):
        # A discount the other way round is one a supplier gave us.
        self.assertFalse(self._movement("discount", "100.00").is_credit_note)

    def test_a_credit_that_settles_or_writes_off_is_not(self):
        self.assertFalse(self._movement("collection", "-100.00").is_credit_note)
        self.assertFalse(self._movement("write_off", "-100.00").is_credit_note)

    def test_a_void_row_is_not(self):
        self.assertFalse(self._movement("discount", "-50.00", is_void=True).is_credit_note)


class TheCreditNote(CreditNoteBase):

    def test_it_mirrors_the_movement(self):
        doc = build_credit_note_doc(self.credit)
        self.assertEqual(doc.kind, "credit")
        self.assertEqual(doc.number, f"CN-{self.credit.pk}")
        self.assertEqual(doc.date, date(2026, 12, 8))
        self.assertEqual(doc.against, "Invoice #: FRT2026000000090")
        self.assertEqual(doc.party.name, "Delta Interiors")
        self.assertEqual(doc.issuer.name, "Karven Home Collection")
        self.assertEqual(doc.currency_code, "EUR")
        self.assertEqual([l.description for l in doc.lines], ["Defective goods"])
        self.assertEqual(doc.total, Decimal("441.50"))

    def test_the_page_prints_it(self):
        resp = self.client.get(
            reverse("accounts:credit_note", args=[self.customer.pk, self.credit.pk]),
            {"html": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "CREDIT NOTE")
        self.assertContains(resp, f"CN-{self.credit.pk}")
        self.assertContains(resp, "FRT2026000000090")
        self.assertContains(resp, "Defective goods")
        self.assertContains(resp, "441.50")
        # One of the printed documents' family, not the invoice's sheet.
        self.assertTemplateUsed(resp, "print/_document_header.html")

    def test_the_excel_states_the_same(self):
        from openpyxl import load_workbook
        resp = self.client.get(
            reverse("accounts:credit_note_excel", args=[self.customer.pk, self.credit.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("credit-note-", resp["Content-Disposition"])
        ws = load_workbook(BytesIO(resp.content)).active
        values = [c for row in ws.iter_rows(values_only=True) for c in row if c is not None]
        self.assertIn("CREDIT NOTE", values)
        self.assertIn("Invoice #: FRT2026000000090", values)
        self.assertIn(441.5, values)

    def test_a_row_that_is_not_one_has_no_credit_note(self):
        collection = self._movement("collection", "-100.00")
        resp = self.client.get(
            reverse("accounts:credit_note", args=[self.customer.pk, collection.pk]),
            {"html": "1"})
        self.assertEqual(resp.status_code, 404)

    def test_the_movement_page_offers_it(self):
        resp = self.client.get(
            reverse("accounts:movement_detail", args=[self.customer.pk, self.credit.pk]))
        self.assertContains(resp, reverse("accounts:credit_note",
                                          args=[self.customer.pk, self.credit.pk]))
        self.assertContains(resp, reverse("accounts:credit_note_excel",
                                          args=[self.customer.pk, self.credit.pk]))

    def test_the_account_page_offers_it(self):
        resp = self.client.get(reverse("accounts:detail", args=[self.customer.pk]))
        self.assertContains(resp, reverse("accounts:credit_note",
                                          args=[self.customer.pk, self.credit.pk]))
