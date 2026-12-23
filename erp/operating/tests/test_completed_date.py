"""A book admin may correct the day an order was completed, and the sale and
the stock cut move to it with their ledger entries.

Run with:
    python manage.py test operating.tests.test_completed_date
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounting.models_accounts import CurrentAccountMovement
from accounting.models_ledger import JournalEntry
from accounting.services_ledger import balance_sheet
from authentication.models import Permission
from operating.models import (OrderChange, OrderStockReservation, StockMovement, Warehouse,
                              WarehouseProduct, WarehouseProductItem)
from operating.tests.test_order_sale_on_ship import SaleOnShipBase
from operating.tests.test_split_order_status import CDN, _ASplitOrder


def _admin(user):
    user.member.permissions.add(Permission.objects.get_or_create(name="admin")[0])


def _post(client, order, day, **headers):
    return client.post(reverse("operating:order_detail", kwargs={"pk": order.pk}), {
        "action": "update_status", "status": order.status, "carrier": "",
        "tracking_number": "TRK-7", "completed_date": str(day)},
        HTTP_ACCEPT="application/json", **headers)


class CompletedDate(SaleOnShipBase):

    @patch("marketing.utils.bunny_storage.upload_to_bunny", return_value="https://mock-cdn.net/qr.png")
    def setUp(self, _upload):
        super().setUp()
        self.today = timezone.localdate()
        self.earlier = self.today - timedelta(days=9)
        shelves = Warehouse.objects.create(name="Laleli", accounting_book=self.book)
        cloth = WarehouseProduct.objects.create(
            warehouse=shelves, name="Velvet Moss", sku="KZL000501.1",
            quantity=Decimal("50"), catalog_variant=self.variant)
        self.roll = WarehouseProductItem.objects.create(
            product=cloth, barcode="R-501", quantity=Decimal("50"),
            quantity_remaining=Decimal("50"), status="in_stock", unit_cost_base=Decimal("2"))
        self.sold = self.order()
        OrderStockReservation.objects.create(
            order=self.sold, order_item=self.sold.items.get(), stock_item=self.roll,
            warehouse_product=cloth, quantity=Decimal("40"))
        self.move(self.sold, "shipped")
        self.client.force_login(self.user)

    def entry_dates(self, source):
        return list(JournalEntry.objects.filter(
            source_type=ContentType.objects.get_for_model(source), source_id=source.pk)
            .values_list("date", flat=True))

    def cut(self):
        return StockMovement.objects.filter(order=self.sold, movement_type="out").latest("pk")

    def test_an_admin_moves_the_sale_and_the_stock_with_it(self):
        _admin(self.user)
        resp = _post(self.client, self.sold, self.earlier)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["completed_date"], self.earlier.isoformat())
        self.sold.refresh_from_db()
        self.assertEqual(timezone.localdate(self.sold.shipped_at), self.earlier)
        self.assertEqual(self.sold.tracking_number, "TRK-7")
        sale = self.rows("order_sale").get()
        self.assertEqual((sale.date, sale.amount), (self.earlier, Decimal("130.00")))
        self.assertEqual(self.entry_dates(sale), [self.earlier])
        self.assertEqual(timezone.localdate(self.cut().created_at), self.earlier)
        self.assertEqual(self.entry_dates(self.cut()), [self.earlier])
        self.assertEqual(self.balance(), Decimal("130.00"))
        self.assertTrue(balance_sheet(self.book)["balanced"])
        change = OrderChange.objects.get(order=self.sold, field="completed_date")
        self.assertEqual((change.old_value, change.new_value),
                         (self.today.isoformat(), self.earlier.isoformat()))

    def test_anyone_else_is_refused_and_not_shown_the_field(self):
        page = self.client.get(reverse("operating:order_detail", kwargs={"pk": self.sold.pk}))
        self.assertNotContains(page, 'type="date" name="completed_date"')
        self.assertEqual(_post(self.client, self.sold, self.earlier).status_code, 400)
        self.sold.refresh_from_db()
        self.assertEqual(timezone.localdate(self.sold.shipped_at), self.today)
        self.assertIsNone(self.sold.tracking_number)       # refused whole
        self.assertEqual(self.rows("order_sale").get().date, self.today)

    def test_an_admin_is_shown_the_field(self):
        _admin(self.user)
        page = self.client.get(reverse("operating:order_detail", kwargs={"pk": self.sold.pk}))
        self.assertContains(page, f'name="completed_date" value="{self.today.isoformat()}"')

    def test_a_day_to_come_or_no_day_is_refused(self):
        _admin(self.user)
        for day in (self.today + timedelta(days=1), "", "2026-02-31"):
            self.assertEqual(_post(self.client, self.sold, day).status_code, 400, day)

    def test_the_same_day_changes_nothing(self):
        _admin(self.user)
        self.assertEqual(_post(self.client, self.sold, self.today).status_code, 200)
        self.assertFalse(OrderChange.objects.filter(field="completed_date").exists())

    def test_not_before_a_sale_that_was_taken_back(self):
        _admin(self.user)
        CurrentAccountMovement.objects.update(date=self.earlier)
        self.move(self.sold, "packaging")                  # a return dated today
        self.move(self.sold, "shipped")
        self.assertEqual(
            _post(self.client, self.sold, self.today - timedelta(days=2)).status_code, 400)

    def test_only_the_cut_that_stands_moves(self):
        _admin(self.user)
        first = self.cut()
        self.move(self.sold, "packaging")                  # undone the same day
        self.move(self.sold, "shipped")
        self.assertEqual(_post(self.client, self.sold, self.earlier).status_code, 200)
        self.assertEqual(self.entry_dates(first), [self.today])
        self.assertEqual(self.entry_dates(self.cut()), [self.earlier])


@patch("marketing.utils.bunny_storage.upload_to_bunny", return_value=CDN)
class CompletedDateOfASplitOrder(_ASplitOrder, TestCase):

    def test_both_halves_move(self, upload):
        _admin(self.user)
        self._move(self.laleli_half, "shipped")
        self.laleli_half.refresh_from_db()
        day = timezone.localdate() - timedelta(days=4)
        self.assertEqual(_post(self.client, self.laleli_half, day).status_code, 200)
        self.ergene_half.refresh_from_db()
        self.assertEqual(timezone.localdate(self.ergene_half.shipped_at), day)
        self.assertEqual(set(CurrentAccountMovement.objects.filter(
            movement_type="order_sale").values_list("date", flat=True)), {day})
        self.assertEqual(CurrentAccountMovement.objects.filter(movement_type="order_sale").count(), 2)
