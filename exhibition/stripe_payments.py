"""Stripe Checkout for Exhibition orders, independent of the ticket payment models.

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
                order.mark_paid(provider=STRIPE_PROVIDER, reference=intent_id, user=user)
        except (ExhibitionOrderStateError, ExhibitionQuotaExceeded):
            _review(attempt)
        else:
            from .orders import send_order_email

            send_order_email(order, user=user)
        return
    if session.get("status") == "expired" and session.get("payment_status") == "unpaid":
        attempt.state = State.EXPIRED
    elif session.get("status") not in ("open", "complete") or session.get("payment_status") != "unpaid":
        _review(attempt)
        return
    attempt.save(update_fields=["state", "session_id", "checked_at"])
    return session.get("status") == "open"


def _locked_checkout(attempt_id, *, cancel=False, review_user=None, review_session_id=""):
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
        result = _process_locked_checkout(
            order,
            attempt,
            cancel=cancel,
            review_user=review_user,
            review_session_id=review_session_id,
            review_evidence=review_evidence,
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
    attempt, url = _locked_checkout(attempt.pk)
    if attempt.state == State.PAID:
        return None
    if attempt.state != State.OPEN or not url:
        raise StripeCheckoutError("Stripe payment is not available. Check your order before retrying.")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise StripeCheckoutError("Invalid checkout URL.")
    return url


def reconcile_order_checkout(order, *, cancel=False, review_user=None, review_session_id=""):
    states = UNRESOLVED_STRIPE_STATES if review_user is not None else (State.OPEN,)
    attempt = order.stripe_checkouts.filter(state__in=states).first()
    if attempt is not None:
        _locked_checkout(attempt.pk, cancel=cancel, review_user=review_user, review_session_id=review_session_id)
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
