"""Exhibition refund operations. Never send money from this manual workflow."""

from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.translation import gettext as _
from eventyay.base.decimal import round_decimal

from .models import (
    LOG_ORDER_REFUND_CANCELLED,
    LOG_ORDER_REFUND_CREATED,
    LOG_ORDER_REFUND_DONE,
    ExhibitionOrder,
    ExhibitionOrderRefund,
    ExhibitionOrderStatus,
    ExhibitionRefundMethod,
    ExhibitionRefundState,
)


class ExhibitionRefundError(Exception):
    """The refund cannot be recorded or modified."""


def refund_summary(order):
    """Sum the confirmed and reserved refunds against the single original payment."""
    zero = Decimal("0.00")
    sums = order.refunds.aggregate(
        done=Sum("amount", filter=Q(state=ExhibitionRefundState.DONE)),
        pending=Sum("amount", filter=Q(state=ExhibitionRefundState.PENDING)),
    )
    done = sums["done"] or zero
    pending = sums["pending"] or zero
    paid = (
        order.total
        if order.payment_date and order.status in (ExhibitionOrderStatus.PAID, ExhibitionOrderStatus.CANCELLED)
        else zero
    )
    return {
        "paid": paid,
        "refunded": done,
        "pending": pending,
        "net_paid": paid - done,
        "available": max(zero, paid - done - pending),
    }


def _validated_amount(amount, currency):
    try:
        amount = Decimal(amount)
        if not amount.is_finite() or amount <= 0 or amount != round_decimal(amount, currency):
            raise ValueError
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        raise ExhibitionRefundError(_("Enter a positive amount with the correct currency precision.")) from None
    return amount


@transaction.atomic
def start_refund(
    order,
    *,
    request_id,
    mode,
    amount,
    expected_available,
    method=ExhibitionRefundMethod.MANUAL,
    cancel_order=False,
    comment="",
    user=None,
):
    """Reserve the amount under the order lock, with duplicate submission protection.

    Full refunds mean the *remaining* amount, not the original order total.
    A stale confirmation cannot quietly refund a different amount.
    """
    current = ExhibitionOrder.objects.select_for_update().get(pk=order.pk)
    existing = current.refunds.filter(request_id=request_id).first()
    if existing:
        return existing
    available = refund_summary(current)["available"]
    if available <= 0:
        raise ExhibitionRefundError(_("There is no refundable payment remaining on this order."))
    if available != expected_available:
        raise ExhibitionRefundError(_("The refundable amount has changed. Review the updated order before continuing."))
    if mode == "full":
        amount = available
    elif mode != "partial":
        raise ExhibitionRefundError(_("Choose a refund amount."))
    amount = _validated_amount(amount, current.currency)
    if amount > available:
        raise ExhibitionRefundError(_("The refund exceeds the remaining refundable amount."))

    if method not in ExhibitionRefundMethod.values:
        raise ExhibitionRefundError(_("Choose a refund method."))
    if method == ExhibitionRefundMethod.STRIPE:
        from .stripe_refunds import stripe_refund_available

        if not stripe_refund_available(current):
            raise ExhibitionRefundError(_("Stripe is not available for this payment."))

    refund = ExhibitionOrderRefund.objects.create(
        order=current,
        request_id=request_id,
        amount=amount,
        currency=current.currency,
        method=method,
        original_provider=current.payment_provider,
        original_payment_reference=current.payment_reference,
        cancel_order=cancel_order,
        comment=comment,
    )
    current.log_action(
        LOG_ORDER_REFUND_CREATED,
        data={"refund": refund.pk, "amount": str(refund.amount), "currency": refund.currency},
        user=user,
    )
    if cancel_order and current.status != ExhibitionOrderStatus.CANCELLED:
        if not current.can_be_cancelled:
            raise ExhibitionRefundError(_("This order cannot be cancelled in its current state."))
        # Use the existing transition so booth reservations and linked
        # organizations are released with the same semantics as normal cancellation.
        # Both changes are rolled back if either operation fails.
        current.cancel(user=user, assign_waitinglist=False)
        from .waitinglist import trigger_assignment

        transaction.on_commit(lambda: trigger_assignment(current.event, user=user), robust=True)
    return refund


@transaction.atomic
def complete_external_refund(refund, *, confirmed, reference="", user=None):
    """Mark a pending refund as done only after organizer confirmation of transfer."""
    current_order = ExhibitionOrder.objects.select_for_update().get(pk=refund.order_id)
    current = current_order.refunds.select_for_update().get(pk=refund.pk)
    if current.method != ExhibitionRefundMethod.MANUAL:
        raise ExhibitionRefundError(_("Confirm Stripe refunds through the payment provider."))
    if current.state == ExhibitionRefundState.DONE:
        return current
    if not current.can_be_processed:
        raise ExhibitionRefundError(_("This refund is no longer pending."))
    if not confirmed:
        raise ExhibitionRefundError(_("Confirm that the money has already been returned to the buyer."))
    current.state = ExhibitionRefundState.DONE
    current.reference = reference
    current.execution_date = timezone.now()
    current.save(update_fields=["state", "reference", "execution_date"])
    current_order.log_action(LOG_ORDER_REFUND_DONE, data={"refund": current.pk}, user=user)
    return current


@transaction.atomic
def cancel_pending_refund(refund, *, user=None):
    """Release a refund reservation without changing the order's status."""
    current_order = ExhibitionOrder.objects.select_for_update().get(pk=refund.order_id)
    current = current_order.refunds.select_for_update().get(pk=refund.pk)
    if current.method != ExhibitionRefundMethod.MANUAL:
        raise ExhibitionRefundError(_("Stripe refunds can only be reconciled through the payment provider."))
    if current.state == ExhibitionRefundState.CANCELLED:
        return current
    if not current.can_be_processed:
        raise ExhibitionRefundError(_("This refund is no longer pending."))
    current.state = ExhibitionRefundState.CANCELLED
    current.save(update_fields=["state"])
    current_order.log_action(LOG_ORDER_REFUND_CANCELLED, data={"refund": current.pk}, user=user)
    return current
