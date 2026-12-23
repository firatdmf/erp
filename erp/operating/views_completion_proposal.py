"""A sales rep proposes completing an order; a book admin decides —
see operating.completion_proposal."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from . import completion_proposal
from .cancel_approval import ApprovalError
from .models import Order, OrderCargoReceipt, OrderCompletionProposal


def _not_attached(request, rejected):
    if rejected:
        messages.warning(request, _(
            "These files were not attached — only images or PDFs up to 15 MB: %(names)s")
            % {"names": ", ".join(rejected)})


@login_required
@require_POST
def order_propose_completion(request, pk):
    """The order page's Complete order, pressed by a sales rep."""
    if not completion_proposal.may_propose(request.user):
        raise Http404("No such record.")
    order = get_object_or_404(Order.objects.select_related("current_account__book"), pk=pk)
    if request.POST.get("action") == "delete_cargo_receipt":
        return _remove_own_receipt(request, order)
    if request.POST.get("status") != "shipped":
        # Completing is the one change she proposes.
        messages.error(request, _("Only completing the order can be sent for approval."))
        return redirect("operating:order_detail", pk=order.pk)
    try:
        _proposal, rejected = completion_proposal.propose(
            order, request.user,
            carrier=request.POST.get("carrier") or "",
            tracking=request.POST.get("tracking_number") or "",
            without_cargo=request.POST.get("skip_cargo") == "1",
            files=request.FILES.getlist("cargo_receipts"))
    except ApprovalError as exc:
        messages.error(request, str(exc))
        return redirect("operating:order_detail", pk=order.pk)
    _not_attached(request, rejected)
    messages.success(request, _(
        "Sent for approval. The order is completed once a book admin approves it."))
    return redirect("operating:order_detail", pk=order.pk)


def _remove_own_receipt(request, order):
    """A receipt's × on the order page, pressed by a sales rep: only one she
    attached, while the order is open and nothing waits on it
    (completion_proposal.removable_receipt_ids). Answers as the order
    page's own removal does, the receipt list redrawn."""
    import json
    from django.http import JsonResponse
    from django.template.loader import render_to_string
    from .views import _cargo_json

    allowed = completion_proposal.removable_receipt_ids(order, request.user)
    try:
        receipt_id = int(request.POST.get("receipt_id") or 0)
    except (TypeError, ValueError):
        receipt_id = 0
    if receipt_id not in allowed:
        return JsonResponse({"ok": False, "error": _(
            "You can remove only the receipts you attached, while the order is open.")},
            status=403)
    receipt = OrderCargoReceipt.objects.get(pk=receipt_id)
    try:
        from marketing.utils.bunny_storage import delete_from_bunny
        delete_from_bunny(receipt.file_url)
    except Exception:
        pass  # an orphaned CDN file is harmless; the row is what the page shows
    receipt.delete()
    data = json.loads(_cargo_json(request, order, message=_("Cargo receipt removed.")).content)
    data["receipts_html"] = render_to_string(
        "operating/partials/_cargo_receipts.html",
        {"cargo_receipts": order.shipment_receipts(), "is_sales_rep": True,
         "own_receipt_ids": completion_proposal.removable_receipt_ids(order, request.user)},
        request=request)
    return JsonResponse(data)


@login_required
@require_POST
def order_completion_proposal_withdraw(request, pk):
    """Whoever sent a proposal takes it back, to correct the order and
    send it again."""
    proposal = get_object_or_404(OrderCompletionProposal.objects.select_related("order"), pk=pk)
    try:
        completion_proposal.withdraw(proposal, request.user)
    except ApprovalError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, _("Withdrawn. Correct the order and send it again."))
    return redirect("operating:order_detail", pk=proposal.order_id)


@login_required
@require_POST
def order_completion_proposal_decide(request, pk):
    """A book admin approves or rejects a proposed completion — approving
    completes the order (and splits it, for a partial shipment) in their
    name."""
    from .split_orders import combined_number

    proposal = get_object_or_404(OrderCompletionProposal.objects.select_related("order"), pk=pk)
    order_pk = proposal.order_id
    decision = request.POST.get("decision")
    try:
        if decision == "approve":
            kept = completion_proposal.approve(proposal, request.user)
        elif decision == "reject":
            completion_proposal.reject(proposal, request.user, request.POST.get("note"))
        else:
            raise ApprovalError(_("Approve or reject it."))
    except ApprovalError as exc:
        messages.error(request, str(exc))
        return redirect("operating:order_detail", pk=order_pk)
    if decision == "reject":
        messages.success(request, _("Rejected — the order is open again."))
        return redirect("operating:order_detail", pk=order_pk)
    if proposal.follow_ups:
        messages.success(request, _(
            "Approved — shipped. The remaining items were carried to a new order, %(numbers)s."
        ) % {"numbers": combined_number(proposal.follow_ups)})
    else:
        messages.success(request, _(
            "Approved — the order was completed: stock was deducted and the entries were posted."))
    return redirect("operating:order_detail", pk=kept.pk)
