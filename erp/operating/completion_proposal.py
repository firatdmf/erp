"""A sales rep's Complete order or Ship part waits for a book admin.

Completing an order cuts its stock, posts its sale and tells the customer
(views_warehouse.apply_order_status_change), which a sales rep may not do.
She proposes it instead: the cargo info she typed is kept on the proposal
and the receipts she attached are stored on the order at once — nothing
else moves. A partial shipment is proposed the same way, and the order is
not split until it is approved.

A book admin (cancel_approval.is_book_admin: Manage their books, in every
book the order is in) approves it — the completion, and the split, are
then made in the admin's name — or rejects it, and the order is open
again with the receipts kept. Until then the order stands frozen, as for
a cancel request.
"""
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from .cancel_approval import ApprovalError, _user, is_book_admin, pending_request
from .models import OrderChange, OrderCompletionProposal
from .split_orders import split_halves

SHIPPED_CLASS = {"shipped", "in_transit", "out_for_delivery", "delivered"}


def may_propose(actor):
    """Whoever may not complete an order directly: a sales rep."""
    from erp.roles import is_sales_rep
    return is_sales_rep(actor)


def pending_proposal(order):
    """The open proposal on this order or on another half of it, or None."""
    return (OrderCompletionProposal.objects
            .filter(order__in=[half.pk for half in split_halves(order)], status="pending")
            .select_related("proposed_by").first())


def refusal_message(order, code):
    """What a person is told when completing was refused, by the code
    apply_order_status_change gave."""
    from . import views_warehouse as vw
    if code == "insufficient_reservation":
        return vw.reservation_shortfall_message(order)
    known = {
        "order_cancelled_terminal": _("A cancelled order can't be re-opened. Create a new order if needed."),
        "goods_not_received": vw.GOODS_NOT_RECEIVED_MSG,
        "needs_all_books": vw.SPLIT_NEEDS_ALL_BOOKS_MSG,
        "cancel_pending": vw.CANCEL_PENDING_MSG,
        "completion_pending": vw.COMPLETION_PENDING_MSG,
    }
    if code in known:
        return str(known[code])
    return _("The order could not be updated: %(error)s") % {
        "error": (code or "").replace("error:", "")}


def _refusal(order):
    """Why the order can't be proposed for completion now, or None."""
    from .views_warehouse import _status_change_refusal
    if order.status in SHIPPED_CLASS:
        return _("This order is already completed.")
    if pending_request(order) is not None:
        return refusal_message(order, "cancel_pending")
    if pending_proposal(order) is not None:
        return refusal_message(order, "completion_pending")
    for half in split_halves(order):
        if half.status == "cancelled" and half.pk != order.pk:
            continue    # the half left behind; the rest complete without it
        code = _status_change_refusal(half, "shipped")
        if code:
            return refusal_message(order, code)
    return None


def _try_split(order, packs, quantities, move_adjustments, user):
    """Run the split the proposal would make, and take it back: a wrong
    quantity is said now, not when the admin approves."""
    from .partial_shipment import split_off

    class _Undo(Exception):
        pass

    try:
        with transaction.atomic():
            split_off(order, packs, _line_quantities(quantities), move_adjustments, user=user)
            raise _Undo
    except _Undo:
        pass


def propose(order, actor, *, kind="complete", carrier="", tracking="", without_cargo=False,
            files=(), packs=(), quantities=None, move_adjustments=()):
    """Propose completing `order` (kind "complete") or shipping the ticked
    packages of it (kind "ship_part"). Returns (proposal, names of the
    files that were not attached). Raises ApprovalError, storing nothing."""
    from .partial_shipment import PartialShipError
    from .views import discard_cargo_receipts, save_cargo_receipts

    user = _user(actor)
    reason = _refusal(order)
    if reason:
        raise ApprovalError(reason)
    if without_cargo and not order.is_retail_order:
        without_cargo = False      # only a retail order goes out without a carrier
    packs = [int(p) for p in packs]
    quantities = {str(k): str(v) for k, v in (quantities or {}).items()}
    move_adjustments = [int(a) for a in move_adjustments]
    if kind == "ship_part":
        try:
            _try_split(order, packs, quantities, move_adjustments, user)
        except PartialShipError as exc:
            raise ApprovalError(str(exc))

    receipts, rejected = save_cargo_receipts(order, list(files), user) if files else ([], [])
    try:
        with transaction.atomic():
            if pending_proposal(order) is not None:
                raise ApprovalError(refusal_message(order, "completion_pending"))
            proposal = OrderCompletionProposal.objects.create(
                order=order, kind=kind,
                carrier="" if without_cargo else (carrier or "").strip(),
                tracking_number="" if without_cargo else (tracking or "").strip(),
                without_cargo=without_cargo, packs=packs, quantities=quantities,
                move_adjustments=move_adjustments, receipt_ids=[r.pk for r in receipts],
                proposed_by=user)
            _log(order, proposal.get_kind_display(), user)
    except Exception:
        discard_cargo_receipts(receipts)
        raise
    who = (user.get_full_name() or user.username) if user else _("Someone")
    _notify(_approvers(order), order,
            _("Approval needed: %(action)s %(order)s")
            % {"action": proposal.get_kind_display().lower(), "order": _label(order)},
            _("Proposed by %(who)s.") % {"who": who})
    return proposal, rejected


