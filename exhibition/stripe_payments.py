"""Stripe Elements card payments for Exhibition orders, independent of ticket payment models.

Use the existing event Stripe card provider's API configuration. Stripe is always
queried server-side; the browser redirect is not payment evidence. Reconcile
outstanding sessions periodically so payment is recorded even if the buyer
closes the tab before returning.
"""

import logging
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from eventyay.helpers.stripe_utils import stripe_object_to_dict

from .models import (
    LOG_ORDER_STRIPE_RECONCILED,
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
CREATE_RETRY_WINDOW = timedelta(hours=23)
# Last possible create is within 23h, Checkout normally expires within 24h,
# and we allow a further hour for network/clock lag before proving absence.
ABSENCE_REVIEW_WAIT = timedelta(hours=48)
REVIEW_SCAN_MAX_PAGES = 20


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


def card_public_config(provider):
    """Reuse Tickets' official checkout public-key selection without ticket session state."""
    from eventyay_stripe.payment import StripeSettingsHolder

    _, account, destination, livemode = _provider_config(provider)
    holder = StripeSettingsHolder(provider.event)
    key = holder.checkout_publishable_key
    if (
        not key
        or not key.startswith("pk_live_" if livemode else "pk_test_")
        or holder.checkout_connected_account_id != account
    ):
        raise StripeCheckoutError("Stripe card entry is not configured for this account and mode.")
    signature = salted_hmac("exhibition-stripe-card-config", "|".join((key, account, destination))).hexdigest()
    return {"publishable_key": key, "connected_account": account, "signature": signature}


def valid_payment_method_id(value):
    return isinstance(value, str) and re.fullmatch(r"pm_[A-Za-z0-9_]{1,252}", value) is not None


def stripe_provider_usable(provider, total=None, *, currency=None):
    """Only the enabled Stripe card method with compatible Exhibition checkout settings."""
    if not provider.is_enabled:
        return False
    try:
        card_public_config(provider)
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
        minimum, maximum = provider.settings._total_min, provider.settings._total_max
        if minimum is not None or maximum is not None:
            # Ticket limits are denominated in the ticket currency. Never compare
            # raw amounts across currencies or invent an exchange rate.
            if currency is None:
                setting = getattr(provider.event, "exhibition_currency_setting", None)
                currency = setting.currency if setting else provider.event.currency
            if currency != provider.event.currency:
                return False
            if total is not None and minimum is not None and total < Decimal(minimum):
                return False
            if total is not None and maximum is not None and total > Decimal(maximum):
                return False
    except (StripeCheckoutError, AttributeError, ImportError, InvalidOperation, TypeError):
        return False
    return True


def _api_account_identity(config):
    """Identify the account owning Checkout Sessions without storing a credential."""
    # With a Connect header, Stripe scopes requests to the explicit account.
    account = config.get("stripe_account")
    if not account:
        try:
            account = stripe_object_to_dict(stripe.Account.retrieve(**config)).get("id")
        except stripe.StripeError:
            raise StripeCheckoutError("Could not verify the configured Stripe account.") from None
    if not isinstance(account, str) or not account.startswith("acct_") or len(account) > 255:
        raise StripeCheckoutError("Could not verify the configured Stripe account.")
    return account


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
    if (
        (account, destination, livemode) != (attempt.stripe_account, attempt.stripe_destination, attempt.livemode)
        or not attempt.stripe_api_account
        or _api_account_identity(config) != attempt.stripe_api_account
    ):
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


def _retrieve_remote(attempt, config, *, session_id=None):
    return stripe_object_to_dict(
        stripe.checkout.Session.retrieve(session_id or attempt.session_id, expand=["payment_intent"], **config)
    )


def _scan_attempt_records(list_remote, config, attempt, created, *, prefix, session_records=False):
    """Return matching IDs only after an exhaustive, authenticated paginated scan."""
    seen = set()
    matching = set()
    cursor = None
    token = str(attempt.token)
    for page_number in range(1, REVIEW_SCAN_MAX_PAGES + 1):
        params = {"created": created, "limit": 100}
        if cursor:
            params["starting_after"] = cursor
        page = stripe_object_to_dict(list_remote(**params, **config))
        rows, more = page.get("data"), page.get("has_more")
        if page.get("object") != "list" or not isinstance(rows, list) or not isinstance(more, bool):
            raise StripeCheckoutError("Stripe review returned incomplete records.")
        for row in rows:
            if not isinstance(row, dict):
                raise StripeCheckoutError("Stripe review returned incomplete records.")
            record_id, metadata = row.get("id"), row.get("metadata")
            if (
                not isinstance(record_id, str)
                or not record_id.startswith(prefix)
                or record_id in seen
                or row.get("livemode") is not attempt.livemode
                or type(row.get("created")) is not int
                or not created["gte"] <= row["created"] <= created["lte"]
                or not isinstance(metadata, dict)
                or (session_records and "client_reference_id" not in row)
            ):
                raise StripeCheckoutError("Stripe review returned incomplete or conflicting records.")
            seen.add(record_id)
            # A partial identity match is also relevant. Never infer absence
            # just because other identifying fields are inconsistent.
            if metadata.get("exhibition_checkout") == token or (
                session_records and row["client_reference_id"] == token
            ):
                matching.add(record_id)
        if not more:
            return matching, page_number
        if not rows:
            raise StripeCheckoutError("Stripe review pagination was incomplete.")
        cursor = rows[-1]["id"]
    # A high-volume account may exceed this bound. Keep the hold and let the
    # organizer find the original reference instead of assuming absence.
    raise StripeCheckoutError("Stripe review exceeded the safe scan limit.")


def _discover_original_session(attempt, config, evidence):
    """Find the original session or prove absence, without creating anything."""
    now = timezone.now()
    # No-session absence must not be inferred while an original creation
    # request could still complete or its checkout could still be payable.
    if now < attempt.created + ABSENCE_REVIEW_WAIT:
        evidence["lookup"] = "too_early"
        return None
    if attempt.payment_intent:
        evidence["lookup"] = "payment_reference_present"
        return None
    # Include clock skew on both ends of the create/payment window. Upper
    # bound is the current time, not just the idempotency expiration time.
    created = {
        "gte": int((attempt.created - timedelta(hours=1)).timestamp()),
        "lte": int(now.timestamp()),
    }
    evidence.update(lookup="incomplete", created=created)
    sessions, pages = _scan_attempt_records(
        stripe.checkout.Session.list, config, attempt, created, prefix="cs_", session_records=True
    )
    evidence["session_pages"] = pages
    if len(sessions) > 1:
        evidence["lookup"] = "multiple_sessions"
        return None
    if sessions:
        evidence["lookup"] = "session_found"
        return sessions.pop()
    # Checkout creation also supplies the unique token on PaymentIntent
    # metadata. An orphaned or partially created intent is still evidence
    # of a possible payment; do not release the hold in that case.
    intents, pages = _scan_attempt_records(stripe.PaymentIntent.list, config, attempt, created, prefix="pi_")
    evidence["intent_pages"] = pages
    evidence["lookup"] = "payment_intent_found" if intents else "verified_absent"
    return None


def _review(attempt):
    attempt.state = State.REVIEW
    attempt.save(update_fields=["state", "session_id", "payment_intent", "checked_at"])
    logger.warning("Exhibition Stripe checkout %s needs reconciliation", attempt.pk)


def _record_paid_intent(order, attempt, intent_id, *, user=None):
    if (attempt.payment_intent and attempt.payment_intent != intent_id) or ExhibitionStripeCheckout.objects.filter(
        payment_intent=intent_id
    ).exclude(pk=attempt.pk).exists():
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
    # Record and settle exactly once under the order lock. The card token is
    # retained only while this attempt is unresolved.
    attempt.state = State.PAID
    attempt.save(update_fields=["state", "session_id", "payment_intent", "checked_at"])
    try:
        with transaction.atomic():
            order.mark_paid(provider=STRIPE_PROVIDER, reference=intent_id, user=user)
    except (ExhibitionOrderStateError, ExhibitionQuotaExceeded):
        _review(attempt)
    else:
        attempt.payment_method_id = ""
        attempt.save(update_fields=["payment_method_id"])
        from .orders import send_order_email

        send_order_email(order, user=user)


def _inspect_session(order, attempt, session, *, expected_session_id=None, user=None):
    """Apply verified Stripe evidence; return True only for a verified open, unpaid session."""
    attempt.checked_at = timezone.now()
    session_id = session.get("id")
    if (
        not isinstance(session_id, str)
        or not re.fullmatch(r"cs_[A-Za-z0-9_]{1,252}", session_id)
        or (attempt.session_id and attempt.session_id != session_id)
        or (expected_session_id and expected_session_id != session_id)
        or ExhibitionStripeCheckout.objects.filter(session_id=session_id).exclude(pk=attempt.pk).exists()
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
        _record_paid_intent(order, attempt, intent_id, user=user)
        return
    if session.get("status") == "expired" and session.get("payment_status") == "unpaid":
        attempt.state = State.EXPIRED
    elif session.get("status") not in ("open", "complete") or session.get("payment_status") != "unpaid":
        _review(attempt)
        return
    attempt.save(update_fields=["state", "session_id", "checked_at"])
    return session.get("status") == "open"


def _locked_checkout(attempt_id, *, cancel=False, close_declined=False, review_user=None, review_session_id=""):
    """Serialize remote effects and local transitions for this one order."""
    # Keep the lock through create/expire and verification: state rechecks
    # alone cannot undo a remotely executed side effect from a competing worker.
    with transaction.atomic():
        snapshot = ExhibitionStripeCheckout.objects.get(pk=attempt_id)
        order = (
            ExhibitionOrder.objects.select_for_update(of=("self",)).select_related("event").get(pk=snapshot.order_id)
        )
        attempt = ExhibitionStripeCheckout.objects.get(pk=attempt_id)
        attempt.order = order
        old_state = attempt.state
        if old_state == State.REVIEW and review_user is None:
            return attempt, None
        if old_state not in UNRESOLVED_STRIPE_STATES:
            return attempt, None
        review_evidence = {}
        process = _process_locked_card if attempt.kind == "card" else _process_locked_checkout
        result = process(
            order,
            attempt,
            cancel=cancel,
            review_user=review_user,
            review_session_id=review_session_id,
            review_evidence=review_evidence,
            **({"close_declined": close_declined} if attempt.kind == "card" else {}),
        )
        if review_user is not None:
            order.log_action(
                LOG_ORDER_STRIPE_RECONCILED,
                data={
                    "attempt": str(attempt.token),
                    "from": old_state,
                    "to": attempt.state,
                    "session_id": attempt.session_id or "",
                    "payment_intent": attempt.payment_intent,
                    **review_evidence,
                },
                user=review_user,
            )
        return result


def _process_locked_checkout(order, attempt, *, cancel, review_user, review_session_id, review_evidence):
    previously_checked = attempt.checked_at is not None
    attempt.checked_at = timezone.now()
    attempt.save(update_fields=["checked_at"])
    reviewing = attempt.state == State.REVIEW
    try:
        config = _config_for_attempt(attempt)
        if reviewing:
            # Only an organizer may recover a quarantined attempt. A missing
            # session ID can be supplied from Stripe's dashboard, but is not
            # persisted or used to expire anything until Stripe verifies every
            # binding to this exact attempt. Never create while in REVIEW.
            candidate = attempt.session_id or review_session_id
            if not candidate and cancel:
                candidate = _discover_original_session(attempt, config, review_evidence)
                if review_evidence.get("lookup") == "verified_absent":
                    attempt.state = State.FAILED
                    attempt.save(update_fields=["state", "checked_at"])
                    return attempt, None
            if not candidate or not re.fullmatch(r"cs_[A-Za-z0-9_]{1,252}", candidate):
                return attempt, None
            session = _retrieve_remote(attempt, config, session_id=candidate)
            verified_open = _inspect_session(order, attempt, session, expected_session_id=candidate, user=review_user)
        else:
            if not attempt.session_id:
                # Stripe retains idempotency keys for at least 24 hours. Never
                # re-create an unknown session after that window.
                if attempt.created < timezone.now() - CREATE_RETRY_WINDOW:
                    _review(attempt)
                    return attempt, None
                session = _create_remote(attempt, config)
                _inspect_session(order, attempt, session, user=review_user)
                if attempt.state != State.OPEN:
                    return attempt, None
            session = _retrieve_remote(attempt, config)
            verified_open = _inspect_session(order, attempt, session, user=review_user)
        if cancel and verified_open:
            try:
                stripe.checkout.Session.expire(attempt.session_id, **config)
            except stripe.StripeError:
                # Completion may have won the race to expire; query Stripe
                # again rather than assuming that no funds were collected.
                pass
            session = _retrieve_remote(attempt, config)
            _inspect_session(order, attempt, session, user=review_user)
    except stripe.InvalidRequestError:
        # On a new create, Stripe's validation error means no checkout was
        # created. Never classify a reviewed or existing session as unpaid.
        if not reviewing and not attempt.session_id:
            if previously_checked:
                _review(attempt)
            else:
                attempt.state = State.FAILED
                attempt.save(update_fields=["state", "checked_at"])
        return attempt, None
    except (stripe.StripeError, StripeCheckoutError):
        # A transport failure can hide a successful create/charge. Retain
        # the attempt and its stable key; do not allow a second payment.
        logger.warning("Stripe API unavailable for Exhibition checkout %s", attempt.pk)
        return attempt, None
    return attempt, session.get("url") if attempt.state == State.OPEN and session.get("status") == "open" else None


# Match the upstream Ticket Stripe integration: the endive API rejects
# payment_method_types for PaymentIntent creation. Use the actual per-request
# API version, not the SDK default, since Exhibition passes stripe_version.
PAYMENT_METHOD_TYPES_REMOVED_IN_API_VERSION = "2026-09-30"


def _uses_payment_method_types(config):
    return config["stripe_version"][:10] < PAYMENT_METHOD_TYPES_REMOVED_IN_API_VERSION


def _verify_remote_card_method(attempt, config):
    method = stripe_object_to_dict(stripe.PaymentMethod.retrieve(attempt.payment_method_id, **config))
    return (
        method.get("id") == attempt.payment_method_id
        and method.get("type") == "card"
        and method.get("livemode") is attempt.livemode
    )


class StripeCardDeclined(StripeCheckoutError):
    def __init__(self, *, closed):
        super().__init__("Stripe card payment was declined.")
        self.closed = closed


def _create_card_intent(attempt, config):
    params = {
        "amount": attempt.amount_minor,
        "currency": attempt.currency.lower(),
        "payment_method": attempt.payment_method_id,
        "confirmation_method": "automatic",
        "capture_method": "automatic",
        "confirm": False,
        "metadata": _metadata(attempt),
        "idempotency_key": f"exhibition-intent-{attempt.token}",
    }
    if _uses_payment_method_types(config):
        params["payment_method_types"] = ["card"]
    elif not _verify_remote_card_method(attempt, config):
        raise stripe.InvalidRequestError("Exhibition only accepts card payment methods.", "payment_method")
    if attempt.stripe_destination:
        params["transfer_data"] = {"destination": attempt.stripe_destination}
    return stripe_object_to_dict(stripe.PaymentIntent.create(**params, **config))


def _inspect_card_intent(order, attempt, intent, config, *, expected_id=None, user=None):
    """Validate Stripe evidence; only a fully verified intent may be exposed or settled."""
    attempt.checked_at = timezone.now()
    intent_id = intent.get("id")
    transfer = intent.get("transfer_data") or {}
    if (
        not isinstance(intent_id, str)
        or not re.fullmatch(r"pi_[A-Za-z0-9_]{1,252}", intent_id)
        or (attempt.payment_intent and attempt.payment_intent != intent_id)
        or (expected_id and expected_id != intent_id)
        or ExhibitionStripeCheckout.objects.filter(payment_intent=intent_id).exclude(pk=attempt.pk).exists()
        or intent.get("metadata") != _metadata(attempt)
        or intent.get("amount") != attempt.amount_minor
        or intent.get("currency") != attempt.currency.lower()
        or intent.get("livemode") is not attempt.livemode
        or (_uses_payment_method_types(config) and intent.get("payment_method_types") != ["card"])
        or intent.get("confirmation_method") != "automatic"
        or intent.get("capture_method") != "automatic"
        or not isinstance(transfer, dict)
        or (transfer.get("destination") or "") != attempt.stripe_destination
    ):
        _review(attempt)
        return False
    if not _uses_payment_method_types(config):
        # The new API can omit payment_method_types; bind the actual card token
        # by retrieving its type using the original Stripe account credentials.
        types = intent.get("payment_method_types")
        if (types and (not isinstance(types, list) or "card" not in types)) or not _verify_remote_card_method(
            attempt, config
        ):
            _review(attempt)
            return False
    # Persist the reference even for unfinished intents, but only once every
    # immutable identity field has been checked.
    attempt.payment_intent = intent_id
    status = intent.get("status")
    method = intent.get("payment_method")
    if isinstance(method, dict):
        # SDK responses can expose an expanded PaymentMethod object rather than
        # its ID; verify the type and mode before comparing its exact identity.
        if method.get("type") != "card" or method.get("livemode") is not attempt.livemode:
            _review(attempt)
            return False
        method = method.get("id")
    if status == "succeeded":
        if intent.get("amount_received") != attempt.amount_minor or method != attempt.payment_method_id:
            _review(attempt)
        else:
            _record_paid_intent(order, attempt, intent_id, user=user)
        return False
    if status == "canceled" and intent.get("amount_received") == 0:
        attempt.state = State.EXPIRED
        attempt.payment_method_id = ""
        attempt.save(update_fields=["state", "payment_intent", "checked_at", "payment_method_id"])
        return False
    if (
        status not in ("requires_payment_method", "requires_confirmation", "requires_action", "processing")
        or (method != attempt.payment_method_id and not (method is None and status == "requires_payment_method"))
        or intent.get("amount_received") != 0
    ):
        _review(attempt)
        return False
    attempt.save(update_fields=["payment_intent", "checked_at"])
    return True


def _discover_original_card_intent(attempt, config, evidence):
    now = timezone.now()
    if now < attempt.created + ABSENCE_REVIEW_WAIT:
        evidence["lookup"] = "too_early"
        return None
    created = {"gte": int((attempt.created - timedelta(hours=1)).timestamp()), "lte": int(now.timestamp())}
    evidence.update(lookup="incomplete", created=created)
    intents, pages = _scan_attempt_records(stripe.PaymentIntent.list, config, attempt, created, prefix="pi_")
    evidence["intent_pages"] = pages
    if len(intents) == 1:
        evidence["lookup"] = "payment_intent_found"
        return intents.pop()
    evidence["lookup"] = "multiple_intents" if intents else "verified_absent"
    return None


def _process_locked_card(order, attempt, *, cancel, close_declined, review_user, review_session_id, review_evidence):
    previously_checked = attempt.checked_at is not None
    attempt.checked_at = timezone.now()
    attempt.save(update_fields=["checked_at"])
    reviewing = attempt.state == State.REVIEW
    try:
        config = _config_for_attempt(attempt)
        if reviewing:
            candidate = attempt.payment_intent or review_session_id
            if not candidate and cancel:
                candidate = _discover_original_card_intent(attempt, config, review_evidence)
                if review_evidence.get("lookup") == "verified_absent":
                    attempt.state = State.FAILED
                    attempt.payment_method_id = ""
                    attempt.save(update_fields=["state", "checked_at", "payment_method_id"])
                    return attempt, None
            if not candidate or not re.fullmatch(r"pi_[A-Za-z0-9_]{1,252}", candidate):
                return attempt, None
            intent = stripe_object_to_dict(stripe.PaymentIntent.retrieve(candidate, **config))
        elif attempt.payment_intent:
            candidate = attempt.payment_intent
            intent = stripe_object_to_dict(stripe.PaymentIntent.retrieve(candidate, **config))
        else:
            candidate = None
            if attempt.created < timezone.now() - CREATE_RETRY_WINDOW:
                _review(attempt)
                return attempt, None
            # Persisted token and idempotency key make uncertain creates safe.
            # The create call never confirms or charges the card.
            intent = _create_card_intent(attempt, config)
        verified = _inspect_card_intent(order, attempt, intent, config, expected_id=candidate, user=review_user)
        attempt.card_declined = verified and intent.get("status") == "requires_payment_method"
        if verified and (cancel or (close_declined and attempt.card_declined)):
            try:
                stripe.PaymentIntent.cancel(attempt.payment_intent, **config)
            except stripe.StripeError:
                # A concurrent browser confirmation may have succeeded first.
                pass
            intent = stripe_object_to_dict(stripe.PaymentIntent.retrieve(attempt.payment_intent, **config))
            _inspect_card_intent(order, attempt, intent, config, user=review_user)
        if not cancel and not reviewing and verified and attempt.state == State.OPEN:
            # Only the authorized buyer's explicit start action consumes this
            # client secret. It is never persisted, logged or put in a URL.
            secret = intent.get("client_secret")
            if (
                intent.get("status") in ("requires_confirmation", "requires_action")
                and isinstance(secret, str)
                and secret.startswith(attempt.payment_intent + "_secret_")
            ):
                return attempt, secret
    except stripe.InvalidRequestError:
        if not reviewing and not attempt.payment_intent:
            if previously_checked:
                _review(attempt)
            else:
                attempt.state = State.FAILED
                attempt.payment_method_id = ""
                attempt.save(update_fields=["state", "checked_at", "payment_method_id"])
    except (stripe.StripeError, StripeCheckoutError):
        logger.warning("Stripe API unavailable for Exhibition checkout %s", attempt.pk)
    return attempt, None


def start_card_payment(order, payment_method_id, return_url, config_signature=None):
    """Create/resume a verified direct card intent on the existing Tickets account."""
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
            or not stripe_provider_usable(provider, current.total, currency=current.currency)
        ):
            raise StripeCheckoutError("This order cannot be paid by Stripe.")
        public = card_public_config(provider)
        attempt = current.stripe_checkouts.filter(state__in=UNRESOLVED_STRIPE_STATES).first()
        if attempt is None:
            if not valid_payment_method_id(payment_method_id) or config_signature != public["signature"]:
                raise StripeCheckoutError("Enter the card details again.")
            config, account, destination, livemode = _provider_config(provider)
            attempt = current.stripe_checkouts.create(
                kind="card",
                payment_method_id=payment_method_id,
                amount_minor=amount_in_minor_units(current.total, current.currency),
                currency=current.currency,
                stripe_account=account,
                stripe_destination=destination,
                stripe_api_account=_api_account_identity(config),
                livemode=livemode,
                success_url=return_url,
                cancel_url=return_url,
            )
        elif attempt.kind != "card" or attempt.state != State.OPEN:
            raise StripeCheckoutError("An existing Stripe checkout must be reconciled first.")
        elif payment_method_id and payment_method_id != attempt.payment_method_id:
            raise StripeCheckoutError("Close the existing payment before trying another card.")
    attempt, secret = _locked_checkout(attempt.pk, close_declined=True)
    if attempt.state == State.PAID:
        return None
    if getattr(attempt, "card_declined", False):
        raise StripeCardDeclined(closed=attempt.state == State.EXPIRED)
    if attempt.state != State.OPEN or not secret:
        raise StripeCheckoutError("Payment requires checking before retry.")
    return {
        "client_secret": secret,
        "publishable_key": public["publishable_key"],
        "connected_account": public["connected_account"],
    }


def start_checkout(order, success_url, cancel_url, *, resume_only=False):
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
            or not stripe_provider_usable(provider, current.total, currency=current.currency)
        ):
            raise StripeCheckoutError("This order cannot be paid by Stripe.")
        attempt = current.stripe_checkouts.filter(state__in=UNRESOLVED_STRIPE_STATES).first()
        if attempt is None:
            if resume_only:
                raise StripeCheckoutError("No legacy Stripe checkout exists.")
            config, account, destination, livemode = _provider_config(provider)
            api_account = _api_account_identity(config)
            attempt = current.stripe_checkouts.create(
                amount_minor=amount_in_minor_units(current.total, current.currency),
                currency=current.currency,
                stripe_account=account,
                stripe_destination=destination,
                stripe_api_account=api_account,
                livemode=livemode,
                success_url=success_url,
                cancel_url=cancel_url,
            )
    # Persist the attempt before the remote request, so an ambiguous failure or
    # worker interruption cannot lead to a different idempotency key on retry.
    if attempt.kind != "hosted":
        raise StripeCheckoutError("This payment uses in-page card entry.")
    attempt, url = _locked_checkout(attempt.pk)
    if attempt.state == State.PAID:
        return None
    if attempt.state != State.OPEN or not url:
        raise StripeCheckoutError("Stripe payment is not available. Check your order before retrying.")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise StripeCheckoutError("Invalid checkout URL.")
    return url


def reconcile_order_checkout(order, *, cancel=False, close_declined=False, review_user=None, review_session_id=""):
    states = UNRESOLVED_STRIPE_STATES if review_user is not None else (State.OPEN,)
    attempt = order.stripe_checkouts.filter(state__in=states).first()
    if attempt is not None:
        attempt, _ = _locked_checkout(
            attempt.pk,
            cancel=cancel,
            close_declined=close_declined,
            review_user=review_user,
            review_session_id=review_session_id,
        )
    order.refresh_from_db()
    return attempt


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
