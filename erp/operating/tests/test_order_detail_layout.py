"""Where things sit on the order page: Re-open & Fix in the header where
Edit is on an open order, and the order's files in the right sidebar's
Documents card.

Run with:
    scripts/test_local.sh operating.tests.test_order_detail_layout
"""
from unittest.mock import patch

from django.contrib.auth.models import User
from django.urls import reverse

from authentication.models import Permission
from operating.models import Order
from operating.tests.test_partial_shipment import PartialShipmentBase


@patch("operating.views.generate_machine_qr_for_order", lambda order: None)
class OrderDetailLayoutTest(PartialShipmentBase):
    def setUp(self):
        super().setUp()
        self.o = self.order(self.laleli)
        self.manager = User.objects.create_user("burak_layout", password="pw")
        self.manager.member.books.add(self.laleli)
        self.manager.member.permissions.add(Permission.objects.get_or_create(name="admin")[0])
        self.detail = reverse("operating:order_detail", args=[self.o.pk])

    def _page(self, user):
        self.client.force_login(user)
        html = self.client.get(self.detail).content.decode()
        head = html.split('class="od-head-r"', 1)[1].split("<!-- MAIN GRID -->", 1)[0]
        right = html.split('<div class="od-right">', 1)[1]
        return html, head, right

    def test_reopen_sits_in_the_header_of_a_completed_order(self):
        Order.objects.filter(pk=self.o.pk).update(status="shipped")
        html, head, _ = self._page(self.manager)
        self.assertIn('id="od-revert-btn"', head)
        self.assertEqual(html.count('id="od-revert-btn"'), 1)

    def test_an_open_order_has_no_reopen(self):
        html, _, _ = self._page(self.manager)
        self.assertNotIn('id="od-revert-btn"', html)

    def test_a_sales_rep_has_no_reopen(self):
        Order.objects.filter(pk=self.o.pk).update(status="shipped")
        rep = User.objects.create_user("rep_layout", password="pw")
        rep.member.books.add(self.laleli)
        rep.member.permissions.add(Permission.objects.get_or_create(name="sales_rep")[0])
        html, _, _ = self._page(rep)
        self.assertNotIn('id="od-revert-btn"', html)

    def test_the_orders_files_sit_in_the_right_sidebar_documents(self):
        html, _, right = self._page(self.manager)
        self.assertIn('id="od-files-card"', right)
        self.assertEqual(html.count('id="od-files-card"'), 1)
