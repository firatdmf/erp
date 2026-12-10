"""Move every roll the barcode list found in other warehouses into this one:
all or none, holds travel with their rolls."""
import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book, CurrencyCategory
from marketing.models import Product, ProductVariant
from operating.models import (Order, OrderItem, OrderStockReservation, Warehouse,
                              WarehouseProduct, WarehouseProductItem)


class RollsMoveHereTest(TestCase):
    def setUp(self):
        CurrencyCategory.objects.create(code="USD", name="US Dollar", symbol="$")
        book = Book.objects.create(name="Laleli Fabric")
        self.shop = Warehouse.objects.create(name="Shop", accounting_book=book)
        self.back = Warehouse.objects.create(name="Back store", accounting_book=book)
        self.depo = Warehouse.objects.create(name="Depo 2", accounting_book=book)
        self.ergene = Warehouse.objects.create(
            name="Ergene depo", accounting_book=Book.objects.create(name="Ergene Fabric"))
        self.a1 = self._roll(self.back, "PETEK.92-310", "BC-A1")
        self.a2 = self._roll(self.back, "PETEK.92-310", "BC-A2")
        self.b1 = self._roll(self.depo, "MT-3022.GOLD-320", "BC-B1")
        user = get_user_model().objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(user)
        self.url = reverse("operating:warehouse_rolls_move_here", args=[self.shop.pk])

    def _roll(self, wh, sku, barcode, status="in_stock"):
        wp = (WarehouseProduct.objects.filter(warehouse=wh, sku=sku).first()
              or WarehouseProduct.objects.create(warehouse=wh, name=sku, sku=sku, quantity=Decimal("0")))
        roll = WarehouseProductItem.objects.create(
            unit_cost_base=Decimal("1"), product=wp, quantity=Decimal("30"),
            quantity_remaining=Decimal("30"), barcode=barcode, status=status)
        return roll

    def _post(self, rolls):
        return self.client.post(self.url, json.dumps({"rolls": [r.pk for r in rolls]}),
                                content_type="application/json")

    def _where(self, *rolls):
        return [WarehouseProductItem.objects.get(pk=r.pk).product.warehouse_id for r in rolls]

    def test_every_roll_comes_here_with_its_hold(self):
        product = Product.objects.create(title="MT-3022", sku="MT-3022")
        variant = ProductVariant.objects.create(product=product, variant_sku="MT-3022.GOLD-320")
        order = Order.objects.create(order_number="ORD-1", status="packaging")
        item = OrderItem.objects.create(order=order, product=product, product_variant=variant,
                                        quantity=Decimal("30"), price=Decimal("4"))
        hold = OrderStockReservation.objects.create(
            order=order, order_item=item, stock_item=self.b1,
            warehouse_product=self.b1.product, quantity=Decimal("30"))

        r = self._post([self.a1, self.a2, self.b1])
        self.assertEqual(r.json(), {"success": True, "moved": 3})
        self.assertEqual(self._where(self.a1, self.a2, self.b1), [self.shop.pk] * 3)
        # Both PETEK rolls land on one product here, and the sources are emptied.
        petek = WarehouseProduct.objects.get(warehouse=self.shop, sku="PETEK.92-310")
        self.assertEqual(petek.quantity, Decimal("60"))
        self.assertEqual(WarehouseProduct.objects.get(warehouse=self.back, sku="PETEK.92-310").quantity, 0)
        hold.refresh_from_db()
        self.assertEqual(hold.warehouse_product.warehouse_id, self.shop.pk)

    def test_one_used_roll_moves_nothing(self):
        used = self._roll(self.back, "PETEK.92-310", "BC-USED", status="consumed")
        r = self._post([self.a1, used, self.b1])
        self.assertEqual(r.status_code, 400)
        self.assertIn("BC-USED", r.json()["error"])
        self.assertEqual(self._where(self.a1, used, self.b1),
                         [self.back.pk, self.back.pk, self.depo.pk])
        self.assertFalse(WarehouseProduct.objects.filter(warehouse=self.shop).exists())

    def test_another_books_roll_moves_nothing(self):
        theirs = self._roll(self.ergene, "PETEK.92-310", "BC-ERG")
        r = self._post([self.a1, theirs])
        self.assertEqual(r.status_code, 400)
        self.assertIn("BC-ERG", r.json()["error"])
        self.assertEqual(self._where(self.a1, theirs), [self.back.pk, self.ergene.pk])

    def test_a_roll_gone_meanwhile_moves_nothing(self):
        r = self.client.post(self.url, json.dumps({"rolls": [self.a1.pk, 999999]}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self._where(self.a1), [self.back.pk])

    def test_the_single_move_still_answers_as_before(self):
        url = reverse("operating:warehouse_roll_move_here", args=[self.shop.pk, self.a1.pk])
        d = self.client.post(url).json()
        self.assertTrue(d["success"])
        self.assertEqual(d["roll"]["barcode"], "BC-A1")
        theirs = self._roll(self.ergene, "PETEK.92-310", "BC-ERG")
        refused = self.client.post(reverse("operating:warehouse_roll_move_here",
                                           args=[self.shop.pk, theirs.pk]))
        self.assertEqual(refused.status_code, 400)
        self.assertTrue(refused.json()["cross_book"])