def approve(proposal, actor):
    """Make the completion the proposal asked for, in the approver's name.
    Returns the order that completed. Raises ApprovalError, changing
    nothing, when it can't be made."""
    from .views_warehouse import apply_order_status_change

    user = _user(actor)
    order = proposal.order
    if proposal.status != "pending":
        raise ApprovalError(_("This request has already been decided."))
    if not is_book_admin(user, order):
        raise ApprovalError(_("Only an admin of this order's book can decide this."))

    class _Refused(Exception):
        pass

    follow_ups = []
    try:
        with transaction.atomic():
            proposal.status = "approved"
            proposal.decided_by = user
            proposal.decided_at = timezone.now()
            proposal.save(update_fields=["status", "decided_by", "decided_at"])
            kept = order
            if proposal.kind == "ship_part":
                from .models import Order, OrderCargoReceipt
                from .partial_shipment import PartialShipError, split_off
                try:
                    follow_ups = split_off(order, proposal.packs,
                                           _line_quantities(proposal.quantities),
                                           proposal.move_adjustments, user=user)
                except PartialShipError as exc:
                    raise ApprovalError(str(exc))
                kept = Order.objects.get(pk=order.pk)
                if kept in follow_ups:
                    # This half waits with the rest; the one that ships is
                    # the order it continues, and the receipts go with it.
                    kept = kept.continued_from
                    OrderCargoReceipt.objects.filter(
                        pk__in=proposal.receipt_ids).update(order=kept)
            _log(order, _("Approved"), user)
            ok, code = apply_order_status_change(
                kept, "shipped",
                carrier=None if proposal.without_cargo else proposal.carrier,
                tracking=None if proposal.without_cargo else proposal.tracking_number,
                user=user, require_cargo_for_ship=not proposal.without_cargo)
            if not ok:
                raise _Refused(code)
    except _Refused as refused:
        proposal.refresh_from_db()
        order.refresh_from_db()
        raise ApprovalError(refusal_message(order, refused.args[0]))
    except ApprovalError:
        proposal.refresh_from_db()
        raise
    proposal.follow_ups = follow_ups
    _tell_proposer(proposal, kept, _("Approved"))
    return kept


def reject(proposal, actor, note=""):
    """Turn the proposal down: the order is open again, the receipts
    sent with it stay on it."""
    user = _user(actor)
    order = proposal.order
    if proposal.status != "pending":
        raise ApprovalError(_("This request has already been decided."))
    if not is_book_admin(user, order):
        raise ApprovalError(_("Only an admin of this order's book can decide this."))
    proposal.status = "rejected"
    proposal.decided_by = user
    proposal.decided_at = timezone.now()
    proposal.decision_note = (note or "").strip()
    proposal.save(update_fields=["status", "decided_by", "decided_at", "decision_note"])
    _log(order, "%s — %s" % (_("Rejected"), proposal.decision_note)
         if proposal.decision_note else _("Rejected"), user)
    _tell_proposer(proposal, order, _("Rejected"))
    return proposal


def withdraw(proposal, actor):
    """Take a proposal back, to correct the order and send it again. Only
    whoever proposed it; the order is open again, its receipts kept."""
    user = _user(actor)
    order = proposal.order
    if proposal.status != "pending":
        raise ApprovalError(_("This request has already been decided."))
    if user is None or proposal.proposed_by_id != user.pk:
        raise ApprovalError(_("Only whoever sent it can withdraw it."))
    proposal.status = "withdrawn"
    proposal.decided_by = user
    proposal.decided_at = timezone.now()
    proposal.save(update_fields=["status", "decided_by", "decided_at"])
    _log(order, _("Withdrawn"), user)
    who = user.get_full_name() or user.username
    _notify(_approvers(order), order,
            _("Withdrawn: %(action)s %(order)s")
            % {"action": proposal.get_kind_display().lower(), "order": _label(order)},
            _("%(who)s took it back to correct it.") % {"who": who})
    return proposal


