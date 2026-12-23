"""A sales rep proposes completing an order; a book admin approves or
rejects it (operating.completion_proposal).

Run with:
    scripts/test_local.sh operating.tests.test_completion_proposal
"""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from authentication.models import Permission
from erp.roles import may_write
from notifications.models import Notification
from operating import completion_proposal
from operating.models import Order, OrderCargoReceipt, OrderCompletionProposal
from operating.tests.test_partial_shipment import PartialShipmentBase
from operating.views_warehouse import apply_order_status_change


def _pdf(name="kargo-fisi.pdf"):
    return SimpleUploadedFile(name, b"%PDF-1.4 receipt", content_type="application/pdf")


@patch("operating.views.generate_machine_qr_for_order", lambda order: None)
class CompletionProposalTest(PartialShipmentBase):
    def setUp(self):
        super().setUp()
        self.o = self.order(self.laleli)
        self.p1, self.p2 = self.pack(self.o, 1), self.pack(self.o, 2)
        self.a = self.line(self.o, "A.1", ["30"], packs=[self.p1])
        self.b = self.line(self.o, "B.1", ["10"], packs=[self.p2])

        self.rep = User.objects.create_user("ruzana_cp", password="pw")
        self.rep.member.books.add(self.laleli)
        self.rep.member.permissions.add(Permission.objects.get_or_create(name="sales_rep")[0])
        admin = Permission.objects.get_or_create(name="admin")[0]
        self.manager = User.objects.create_user("burak_cp", password="pw")
        self.manager.member.books.add(self.laleli)
        self.manager.member.permissions.add(admin)
        # An admin of another book only: neither told nor able to decide.
        self.outsider = User.objects.create_user("mirzael_cp", password="pw")
        self.outsider.member.books.add(self.ergene)
        self.outsider.member.permissions.add(admin)
        self.detail = reverse("operating:order_detail", args=[self.o.pk])

    def _propose(self, **data):
        self.client.force_login(self.rep)
        post = {"status": "shipped", "carrier": "", "tracking_number": ""}
        post.update(data)
        return self.client.post(reverse("operating:order_propose_completion", args=[self.o.pk]),
                                post)

    def _decide(self, user, decision, note=""):
        self.client.force_login(user)
        proposal = OrderCompletionProposal.objects.get(order=self.o, status="pending")
        return self.client.post(
            reverse("operating:order_completion_proposal_decide", args=[proposal.pk]),
            {"decision": decision, "note": note})

    def _status(self):
        self.o.refresh_from_db()
        return self.o.status

    # ── Proposing ───────────────────────────────────────────────────
    def test_the_rep_proposes_and_nothing_moves(self):
        r = self._propose(tracking_number="KRG-1", cargo_receipts=[_pdf()])
        self.assertRedirects(r, self.detail, fetch_redirect_response=False)
        self.assertEqual(self._status(), "pending")
        self.assertIsNone(self.o.shipped_at)
        self.assertIsNone(self.o.tracking_number)
        proposal = OrderCompletionProposal.objects.get()
        self.assertEqual((proposal.kind, proposal.status, proposal.proposed_by),
                         ("complete", "pending", self.rep))
        self.assertEqual(proposal.tracking_number, "KRG-1")
        # The receipt is on the order already.
        [receipt] = OrderCargoReceipt.objects.filter(order=self.o)
        self.assertEqual(proposal.receipt_ids, [receipt.pk])

    def test_the_book_admins_are_told_and_only_they(self):
        self._propose()
        told = set(Notification.objects.filter(notification_type="order_completion_proposal")
                   .values_list("recipient__user__username", flat=True))
        self.assertEqual(told, {"burak_cp"})

    def test_the_rep_still_cannot_complete_directly(self):
        self.client.force_login(self.rep)
        r = self.client.post(self.detail, {"action": "update_status", "status": "shipped"})
        self.assertEqual(r.status_code, 403)
        ok, code = apply_order_status_change(self.o, "shipped", user=self.rep)
        self.assertEqual((ok, code), (False, "forbidden_sales_rep"))
        self.assertEqual(self._status(), "pending")

    def test_only_completing_is_proposed(self):
        self._propose(status="cancelled")
        self.assertFalse(OrderCompletionProposal.objects.exists())

    def test_someone_who_completes_directly_does_not_propose(self):
        self.client.force_login(self.manager)
        r = self.client.post(reverse("operating:order_propose_completion", args=[self.o.pk]),
                             {"status": "shipped"})
        self.assertEqual(r.status_code, 404)

    def test_one_proposal_at_a_time(self):
        self._propose()
        self._propose()
        self.assertEqual(OrderCompletionProposal.objects.count(), 1)

    def test_the_routes_are_open_to_the_rep(self):
        self.assertTrue(may_write(f"/operating/orders/{self.o.pk}/propose-completion/"))
        self.assertTrue(may_write(f"/operating/orders/{self.o.pk}/ship-part/"))
        self.assertFalse(may_write(self.detail))

    # ── Frozen while it waits ───────────────────────────────────────
    def test_the_order_is_frozen_while_it_waits(self):
        self._propose()
        ok, code = apply_order_status_change(self.o, "shipped", user=self.manager)
        self.assertEqual((ok, code), (False, "completion_pending"))
        self.client.force_login(self.manager)
        r = self.client.post(self.detail, {"action": "update_item", "item_id": self.a.pk,
                                           "quantity": "10", "price": "5"},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self._status(), "pending")

    def test_the_page_shows_it_to_both(self):
        self._propose(tracking_number="KRG-1")
        self.client.force_login(self.manager)
        r = self.client.get(self.detail)
        self.assertContains(r, 'value="approve"')
        self.assertContains(r, "KRG-1")
        self.client.force_login(self.rep)
        r = self.client.get(self.detail)
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, 'value="approve"')

    def test_the_cargo_card_shows_what_was_proposed(self):
        from operating.models import Carrier
        carrier = Carrier.objects.create(code="yurtici_cp", name="Yurtiçi Kargo CP")
        self._propose(carrier=carrier.code, tracking_number="KRG-9")
        for user in (self.rep, self.manager):
            self.client.force_login(user)
            r = self.client.get(self.detail)
            self.assertContains(r, 'value="KRG-9"')
            # The picker shows it chosen, as a chip.
            self.assertContains(r, '<option value="yurtici_cp" selected>')
            self.assertContains(r, "<span>Yurtiçi Kargo CP</span>")
        # Only shown: the order keeps none of it until approved.
        self.o.refresh_from_db()
        self.assertIsNone(self.o.carrier)
        self.assertIsNone(self.o.tracking_number)

    # ── Deciding ────────────────────────────────────────────────────
    def test_approving_completes_it_in_the_admins_name(self):
        self._propose(tracking_number="KRG-1", cargo_receipts=[_pdf()])
        r = self._decide(self.manager, "approve")
        self.assertRedirects(r, self.detail, fetch_redirect_response=False)
        self.assertEqual(self._status(), "shipped")
        self.assertEqual(self.o.tracking_number, "KRG-1")
        proposal = OrderCompletionProposal.objects.get()
        self.assertEqual((proposal.status, proposal.decided_by), ("approved", self.manager))
        self.assertEqual(OrderCargoReceipt.objects.filter(order=self.o).count(), 1)
        told = Notification.objects.filter(notification_type="order_completion_proposal",
                                           recipient__user=self.rep)
        self.assertTrue(told.exists())

    def test_only_an_admin_of_the_orders_book_decides(self):
        self._propose()
        for user in (self.outsider, self.user, self.rep):
            self._decide(user, "approve")
        self.assertEqual(self._status(), "pending")
        self.assertEqual(OrderCompletionProposal.objects.get().status, "pending")

    def test_rejecting_opens_it_again_and_keeps_the_receipts(self):
        self._propose(cargo_receipts=[_pdf()])
        self._decide(self.manager, "reject", note="Wrong tracking number")
        self.assertEqual(self._status(), "pending")
        proposal = OrderCompletionProposal.objects.get()
        self.assertEqual((proposal.status, proposal.decision_note),
                         ("rejected", "Wrong tracking number"))
        self.assertEqual(OrderCargoReceipt.objects.filter(order=self.o).count(), 1)
        # Open again: the rep can propose anew, the admin can complete.
        self._propose()
        self.assertEqual(OrderCompletionProposal.objects.filter(status="pending").count(), 1)

    def test_a_retail_order_goes_without_cargo(self):
        Order.objects.filter(pk=self.o.pk).update(is_retail_order=True)
        self._propose(skip_cargo="1", tracking_number="ignored")
        proposal = OrderCompletionProposal.objects.get()
        self.assertTrue(proposal.without_cargo)
        self.assertEqual(proposal.tracking_number, "")
        self._decide(self.manager, "approve")
        self.assertEqual(self._status(), "shipped")

    def test_without_cargo_is_for_retail_only(self):
        self._propose(skip_cargo="1")
        self.assertFalse(OrderCompletionProposal.objects.get().without_cargo)

    # ── Withdrawing to correct it ───────────────────────────────────
    def _withdraw(self, user):
        self.client.force_login(user)
        proposal = OrderCompletionProposal.objects.get(order=self.o, status="pending")
        return self.client.post(
            reverse("operating:order_completion_proposal_withdraw", args=[proposal.pk]))

    def test_the_rep_withdraws_and_sends_it_again(self):
        self._propose(tracking_number="WRONG-1", cargo_receipts=[_pdf()])
        r = self._withdraw(self.rep)
        self.assertRedirects(r, self.detail, fetch_redirect_response=False)
        self.assertEqual(OrderCompletionProposal.objects.get().status, "withdrawn")
        self.assertEqual(self._status(), "pending")
        # Open again: the order can be changed and the receipt stays.
        self.assertIsNone(completion_proposal.pending_proposal(self.o))
        self.assertEqual(OrderCargoReceipt.objects.filter(order=self.o).count(), 1)
        # The cargo card offers what she sent, to correct.
        r = self.client.get(self.detail)
        self.assertContains(r, 'value="WRONG-1"')
        self.assertNotContains(r, "Withdraw to correct")
        self._propose(tracking_number="RIGHT-1")
        proposal = OrderCompletionProposal.objects.get(status="pending")
        self.assertEqual(proposal.tracking_number, "RIGHT-1")
        self._decide(self.manager, "approve")
        self.assertEqual((self._status(), self.o.tracking_number), ("shipped", "RIGHT-1"))

    def test_only_whoever_sent_it_withdraws_it(self):
        self._propose()
        other_rep = User.objects.create_user("rep2_cp", password="pw")
        other_rep.member.books.add(self.laleli)
        other_rep.member.permissions.add(Permission.objects.get(name="sales_rep"))
        for user in (self.manager, other_rep):
            self._withdraw(user)
        self.assertEqual(OrderCompletionProposal.objects.get().status, "pending")

    def test_the_proposer_sees_withdraw_and_the_admins_are_told(self):
        self._propose()
        self.client.force_login(self.rep)
        r = self.client.get(self.detail)
        self.assertContains(r, "Withdraw to correct")
        # In the status card's buttons, posting its own form outside the status form.
        self.assertContains(r, 'form="od-withdraw-form"')
        self.assertContains(r, 'id="od-withdraw-form"')
        self.assertNotContains(r, 'id="od-decide-form"')
        self.client.force_login(self.manager)
        r = self.client.get(self.detail)
        self.assertNotContains(r, "Withdraw to correct")
        # The admin's Approve / Reject sit in the status card too, posting their own form.
        self.assertContains(r, 'id="od-decide-form"')
        self.assertContains(r, 'form="od-decide-form" name="decision" value="approve"')
        self._withdraw(self.rep)
        told = Notification.objects.filter(recipient__user=self.manager,
                                           title__startswith="Withdrawn")
        self.assertTrue(told.exists())

    def test_a_decided_proposal_cannot_be_withdrawn(self):
        self._propose()
        proposal = OrderCompletionProposal.objects.get()
        self._decide(self.manager, "approve")
        self.client.force_login(self.rep)
        self.client.post(reverse("operating:order_completion_proposal_withdraw",
                                 args=[proposal.pk]))
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, "approved")
        self.assertEqual(self._status(), "shipped")

    # ── The rep's own receipts ──────────────────────────────────────
    def _remove(self, receipt):
        self.client.force_login(self.rep)
        return self.client.post(
            reverse("operating:order_propose_completion", args=[self.o.pk]),
            {"action": "delete_cargo_receipt", "receipt_id": receipt.pk},
            HTTP_ACCEPT="application/json")

    def test_the_rep_removes_her_own_receipt_once_withdrawn(self):
        self._propose(cargo_receipts=[_pdf()])
        receipt = OrderCargoReceipt.objects.get()
        # Not while it waits.
        self.assertEqual(self._remove(receipt).status_code, 403)
        self._withdraw(self.rep)
        r = self._remove(receipt)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        self.assertFalse(OrderCargoReceipt.objects.exists())

    def test_the_rep_cannot_remove_someone_elses_receipt(self):
        theirs = OrderCargoReceipt.objects.create(order=self.o, file_url="https://cdn.test/r.pdf",
                                                  created_by=self.manager)
        self.assertEqual(self._remove(theirs).status_code, 403)
        self.assertTrue(OrderCargoReceipt.objects.filter(pk=theirs.pk).exists())

    def test_the_rep_sees_a_remove_button_only_on_her_own(self):
        mine = OrderCargoReceipt.objects.create(order=self.o, file_url="https://cdn.test/m.pdf",
                                                created_by=self.rep)
        theirs = OrderCargoReceipt.objects.create(order=self.o, file_url="https://cdn.test/t.pdf",
                                                  created_by=self.manager)
        self.client.force_login(self.rep)
        r = self.client.get(self.detail)
        self.assertContains(r, f'data-receipt-id="{mine.pk}"')
        self.assertNotContains(r, f'data-receipt-id="{theirs.pk}"')

    # ── Ship part ───────────────────────────────────────────────────
    def _ship_part(self, packs, **data):
        self.client.force_login(self.rep)
        post = {"pack": [p.pk for p in packs], "tracking_number": "KRG-2"}
        post.update(data)
        return self.client.post(reverse("operating:order_ship_part", args=[self.o.pk]), post)

    def test_the_rep_sees_the_ship_part_page(self):
        self.client.force_login(self.rep)
        r = self.client.get(reverse("operating:order_ship_part", args=[self.o.pk]))
        self.assertContains(r, "Send for approval")

    def test_a_proposed_partial_shipment_splits_nothing_until_approved(self):
        r = self._ship_part([self.p1], cargo_receipts=[_pdf()])
        self.assertRedirects(r, self.detail, fetch_redirect_response=False)
        self.assertEqual(self._status(), "pending")
        self.assertFalse(Order.objects.filter(continued_from=self.o).exists())
        self.b.refresh_from_db()
        self.assertEqual(self.b.order_id, self.o.pk)
        proposal = OrderCompletionProposal.objects.get()
        self.assertEqual((proposal.kind, proposal.packs), ("ship_part", [self.p1.pk]))

        self._decide(self.manager, "approve")
        self.assertEqual(self._status(), "shipped")
        self.assertEqual(self.o.tracking_number, "KRG-2")
        [follow_up] = Order.objects.filter(continued_from=self.o)
        self.assertEqual(follow_up.status, "pending")
        self.b.refresh_from_db()
        self.assertEqual(self.b.order_id, follow_up.pk)
        self.a.refresh_from_db()
        self.assertEqual((self.a.order_id, self.a.quantity), (self.o.pk, Decimal("30")))
        self.assertEqual(OrderCargoReceipt.objects.filter(order=self.o).count(), 1)

    def test_a_wrong_partial_shipment_is_refused_when_proposed(self):
        self._ship_part([self.p1], **{f"ship_{self.a.pk}": "5"})
        self.assertFalse(OrderCompletionProposal.objects.exists())
        self.assertFalse(Order.objects.filter(continued_from=self.o).exists())
        self.a.refresh_from_db()
        self.assertEqual(self.a.quantity, Decimal("30"))

    def test_a_rejected_partial_shipment_leaves_the_order_whole(self):
        self._ship_part([self.p1])
        self._decide(self.manager, "reject")
        self.assertEqual(self._status(), "pending")
        self.assertFalse(Order.objects.filter(continued_from=self.o).exists())
