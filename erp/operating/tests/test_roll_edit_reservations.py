# to run this test, use the command:
# python manage.py test operating.test_roll_edit_reservations

"""Correcting a roll's length carries the orders holding it along.

A reservation keeps its OWN snapshot of the meters held, so shortening
the roll underneath it used to leave the order quoting a figure the roll
could no longer honour — and the warehouse blocking those meters from
everybody else until the discrepancy surfaced at ship time."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from accounting.models import Book
from marketing.models import Product, ProductCategory, ProductVariant
from operating.models import (Order, OrderItem, OrderStockReservation, StockMovement,
                     Warehouse, WarehouseProduct, WarehouseProductItem)


class RollEditTrimsReservations(TestCase):
    @patch("marketing.utils.bunny_storage.upload_to_bunny")
    def setUp(self, mock_upload):
        mock_upload.return_value = "https://mock-cdn.net/qr.png"
        self.wh = Warehouse.objects.create(
            name="Laleli Fabrika",
            accounting_book=Book.objects.get_or_create(name="Laleli Fabric")[0])
        self.wp = WarehouseProduct.objects.create(
            warehouse=self.wh, name="Bergamo", sku="BRG-01",
            quantity=Decimal("19.50"))
        self.roll = WarehouseProductItem.objects.create(unit_cost_base=Decimal("1"),
            product=self.wp, quantity=Decimal("19.50"),
            quantity_remaining=Decimal("19.50"), barcode="2000039337908")

        self.user = User.objects.create_superuser("wh", "w@a.b", "pw")
        self.client.force_login(self.user)

    def _order(self, number, qty):
        product = Product.objects.create(
            title="Bergamo", sku=f"SKU-{number}", price=10,
            category=ProductCategory.objects.get_or_create(name="fabric")[0])
        order = Order.objects.create(order_number=number, status="pending")
        item = OrderItem.objects.create(
            order=order, product=product, quantity=qty, price=10,
            product_variant=ProductVariant.objects.create(
                product=product, variant_sku=f"SKU-{number}.1"))
        res = OrderStockReservation.objects.create(
            order=order, order_item=item, stock_item=self.roll,
            warehouse_product=self.wp, quantity=qty)
        return order, res

    def _edit(self, meters):
        return self.client.post(
            reverse("operating:warehouse_roll_edit",
                    kwargs={"warehouse_pk": self.wh.pk,
                            "product_pk": self.wp.pk,
                            "roll_pk": self.roll.pk}),
            {"barcode": self.roll.barcode, "quantity": str(meters)},
        )

    def test_shortening_the_roll_trims_the_hold(self):
        """The reported case: 19.50 m held, roll re-measured at 18.50."""
        order, res = self._order("DK0000297", Decimal("19.50"))

        resp = self._edit("18.50")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])

        res.refresh_from_db()
        self.assertEqual(res.quantity, Decimal("18.50"))
        # ...and the user is told, rather than finding out at ship time.
        self.assertEqual(len(body["reservations_trimmed"]), 1)
        self.assertEqual(body["reservations_trimmed"][0]["was"], 19.50)
        self.assertEqual(body["reservations_trimmed"][0]["now"], 18.50)

    def test_a_hold_that_still_fits_is_left_alone(self):
        order, res = self._order("DK0000298", Decimal("12.00"))

        body = self._edit("18.50").json()

        res.refresh_from_db()
        self.assertEqual(res.quantity, Decimal("12.00"))
        self.assertEqual(body["reservations_trimmed"], [])

    def test_a_longer_roll_does_not_grow_a_part_hold(self):
        """The order asked for a quantity, not for whatever the roll carries."""
        order, res = self._order("DK0000299", Decimal("12.00"))
        item = order.items.first()

        body = self._edit("25.00").json()

        res.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(res.quantity, Decimal("12.00"))
        self.assertEqual(item.quantity, Decimal("12.00"))
        self.assertEqual(body["reservations_grown"], [])

    def test_a_longer_roll_takes_the_order_holding_all_of_it_along(self):
        """Order #330: the roll was sold whole at 31 m, then re-measured at
        32. It ships whole, so the order is for 32."""
        order, res = self._order("DK0000330", Decimal("19.50"))
        item = order.items.first()

        body = self._edit("20.50").json()

        res.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(res.quantity, Decimal("20.50"))
        self.assertEqual(item.quantity, Decimal("20.50"))
        self.assertEqual(body["reservations_grown"][0]["was"], 19.50)
        self.assertEqual(body["reservations_grown"][0]["now"], 20.50)
        order.refresh_from_db()
        self.assertIn("Line quantity followed it up", order.internal_notes)
        self.assertTrue(StockMovement.objects.filter(
            stock_item=self.roll, reason__startswith="Reservation grown").exists())

    def test_a_longer_shared_roll_grows_nobody(self):
        """Two orders on one roll: neither of them is "the whole roll"."""
        first, res_first = self._order("DK0000331", Decimal("12.00"))
        second, res_second = self._order("DK0000332", Decimal("7.50"))

        self._edit("25.00")

        res_first.refresh_from_db()
        res_second.refresh_from_db()
        self.assertEqual(res_first.quantity, Decimal("12.00"))
        self.assertEqual(res_second.quantity, Decimal("7.50"))

    def test_a_longer_roll_leaves_a_hand_typed_line_alone(self):
        order, res = self._order("DK0000333", Decimal("19.50"))
        item = order.items.first()
        item.quantity = Decimal("25.00")          # typed, no longer its rolls
        item.save(update_fields=["quantity"])

        self._edit("20.50")

        res.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(res.quantity, Decimal("20.50"))
        self.assertEqual(item.quantity, Decimal("25.00"))

    def test_oldest_hold_keeps_its_claim(self):
        """Two orders on one roll: the shortfall lands on the later picker."""
        first, res_first = self._order("DK0000300", Decimal("12.00"))
        second, res_second = self._order("DK0000301", Decimal("7.50"))

        body = self._edit("15.00").json()

        res_first.refresh_from_db()
        res_second.refresh_from_db()
        self.assertEqual(res_first.quantity, Decimal("12.00"))
        self.assertEqual(res_second.quantity, Decimal("3.00"))
        self.assertEqual(len(body["reservations_trimmed"]), 1)

    def test_a_hold_left_with_nothing_is_released(self):
        """An empty reservation is a roll on a packing list carrying zero."""
        first, res_first = self._order("DK0000302", Decimal("15.00"))
        second, res_second = self._order("DK0000303", Decimal("4.50"))

        self._edit("15.00")

        res_first.refresh_from_db()
        self.assertEqual(res_first.quantity, Decimal("15.00"))
        self.assertFalse(
            OrderStockReservation.objects.filter(pk=res_second.pk).exists())

    def test_the_trim_leaves_a_trace_on_the_roll(self):
        """The order's figure changing on its own needs a visible cause."""
        order, res = self._order("DK0000304", Decimal("19.50"))

        self._edit("18.50")

        moves = StockMovement.objects.filter(
            stock_item=self.roll, movement_type="adjustment",
            reason__startswith="Reservation trimmed")
        self.assertEqual(moves.count(), 1)
        self.assertEqual(moves.first().quantity, Decimal("1.00"))

    def test_the_order_is_told_why_its_figure_moved(self):
        """The person who owns the order is not standing at the warehouse
        page where this happened."""
        order, res = self._order("DK0000305", Decimal("19.50"))
        self.assertFalse(order.internal_notes)

        self._edit("18.50")

        order.refresh_from_db()
        self.assertIn("2000039337908", order.internal_notes)
        self.assertIn("19.50", order.internal_notes)
        self.assertIn("18.50", order.internal_notes)
        # And what it did to the line's own quantity.
        self.assertIn("Line quantity followed it down", order.internal_notes)
        # The team's note, not the customer's: nothing lands on the printout.
        self.assertFalse(order.notes)

    def test_the_note_is_appended_not_overwritten(self):
        order, res = self._order("DK0000306", Decimal("19.50"))
        order.internal_notes = "Customer wants this before Friday."
        order.save(update_fields=["internal_notes"])

        self._edit("18.50")

        order.refresh_from_db()
        self.assertIn("Customer wants this before Friday.", order.internal_notes)
        self.assertIn("Stock correction", order.internal_notes)

    def test_the_note_reaches_the_change_history(self):
        """internal_notes is audit-tracked, so one write lands in both places."""
        from operating.models import OrderChange
        order, res = self._order("DK0000307", Decimal("19.50"))

        self._edit("18.50")

        self.assertTrue(OrderChange.objects.filter(
            order=order, field="internal_notes").exists())

    def test_a_hold_that_still_fits_writes_no_note(self):
        order, res = self._order("DK0000308", Decimal("12.00"))

        self._edit("18.50")

        order.refresh_from_db()
        self.assertFalse(order.internal_notes)

    def test_a_line_built_from_rolls_follows_them_down(self):
        """There is no quantity box on the order form — the figure IS the
        meters picked — so a shortened roll is arithmetic, not a decision."""
        order, res = self._order("DK0000309", Decimal("19.50"))
        item = order.items.first()

        self._edit("18.50")

        item.refresh_from_db()
        self.assertEqual(item.quantity, Decimal("18.50"))

    def test_a_hand_typed_line_is_left_alone(self):
        """The detail page's inline edit and untracked lines set quantity by
        hand; that figure means something no roll can tell us."""
        order, res = self._order("DK0000310", Decimal("19.50"))
        item = order.items.first()
        item.quantity = Decimal("25.00")          # typed, no longer its rolls
        item.save(update_fields=["quantity"])

        self._edit("18.50")

        item.refresh_from_db()
        self.assertEqual(item.quantity, Decimal("25.00"))
        order.refresh_from_db()
        self.assertIn("entered by hand", order.internal_notes)

    def test_outsourced_meters_survive_the_sync(self):
        """quantity = picked + outsourced; only the picked half moves."""
        order, res = self._order("DK0000311", Decimal("19.50"))
        item = order.items.first()
        item.outsourced_quantity = Decimal("5.00")
        item.quantity = Decimal("24.50")          # 19.50 picked + 5.00 outside
        item.save(update_fields=["quantity", "outsourced_quantity"])

        self._edit("18.50")

        item.refresh_from_db()
        self.assertEqual(item.quantity, Decimal("23.50"))

    def test_a_line_whose_rolls_covered_its_outsourced_meters_follows_them(self):
        """Order 503: 30 m outsourced, then a purchase for the line brought
        rolls in and held them, so the rolls are the whole line while the
        outsourced figure stayed behind. A roll re-measured longer takes the
        line along, as it does any line that is its rolls."""
        order, res = self._order("DK0000503", Decimal("19.50"))
        item = order.items.first()
        item.outsourced_quantity = Decimal("30.00")
        item.save(update_fields=["outsourced_quantity"])   # quantity = the rolls alone

        body = self._edit("20.50").json()

        item.refresh_from_db()
        self.assertEqual(item.quantity, Decimal("20.50"))
        grown = body["reservations_grown"][0]
        self.assertEqual((grown["line_was"], grown["line_now"]), (19.50, 20.50))
        order.refresh_from_db()
        self.assertIn("Line quantity followed it up to 20.50", order.internal_notes)

    def test_the_line_change_is_reported_back_for_the_confirmation(self):
        order, res = self._order("DK0000313", Decimal("19.50"))

        trimmed = self._edit("18.50").json()["reservations_trimmed"][0]

        self.assertEqual((trimmed["line_was"], trimmed["line_now"]), (19.50, 18.50))

    def test_the_line_never_goes_below_zero(self):
        order, res = self._order("DK0000312", Decimal("19.50"))
        item = order.items.first()

        self._edit("0.01")

        item.refresh_from_db()
        self.assertGreaterEqual(item.quantity, Decimal("0"))

    def test_shipped_meters_still_refuse_the_edit(self):
        """Unchanged: outgoing history is a fact, not a soft hold."""
        self.roll.quantity_remaining = Decimal("7.50")   # 12.00 already gone
        self.roll.save(update_fields=["quantity_remaining"])

        resp = self._edit("10.00")

        self.assertEqual(resp.status_code, 400)
        self.roll.refresh_from_db()
        self.assertEqual(self.roll.quantity, Decimal("19.50"))


