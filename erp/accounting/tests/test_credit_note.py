"""A credit note is the printout of a credit that takes back a sale.

Like an invoice it stores nothing: it is built from the account movement
every time — a discount given to a customer, or a sales return. Numbered
after the order it is against, CRN-2026-000005 (-2, -3 for later credits on
the same order), or CRN-<movement id> when it is against no order. Its
description is the reason; it states the order and, from its reference, the
invoice it is against — both when both are there.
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
from operating.models import Order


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
        self.assertEqual(doc.number, f"CRN-{self.credit.pk}")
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
        self.assertContains(resp, f"CRN-{self.credit.pk}")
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


class NumberedAfterItsOrder(CreditNoteBase):

    def setUp(self):
        super().setUp()
        self.order = Order.objects.create(order_number="ORD-2026-000005",
                                          current_account=self.customer, status="pending")

    def test_a_credit_against_an_order_takes_its_number(self):
        self.credit.order = self.order
        self.credit.save()
        self.assertEqual(build_credit_note_doc(self.credit).number, "CRN-2026-000005")

    def test_it_states_the_order_and_the_invoice(self):
        self.credit.order = self.order
        self.credit.save()
        resp = self.client.get(
            reverse("accounts:credit_note", args=[self.customer.pk, self.credit.pk]),
            {"html": "1"})
        self.assertContains(resp, "Against Order")
        self.assertContains(resp, "ORD-2026-000005")
        self.assertContains(resp, "Reference")
        self.assertContains(resp, "FRT2026000000090")

    def test_a_later_credit_on_the_same_order_counts_on(self):
        self.credit.order = self.order
        self.credit.save()
        second = self._movement("discount", "-20.00", order=self.order)
        self.assertEqual(build_credit_note_doc(second).number, "CRN-2026-000005-2")
        # The first keeps its number once there is a second.
        self.assertEqual(build_credit_note_doc(self.credit).number, "CRN-2026-000005")

    def test_a_sales_return_is_numbered_after_the_order_that_posted_it(self):
        from django.contrib.contenttypes.models import ContentType
        ret = self._movement("return_sale", "-100.00",
                             source_type=ContentType.objects.get_for_model(Order),
                             source_id=self.order.pk)
        doc = build_credit_note_doc(ret)
        self.assertEqual(doc.number, "CRN-2026-000005")
        self.assertEqual(doc.against_order, "ORD-2026-000005")
        # No reference typed: no invoice line.
        self.assertEqual(doc.against, "")


class TheFormNamesTheOrder(CreditNoteBase):

    def setUp(self):
        super().setUp()
        self.order = Order.objects.create(order_number="ORD-2026-000005",
                                          current_account=self.customer, status="pending")

    def _post(self, direction, order):
        self.client.post(reverse("accounts:movement_create", args=[self.customer.pk]), {
            "date": "2026-12-08", "movement_type": "discount", "currency": self.eur.pk,
            "direction": direction, "amount": "60.00", "order": order.pk,
        })
        return self.customer.movements.latest("pk")

    def test_a_credited_discount_keeps_its_order(self):
        mv = self._post("credit", self.order)
        self.assertEqual(mv.order, self.order)
        self.assertEqual(build_credit_note_doc(mv).number, "CRN-2026-000005")

    def test_a_row_that_is_no_credit_note_keeps_none(self):
        self.assertIsNone(self._post("debit", self.order).order)

    def test_another_accounts_order_is_not_taken(self):
        other = CurrentAccount.objects.create(
            book=self.book, code="C-602", name="Someone Else", type="customer",
            default_currency=self.eur)
        foreign = Order.objects.create(order_number="ORD-2026-000006",
                                       current_account=other, status="pending")
        self.assertIsNone(self._post("credit", foreign).order)

    def test_the_form_lists_the_accounts_orders(self):
        resp = self.client.get(reverse("accounts:movement_create", args=[self.customer.pk]))
        self.assertContains(resp, "ORD-2026-000005")

    def test_the_form_leaves_out_cancelled_orders(self):
        Order.objects.create(order_number="ORD-2026-000007",
                             current_account=self.customer, status="cancelled")
        resp = self.client.get(reverse("accounts:movement_create", args=[self.customer.pk]))
        self.assertContains(resp, "ORD-2026-000005")
        self.assertNotContains(resp, "ORD-2026-000007")

    def test_a_row_against_a_cancelled_order_still_shows_it(self):
        self.order.status = "cancelled"
        self.order.save()
        self.credit.order = self.order
        self.credit.save()
        resp = self.client.get(reverse("accounts:movement_edit",
                                       args=[self.customer.pk, self.credit.pk]))
        self.assertContains(resp, "ORD-2026-000005")

    def test_each_order_says_where_it_stands_and_what_it_came_to(self):
        resp = self.client.get(reverse("accounts:movement_create", args=[self.customer.pk]))
        self.assertContains(resp, "Pending")
        self.assertContains(resp, "No products")