def page_context(order, user, cancel_request=None):
    """What the order page needs about proposals: the one waiting (with the
    carrier's name and the packages going), whether this viewer proposes
    rather than completes, whether the order is frozen, and which of the
    receipts the viewer may remove herself.

    The cargo card shows the carrier and tracking number of the proposal
    waiting — or, while the order is open again, of the last one withdrawn
    or rejected, to correct rather than type again. In memory only: the
    order takes them when a proposal is approved."""
    pending = pending_proposal(order)
    ctx = {
        "completion_proposal": pending,
        "proposes_completion": may_propose(user),
        "frozen": cancel_request is not None or pending is not None,
        "own_receipt_ids": removable_receipt_ids(order, user),
    }
    if pending is not None:
        ctx.update(describe(pending))
        lend_cargo_info(pending, order)
    elif order.status not in SHIPPED_CLASS and order.status not in {"cancelled", "returned"}:
        last = (OrderCompletionProposal.objects
                .filter(order__in=[half.pk for half in split_halves(order)],
                        status__in=["withdrawn", "rejected"])
                .order_by("-proposed_at", "-pk").first())
        if last is not None:
            lend_cargo_info(last, order, only_empty=True)
    return ctx


def removable_receipt_ids(order, user):
    """The receipts a sales rep may take off herself: the ones she
    attached, while the order is open and nothing waits on it. Anyone
    else removes receipts from the order page as before."""
    if not may_propose(user):
        return set()
    if order.status in SHIPPED_CLASS or order.status in {"cancelled", "returned"}:
        return set()
    if pending_proposal(order) is not None or pending_request(order) is not None:
        return set()
    return {r.pk for r in order.shipment_receipts() if r.created_by_id == user.pk}


def describe(proposal):
    """What the order page says about a proposal waiting: the carrier's
    name and the numbers of the packages going now."""
    from .models import Carrier, Pack
    code = proposal.carrier
    name = (Carrier.objects.filter(code=code).values_list("name", flat=True).first()
            if code else "")
    packs = (list(Pack.objects.filter(pk__in=proposal.packs)
                  .order_by("pack_number").values_list("pack_number", flat=True))
             if proposal.packs else [])
    return {"proposal_carrier_label": name or code, "proposal_pack_numbers": packs}


def lend_cargo_info(proposal, order, only_empty=False):
    """Show a proposal's cargo info in the order's own fields on the page —
    in memory only (see page_context). `only_empty` leaves a value the
    order has of its own."""
    if proposal.without_cargo:
        return
    if proposal.carrier and not (only_empty and order.carrier):
        order.carrier = proposal.carrier
    if proposal.tracking_number and not (only_empty and order.tracking_number):
        order.tracking_number = proposal.tracking_number


def _line_quantities(quantities):
    """{line pk: quantity} as split_off reads it: JSON keeps the keys
    as text."""
    return {int(k): v for k, v in (quantities or {}).items()}


def _label(order):
    return order.order_number or order.pk


def _log(order, value, user):
    OrderChange.objects.create(order=order, action="field", field="completion_proposal",
                               new_value=str(value), created_by=user)


def _approvers(order):
    from authentication.models import Member

    members = (Member.objects.filter(user__is_active=True)
               .select_related("user").distinct())
    return [m for m in members if m.user_id and is_book_admin(m.user, order)]


def _notify(members, order, title, message):
    from notifications.models import Notification
    link = reverse("operating:order_detail", args=[order.pk])
    for member in members:
        try:
            Notification.create_notification(
                recipient=member, notification_type="order_completion_proposal",
                title=title, message=message, link=link, icon="fa-truck-fast",
                content_object=order)
        except Exception:
            pass        # a notice that can't be sent must not lose the proposal


def _tell_proposer(proposal, order, outcome):
    member = getattr(proposal.proposed_by, "member", None) if proposal.proposed_by_id else None
    if member is None:
        return
    _notify([member], order,
            _("%(outcome)s: %(action)s %(order)s")
            % {"outcome": outcome, "action": proposal.get_kind_display().lower(),
               "order": _label(order)},
            proposal.decision_note)