class RollEditKeepsANote(RollEditTrimsReservations):
    """A stock item carries a note — that its cost is an estimate, say —
    and the product page shows it and lets it be changed."""

    def _post(self, **extra):
        data = {"barcode": self.roll.barcode, "quantity": "19.50"}
        data.update(extra)
        return self.client.post(
            reverse("operating:warehouse_roll_edit",
                    kwargs={"warehouse_pk": self.wh.pk, "product_pk": self.wp.pk,
                            "roll_pk": self.roll.pk}), data)

    def test_the_note_is_saved_and_shown(self):
        self._post(item_notes="Cost is an estimate, not a purchase price.")
        self.roll.refresh_from_db()
        self.assertEqual(self.roll.notes, "Cost is an estimate, not a purchase price.")
        page = self.client.get(reverse("operating:warehouse_product_detail",
                                       kwargs={"warehouse_pk": self.wh.pk,
                                               "product_pk": self.wp.pk}))
        self.assertContains(page, 'data-notes="Cost is an estimate, not a purchase price."')
        self.assertContains(page, 'id="reNotes"')
        # Information, shown at once: not a button, and not the browser's
        # own tooltip, which waits a second before it appears.
        self.assertContains(page, 'class="item-note"')
        self.assertContains(page, 'data-note="Cost is an estimate, not a purchase price."')
        self.assertNotContains(page, 'title="Cost is an estimate')

    def test_an_edit_that_sends_no_note_leaves_it_alone(self):
        WarehouseProductItem.objects.filter(pk=self.roll.pk).update(notes="keep me")
        self._post()
        self.roll.refresh_from_db()
        self.assertEqual(self.roll.notes, "keep me")

    def test_an_emptied_note_is_cleared(self):
        WarehouseProductItem.objects.filter(pk=self.roll.pk).update(notes="old")
        self._post(item_notes="")
        self.roll.refresh_from_db()
        self.assertIsNone(self.roll.notes)
