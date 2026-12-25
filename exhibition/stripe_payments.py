"""Stripe Checkout for Exhibition orders, independent of the ticket payment models.

Use the existing event Stripe card provider's API configuration. Stripe is always
queried server-side; the browser redirect is not payment evidence. Reconcile
outstanding sessions periodically so payment is recorded even if the buyer
closes the tab before returning.
"""

import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from eventyay.helpers.stripe_utils import stripe_object_to_dict

from .models import (
    UNRESOLVED_STRIPE_STATES,
    ExhibitionOrder,
    ExhibitionOrderStateError,
    ExhibitionOrderStatus,
    ExhibitionQuotaExceeded,
    ExhibitionStripeCheckout,
    ExhibitionStripeCheckoutState,
)

logger = logging.getLogger(__name__)
STRIPE_PROVIDER = "stripe"
State = ExhibitionStripeCheckoutState


class StripeCheckoutError(Exception):
    """A safe, retryable payment problem; never expose provider exception details to a buyer."""


def amount_in_minor_units(amount, currency):
    """Use the same precision table as the Tickets Stripe provider, but the order currency."""
    scaled = amount * Decimal(10) ** settings.CURRENCY_PLACES.get(currency.upper(), 2)
    if not scaled.is_finite() or scaled <= 0 or scaled != scaled.to_integral_value():
        raise StripeCheckoutError("Invalid Stripe payment amount.")
    return int(scaled)


def _provider_config(provider):
    try:
        config = dict(provider.api_config)
    except (AttributeError, TypeError):
        raise StripeCheckoutError("Stripe is not configured.") from None
    key = config.get("api_key") or ""
    if not key:
        raise StripeCheckoutError("Stripe is not configured.")
    config = {
        "api_key": key,
        "stripe_version": getattr(settings, "STRIPE_API_VERSION", "2024-11-20.acacia"),
        **({"stripe_account": config["stripe_account"]} if config.get("stripe_account") else {}),
    }
    # Match the actual credentials, not the browser or session's testmode flag.
    livemode = "_test_" not in key
    if provider.event.testmode and livemode:
        raise StripeCheckoutError("Stripe test credentials are not configured.")
    return config, config.get("stripe_account", ""), provider.settings.connect_destination or "", livemode


def stripe_provider_usable(provider, total=None):
    """Only the enabled Stripe card method with compatible Exhibition checkout settings."""
    if not provider.is_enabled:
        return False
    try:
        _provider_config(provider)
        # The exhibition buyer has no ticket cart, unlock codes, or structured
        # billing country. Never bypass restrictions that rely on those.
        if provider.settings.get("_hidden", as_type=bool):
            return False
        if provider.settings.get("_restricted_countries", as_type=list):
            return False
        if "web" not in provider.settings.get("_restrict_to_sales_channels", as_type=list, default=["web"]):
            return False
        if not provider._is_still_available():
            return False
        # Exhibition orders do not yet have a separate payment-method surcharge.
        # Do not silently skip a configured Ticket provider fee or transfer it to
        # a different Exhibition currency.
        if provider.settings.get("_fee_abs", as_type=Decimal, default=0) or provider.settings.get(
            "_fee_percent", as_type=Decimal, default=0
        ):
            return False
        if total is not None:
            if provider.settings._total_min is not None and total < Decimal(provider.settings._total_min):
                return False
            if provider.settings._total_max is not None and total > Decimal(provider.settings._total_max):
                return False
    except (StripeCheckoutError, AttributeError, InvalidOperation, TypeError):
        return False
    return True


def _config_for_attempt(attempt):
    provider = attempt.order.event.get_payment_providers().get(STRIPE_PROVIDER)
    if provider is None:
        # An enabled method is required to start payments, not to reconcile an
        # existing session after the organizer turns the method/plugin off.
        try:
            from eventyay_stripe.payment import StripeCreditCard

            provider = StripeCreditCard(attempt.order.event)
        except ImportError:
            raise StripeCheckoutError("Stripe is no longer available.") from None
    config, account, destination, livemode = _provider_config(provider)
    if (account, destination, livemode) != (attempt.stripe_account, attempt.stripe_destination, attempt.livemode):
        raise StripeCheckoutError("Stripe account or mode changed; reconcile using the original configuration.")
    return config


def _metadata(attempt):
    return {
        "exhibition_checkout": str(attempt.token),
        "exhibition_order": str(attempt.order_id),
        "exhibition_event": str(attempt.order.event_id),
    }


