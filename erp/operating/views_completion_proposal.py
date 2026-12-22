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
from .models import Order, OrderCompletionProposal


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
