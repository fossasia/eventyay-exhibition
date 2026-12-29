"""Refund only a verified Exhibition Stripe Checkout payment.

The adapter becomes available once the independent Stripe checkout feature (#440)
is installed. No Ticket OrderPayment, refund policy, or unverified payment IDs
are used. Provider calls are outside DB row locks; a stable Stripe idempotency
key and pending local reservation protect duplicate attempts.
"""

import logging
from datetime import timedelta

import stripe
from django.apps import apps
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from eventyay.helpers.stripe_utils import stripe_object_to_dict

from .models import (
    LOG_ORDER_REFUND_DONE,
    LOG_ORDER_REFUND_FAILED,
    ExhibitionOrder,
    ExhibitionRefundMethod,
    ExhibitionRefundState,
)
from .refunds import ExhibitionRefundError

logger = logging.getLogger(__name__)


def _verified_attempt(order):
    if order.payment_provider != "stripe" or not order.payment_reference.startswith("pi_"):
        return None
    try:
        checkout_model = apps.get_model("exhibition", "ExhibitionStripeCheckout")
        from .stripe_payments import StripeCheckoutError, amount_in_minor_units
    except (LookupError, ImportError):
        return None

    attempts = list(
        checkout_model.objects.filter(
            order=order, state="paid", payment_intent=order.payment_reference, currency=order.currency
        )[:2]
    )
    if len(attempts) != 1:
        return None
    attempt = attempts[0]
    try:
        if attempt.amount_minor != amount_in_minor_units(order.total, order.currency):
            return None
    except StripeCheckoutError:
        return None
    return attempt


def stripe_refund_available(order):
    """Only expose the original-provider option for an account-verified paid attempt."""
    try:
        attempt = _verified_attempt(order)
        if attempt is None:
            return False
        from .stripe_payments import StripeCheckoutError, _config_for_attempt

        try:
            _config_for_attempt(attempt)
        except StripeCheckoutError:
            return False
    except (ImportError, LookupError, AttributeError, ValueError):
        return False
    return True


def _metadata(refund):
    return {"exhibition_refund": str(refund.request_id), "exhibition_order": str(refund.order_id)}


def _prepare(refund):
    with transaction.atomic():
        order = ExhibitionOrder.objects.select_for_update().get(pk=refund.order_id)
        current = order.refunds.select_for_update().get(pk=refund.pk)
        if current.method != ExhibitionRefundMethod.STRIPE:
            raise ExhibitionRefundError(_("This refund is not a Stripe refund."))
        if current.state != ExhibitionRefundState.PENDING:
            return current, None, None, None
        attempt = _verified_attempt(order)
        if (
            attempt is None
            or current.original_provider != "stripe"
            or current.original_payment_reference != attempt.payment_intent
            or current.currency != order.currency
        ):
            raise ExhibitionRefundError(_("The original Stripe payment could not be verified."))
        from .stripe_payments import StripeCheckoutError, _config_for_attempt, amount_in_minor_units

        try:
            config = _config_for_attempt(attempt)
            amount = amount_in_minor_units(current.amount, current.currency)
        except StripeCheckoutError:
            raise ExhibitionRefundError(
                _("Restore the original Stripe account and mode before checking this refund.")
            ) from None
        if current.provider_started_at is None:
            current.provider_started_at = timezone.now()
            current.save(update_fields=["provider_started_at"])
        return current, attempt, config, amount


def _remote_refund(refund, attempt, config, amount):

    if refund.provider_refund_id:
        return stripe_object_to_dict(stripe.Refund.retrieve(refund.provider_refund_id, **config))
    # Stripe may discard idempotency keys after 24 hours. Never re-create an
    # ambiguous transfer once that guarantee is close to expiring.
    if refund.provider_started_at <= timezone.now() - timedelta(hours=23):
        matches = [
            item
            for item in (
                stripe_object_to_dict(value)
                for value in stripe.Refund.list(
                    payment_intent=attempt.payment_intent, limit=100, **config
                ).auto_paging_iter()
            )
            if item.get("metadata") == _metadata(refund)
        ]
        if len(matches) != 1:
            raise ExhibitionRefundError(
                _("Stripe has not confirmed this refund. Keep it pending and reconcile with the payment provider.")
            )
        return matches[0]

    params = {
        "payment_intent": attempt.payment_intent,
        "amount": amount,
        "metadata": _metadata(refund),
        "idempotency_key": f"exhibition-refund-{refund.pk}-{refund.request_id}",
        **config,
    }
    if attempt.stripe_destination:
        # Match the original destination charge, as Tickets does; the
        # transferred amount must be reversed when the charge is refunded.
        params["reverse_transfer"] = True
    return stripe_object_to_dict(stripe.Refund.create(**params))


def _record_response(refund, attempt, data, amount, *, user):
    with transaction.atomic():
        order = ExhibitionOrder.objects.select_for_update().get(pk=refund.order_id)
        current = order.refunds.select_for_update().get(pk=refund.pk)
        if current.state != ExhibitionRefundState.PENDING:
            return current
        refund_id = data.get("id")
        if (
            not isinstance(refund_id, str)
            or not refund_id.startswith("re_")
            or (current.provider_refund_id and current.provider_refund_id != refund_id)
            or data.get("payment_intent") != attempt.payment_intent
            or data.get("amount") != amount
            or data.get("currency") != current.currency.lower()
            or data.get("metadata") != _metadata(current)
            # Stripe Refund objects omit livemode. _config_for_attempt already
            # verifies the original account and mode before each request.
            or data.get("object") != "refund"
            or ("livemode" in data and data["livemode"] is not attempt.livemode)
        ):
            raise ExhibitionRefundError(
                _("Stripe returned an unexpected result. The refund remains pending for review.")
            )
        current.provider_refund_id = refund_id
        status = data.get("status")
        fields = ["provider_refund_id"]
        action = None
        if status == "succeeded":
            current.state = ExhibitionRefundState.DONE
            action = LOG_ORDER_REFUND_DONE
        elif status in ("failed", "canceled"):
            # Only a verified terminal provider response releases a reservation.
            current.state = ExhibitionRefundState.FAILED
            action = LOG_ORDER_REFUND_FAILED
        if action:
            current.execution_date = timezone.now()
            fields.extend(["state", "execution_date"])
        current.save(update_fields=fields)
        if action:
            order.log_action(action, data={"refund": current.pk}, user=user)
        return current


def check_stripe_refund(refund, *, user=None):
    """Submit once or reconcile with Stripe; never infer success from an exception or pending response."""
    current, attempt, config, amount = _prepare(refund)
    if attempt is None:
        return current

    try:
        data = _remote_refund(current, attempt, config, amount)
    except ExhibitionRefundError:
        raise
    except (stripe.StripeError, OSError, ValueError, TypeError, AttributeError):
        # An ambiguous or failed network call must not release a balance as
        # another refund could have been accepted by Stripe.
        logger.warning("Could not reconcile Exhibition Stripe refund %s", current.pk)
        raise ExhibitionRefundError(
            _("Stripe could not be reached. The refund remains pending; check its status again.")
        ) from None
    return _record_response(current, attempt, data, amount, user=user)