def _create_remote(attempt, config):
    metadata = _metadata(attempt)
    intent_data = {"metadata": metadata}
    if attempt.stripe_destination:
        intent_data["transfer_data"] = {"destination": attempt.stripe_destination}
    return stripe_object_to_dict(
        stripe.checkout.Session.create(
            mode="payment",
            payment_method_types=["card"],
            line_items=[
                {
                    "price_data": {
                        "currency": attempt.currency.lower(),
                        "unit_amount": attempt.amount_minor,
                        "product_data": {"name": f"Exhibition order {attempt.order.code}"},
                    },
                    "quantity": 1,
                }
            ],
            client_reference_id=str(attempt.token),
            metadata=metadata,
            payment_intent_data=intent_data,
            success_url=attempt.success_url,
            cancel_url=attempt.cancel_url,
            idempotency_key=f"exhibition-checkout-{attempt.token}",
            **config,
        )
    )


def _retrieve_remote(attempt, config):
    return stripe_object_to_dict(
        stripe.checkout.Session.retrieve(attempt.session_id, expand=["payment_intent"], **config)
    )


def _review(attempt):
    attempt.state = State.REVIEW
    attempt.save(update_fields=["state", "session_id", "payment_intent", "checked_at"])
    logger.warning("Exhibition Stripe checkout %s needs reconciliation", attempt.pk)


def _inspect_session(order, attempt, session):
    """Called only with the order row locked, using a response from the Stripe API."""
    attempt.checked_at = timezone.now()
    session_id = session.get("id")
    if (
        not isinstance(session_id, str)
        or not session_id.startswith("cs_")
        or (attempt.session_id and attempt.session_id != session_id)
        or session.get("client_reference_id") != str(attempt.token)
        or session.get("metadata") != _metadata(attempt)
        or session.get("mode") != "payment"
        or session.get("livemode") is not attempt.livemode
        or session.get("currency") != attempt.currency.lower()
        or session.get("amount_total") != attempt.amount_minor
    ):
        _review(attempt)
        return
    attempt.session_id = session_id
    if session.get("payment_status") == "paid":
        intent = session.get("payment_intent")
        if not isinstance(intent, dict):
            # A create/expire response may not expand its payment_intent.
            # Retrieve with expansion before recording a payment.
            attempt.save(update_fields=["session_id", "checked_at"])
            return
        intent_id = intent.get("id")
        if (
            not isinstance(intent_id, str)
            or not intent_id.startswith("pi_")
            or intent.get("status") != "succeeded"
            or intent.get("amount_received") != attempt.amount_minor
            or intent.get("currency") != attempt.currency.lower()
            or intent.get("livemode") is not attempt.livemode
            or intent.get("metadata") != _metadata(attempt)
            or session.get("status") != "complete"
        ):
            _review(attempt)
            return
        attempt.payment_intent = intent_id
        try:
            amount_matches = amount_in_minor_units(order.total, order.currency) == attempt.amount_minor
        except StripeCheckoutError:
            amount_matches = False
        if (
            order.status != ExhibitionOrderStatus.PENDING
            or order.require_approval
            or order.payment_provider != STRIPE_PROVIDER
            or order.currency != attempt.currency
            or not amount_matches
        ):
            _review(attempt)
            return
        # Clear the unresolved state before invoking the existing locked order
        # transition. Everything is committed together, including the email hook.
        attempt.state = State.PAID
        attempt.save(update_fields=["state", "session_id", "payment_intent", "checked_at"])
        try:
            with transaction.atomic():
                order.mark_paid(provider=STRIPE_PROVIDER, reference=intent_id)
        except (ExhibitionOrderStateError, ExhibitionQuotaExceeded):
            _review(attempt)
        else:
            from .orders import send_order_email

            send_order_email(order)
        return
    if session.get("status") == "expired" and session.get("payment_status") == "unpaid":
        attempt.state = State.EXPIRED
    elif session.get("status") not in ("open", "complete") or session.get("payment_status") != "unpaid":
        _review(attempt)
        return
    attempt.save(update_fields=["state", "session_id", "checked_at"])


def _locked_checkout(attempt_id, *, cancel=False):
    """Retrieve/create idempotently, reconcile, and optionally expire the session."""
    with transaction.atomic():
        snapshot = ExhibitionStripeCheckout.objects.get(pk=attempt_id)
        order = (
            ExhibitionOrder.objects.select_for_update(of=("self",)).select_related("event").get(pk=snapshot.order_id)
        )
        attempt = ExhibitionStripeCheckout.objects.get(pk=attempt_id)
        attempt.order = order
        if attempt.state != State.OPEN:
            return attempt, None
        attempt.checked_at = timezone.now()
        attempt.save(update_fields=["checked_at"])
        try:
            config = _config_for_attempt(attempt)
            if not attempt.session_id:
                # Stripe retains idempotency keys for at least 24 hours. Never
                # re-create an unknown session after that window.
                if attempt.created < timezone.now() - timedelta(hours=23):
                    _review(attempt)
                    return attempt, None
                session = _create_remote(attempt, config)
                _inspect_session(order, attempt, session)
                if attempt.state != State.OPEN:
                    return attempt, None
            session = _retrieve_remote(attempt, config)
            _inspect_session(order, attempt, session)
            if cancel and attempt.state == State.OPEN and session.get("status") == "open":
                try:
                    stripe.checkout.Session.expire(attempt.session_id, **config)
                except stripe.StripeError:
                    # Completion may have won the race to expire; query Stripe
                    # again rather than assuming that no funds were collected.
                    pass
                session = _retrieve_remote(attempt, config)
                _inspect_session(order, attempt, session)
        except stripe.InvalidRequestError:
            # On creation, Stripe's validation error means no checkout was
            # created. Never classify an existing session as unpaid on failure.
            if not attempt.session_id:
                attempt.state = State.FAILED
                attempt.save(update_fields=["state", "checked_at"])
            return attempt, None
        except (stripe.StripeError, StripeCheckoutError):
            # A transport failure can hide a successful create/charge. Retain
            # the attempt and its stable key; do not allow a second payment.
            logger.warning("Stripe API unavailable for Exhibition checkout %s", attempt.pk)
            return attempt, None
        return attempt, session.get("url") if attempt.state == State.OPEN and session.get("status") == "open" else None


def start_checkout(order, success_url, cancel_url):
    """Make or resume exactly one Checkout Session for a payable exhibition order."""
    with transaction.atomic():
        current = ExhibitionOrder.objects.select_for_update(of=("self",)).select_related("event").get(pk=order.pk)
        provider = current.event.get_payment_providers().get(STRIPE_PROVIDER)
        if (
            current.status != ExhibitionOrderStatus.PENDING
            or current.require_approval
            or current.payment_provider != STRIPE_PROVIDER
            or current.total <= 0
            or (current.expires and current.expires < timezone.now())
            or provider is None
            or not stripe_provider_usable(provider, current.total)
        ):
            raise StripeCheckoutError("This order cannot be paid by Stripe.")
        attempt = current.stripe_checkouts.filter(state__in=UNRESOLVED_STRIPE_STATES).first()
        if attempt is None:
            _config, account, destination, livemode = _provider_config(provider)
            attempt = current.stripe_checkouts.create(
                amount_minor=amount_in_minor_units(current.total, current.currency),
                currency=current.currency,
                stripe_account=account,
                stripe_destination=destination,
                livemode=livemode,
                success_url=success_url,
                cancel_url=cancel_url,
            )
    # Persist the attempt before the remote request, so an ambiguous failure or
    # worker interruption cannot lead to a different idempotency key on retry.
    attempt, url = _locked_checkout(attempt.pk)
    if attempt.state == State.PAID:
        return None
    if attempt.state != State.OPEN or not url:
        raise StripeCheckoutError("Stripe payment is not available. Check your order before retrying.")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise StripeCheckoutError("Invalid checkout URL.")
    return url


def reconcile_order_checkout(order, *, cancel=False):
    attempt = order.stripe_checkouts.filter(state=State.OPEN).first()
    if attempt is not None:
        _locked_checkout(attempt.pk, cancel=cancel)
    order.refresh_from_db()


def reconcile_pending_checkouts():
    """Bound each periodic reconciliation; never trust client-supplied session IDs."""
    cutoff = timezone.now() - timedelta(minutes=2)
    attempts = list(
        ExhibitionStripeCheckout.objects.filter(state=State.OPEN)
        .filter(Q(checked_at__isnull=True) | Q(checked_at__lt=cutoff))
        .select_related("order")
        .order_by(F("checked_at").asc(nulls_first=True), "pk")[:50]
    )
    for attempt in attempts:
        overdue = bool(attempt.order.expires and attempt.order.expires < timezone.now())
        try:
            _locked_checkout(attempt.pk, cancel=overdue)
        except (ExhibitionOrder.DoesNotExist, ExhibitionStripeCheckout.DoesNotExist):
            # An event/order was removed after the initial scan.
            continue
