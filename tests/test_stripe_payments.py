"""Mocked Stripe Checkout tests: no real Stripe request or credentials."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

import pytest
import stripe
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from django_scopes import scopes_disabled
from eventyay.base.models import LogEntry, Order, User

from exhibition import mail
from exhibition.models import (
    LOG_ORDER_STRIPE_RECONCILED,
    ExhibitionEmailQueue,
    ExhibitionOrder,
    ExhibitionOrderStateError,
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitionStripeCheckoutState as State,
)
from exhibition.orders import place_exhibition_order, usable_payment_providers
from exhibition.signals import expire_overdue_exhibition_orders
from exhibition.stripe_payments import (
    StripeCheckoutError,
    card_public_config,
    reconcile_order_checkout,
    start_card_payment,
    start_checkout,
)

pytestmark = pytest.mark.django_db


def url(event, name, **kwargs):
    return reverse(
        "plugins:exhibition:" + name,
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


def order_url(order, name="shop.order"):
    return url(order.event, name, code=order.code, secret=order.secret)


@pytest.fixture
def stripe_event(event):
    with scopes_disabled():
        event.plugins = "exhibition,eventyay_stripe"
        event.currency = "EUR"
        event.save()
    event.settings.set("payment_stripe__enabled", True)
    event.settings.set("payment_stripe_method_card", True)
    event.settings.set("payment_stripe_secret_key", "sk_test_not_a_real_key")
    event.settings.set("payment_stripe_publishable_test_key", "pk_test_not_a_real_key")
    event.settings.set("payment_stripe_endpoint", "test")
    event.settings.set("payment_manual__enabled", True)
    return event


class StripeMock:
    def __init__(self):
        self.sessions = {}
        self.intents = {}
        self.intent_calls = []
        self.intent_keys = {}
        self.method_type = "card"
        self.method_retrieves = []
        self.intent_cancel_result = None
        self.intent_fail_after_create = False
        self.intent_fail_before_create = False
        self.intent_cancellations = []
        self.by_key = {}
        self.calls = []
        self.retrieves = []
        self.expirations = []
        self.accounts = {}
        self.fail_after_create = False
        self.fail_before_create = False
        self.session_list_responses = []
        self.intent_list_responses = []
        self.list_calls = []
        self.reject_create = False
        self.complete_on_expire = False

    def create_intent(self, **params):
        self.intent_calls.append(params)
        if self.intent_fail_before_create:
            self.intent_fail_before_create = False
            raise stripe.APIConnectionError("Synthetic direct-intent pre-creation failure")
        key = params["idempotency_key"]
        if key not in self.intent_keys:
            intent_id = f"pi_test_{len(self.intent_keys) + 1}"
            self.intent_keys[key] = intent_id
            self.intents[intent_id] = dict(
                id=intent_id,
                client_secret=intent_id + "_secret_test",
                status="requires_confirmation",
                livemode=False,
                amount_received=0,
                **{
                    field: params[field]
                    for field in (
                        "amount",
                        "currency",
                        "payment_method",
                        "metadata",
                        "confirmation_method",
                        "capture_method",
                    )
                },
                transfer_data=params.get("transfer_data"),
            )
            if "payment_method_types" in params:
                self.intents[intent_id]["payment_method_types"] = params["payment_method_types"]
        if self.intent_fail_after_create:
            self.intent_fail_after_create = False
            raise stripe.APIConnectionError("Synthetic direct-intent connection failure")
        return deepcopy(self.intents[self.intent_keys[key]])

    def retrieve_method(self, payment_method_id, **params):
        self.method_retrieves.append((payment_method_id, params))
        return {"id": payment_method_id, "type": self.method_type, "livemode": False}

    def retrieve_intent(self, intent_id, **params):
        return deepcopy(self.intents[intent_id])

    def cancel_intent(self, intent_id, **params):
        self.intent_cancellations.append(intent_id)
        if self.intent_cancel_result == "succeeded":
            self.succeed_intent(intent_id)
            raise stripe.InvalidRequestError("Already succeeded", "id")
        if self.intent_cancel_result == "processing":
            self.intents[intent_id]["status"] = "processing"
            raise stripe.InvalidRequestError("Already processing", "id")
        self.intents[intent_id]["status"] = "canceled"
        return deepcopy(self.intents[intent_id])

    def succeed_intent(self, intent_id):
        intent = self.intents[intent_id]
        intent.update(status="succeeded", amount_received=intent["amount"])

    def account(self, **params):
        return {"id": self.accounts.get(params["api_key"], "acct_original")}

    def create(self, **params):
        self.calls.append(params)
        if self.fail_before_create:
            self.fail_before_create = False
            raise stripe.APIConnectionError("Synthetic transport failure before creation")
        if self.reject_create:
            raise stripe.InvalidRequestError("Synthetic validation error", "line_items")
        key = params["idempotency_key"]
        if key not in self.by_key:
            number = len(self.by_key) + 1
            session_id = f"cs_test_{number}"
            price = params["line_items"][0]["price_data"]
            self.by_key[key] = session_id
            self.sessions[session_id] = {
                "id": session_id,
                "client_reference_id": params["client_reference_id"],
                "metadata": params["metadata"],
                "mode": params["mode"],
                "amount_total": price["unit_amount"],
                "currency": price["currency"],
                "livemode": False,
                "status": "open",
                "payment_status": "unpaid",
                "url": f"https://checkout.stripe.com/pay/{session_id}",
                "payment_intent": None,
            }
        if self.fail_after_create:
            self.fail_after_create = False
            raise stripe.APIConnectionError("Synthetic connection failure")
        return deepcopy(self.sessions[self.by_key[key]])

    def _list(self, kind, responses, params):
        self.list_calls.append((kind, params))
        assert responses, "Unexpected Stripe list request"
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return deepcopy(response)

    def list_sessions(self, **params):
        return self._list("sessions", self.session_list_responses, params)

    def list_intents(self, **params):
        return self._list("intents", self.intent_list_responses, params)

    def retrieve(self, session_id, **params):
        assert params["api_key"].startswith("sk_test_")
        self.retrieves.append(session_id)
        if session_id not in self.sessions:
            raise stripe.InvalidRequestError("Synthetic missing session", "id")
        return deepcopy(self.sessions[session_id])

    def succeed(self, session_id):
        session = self.sessions[session_id]
        session.update(
            status="complete",
            payment_status="paid",
            url=None,
            payment_intent={
                "id": "pi_" + session_id,
                "status": "succeeded",
                "amount_received": session["amount_total"],
                "currency": session["currency"],
                "livemode": session["livemode"],
                "metadata": session["metadata"],
            },
        )

    def expire(self, session_id, **params):
        self.expirations.append(session_id)
        if self.complete_on_expire:
            self.succeed(session_id)
            raise stripe.InvalidRequestError("Checkout session is already complete", "id")
        self.sessions[session_id].update(status="expired", payment_status="unpaid", url=None)
        return deepcopy(self.sessions[session_id])


@pytest.fixture
def stripe_api(monkeypatch):
    api = StripeMock()
    from stripe._api_requestor import _APIRequestor

    def forbid_network(*args, **kwargs):
        pytest.fail("An unexpected real Stripe API request was attempted")

    monkeypatch.setattr(_APIRequestor, "request", forbid_network)
    monkeypatch.setattr(stripe.Account, "retrieve", api.account)
    monkeypatch.setattr(stripe.checkout.Session, "create", api.create)
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", api.retrieve)
    monkeypatch.setattr(stripe.checkout.Session, "expire", api.expire)
    monkeypatch.setattr(stripe.checkout.Session, "list", api.list_sessions)
    monkeypatch.setattr(stripe.PaymentIntent, "list", api.list_intents)
    monkeypatch.setattr(stripe.PaymentIntent, "create", api.create_intent)
    monkeypatch.setattr(stripe.PaymentIntent, "retrieve", api.retrieve_intent)
    monkeypatch.setattr(stripe.PaymentMethod, "retrieve", api.retrieve_method)
    monkeypatch.setattr(stripe.PaymentIntent, "cancel", api.cancel_intent)
    return api


def product(event, **kwargs):
    return ExhibitionProduct.objects.create(event=event, name={"en": "Booth"}, price=Decimal("150.00"), **kwargs)


def make_order(event, *, approval=False):
    with scopes_disabled():
        return place_exhibition_order(
            event,
            [product(event, require_approval=approval)],
            name="Ada",
            email="ada@example.invalid",
            organization_name="Example",
            payment_provider="stripe",
        )


def start(order):
    return start_checkout(order, "https://testserver/success", "https://testserver/cancel")


@override_settings(SITE_URL="https://testserver")
def test_public_stripe_checkout_and_verified_return(stripe_event, stripe_api, django_capture_on_commit_callbacks):
    with scopes_disabled():
        booth = product(stripe_event)
        assert "stripe" in usable_payment_providers(stripe_event, booth.price)
        ticket_order_count = Order.objects.count()
    client = Client()
    client.post(url(stripe_event, "shop"), {"currency": stripe_event.currency, "product": [booth.pk]})
    client.post(
        url(stripe_event, "shop.checkout.details"),
        {"name": "Ada", "organization_name": "Example", "email": "ada@example.invalid"},
    )
    payment_page = client.get(url(stripe_event, "shop.checkout.payment")).content.decode()
    assert 'value="stripe"' in payment_page
    assert "exhibition-stripe-card" in payment_page
    assert "exhibition_stripe_payment_method_id" in payment_page
    assert client.post(url(stripe_event, "shop.checkout.payment"), {"payment": "stripe"}).status_code == 200
    with scopes_disabled():
        signature = card_public_config(stripe_event.get_payment_providers()["stripe"])["signature"]
    assert (
        client.post(
            url(stripe_event, "shop.checkout.payment"),
            {
                "payment": "stripe",
                "exhibition_stripe_payment_method_id": "pm_test_card",
                "exhibition_stripe_config_signature": signature,
            },
        ).status_code
        == 302
    )
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(url(stripe_event, "shop.checkout.confirm"))
    assert response.status_code == 200
    assert "pi_test_1_secret_test" in response.content.decode()
    assert response["Cache-Control"] == "no-store, private"
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=stripe_event)
        assert order.status == ExhibitionOrderStatus.PENDING
        assert not order.can_download_invoice
        assert order.organization is None
        attempt = order.stripe_checkouts.get()
        assert attempt.state == State.OPEN
        assert attempt.currency == "EUR"
        assert attempt.amount_minor == 15000
        assert attempt.kind == "card"
        assert not stripe_api.calls
        assert stripe_api.intent_calls[0]["confirm"] is False
        assert stripe_api.intent_calls[0]["payment_method"] == "pm_test_card"
        assert stripe_api.intent_calls[0]["payment_method_types"] == ["card"]
        assert attempt.success_url == "https://testserver" + order_url(order, "shop.order.stripe.return")
        assert ExhibitionEmailQueue.objects.get(exhibition_order=order).role == mail.ORDER_PLACED

    return_url = order_url(order, "shop.order.stripe.return")
    # A fake browser success or supplied session id cannot mark an order as paid.
    assert client.get(return_url + "?session_id=cs_test_fake&paid=1").url == order_url(order)
    assert client.get(return_url.replace(order.secret, "wrong-secret")).status_code == 404
    order.refresh_from_db()
    assert order.status == ExhibitionOrderStatus.PENDING
    stripe_api.succeed_intent(attempt.payment_intent)
    with django_capture_on_commit_callbacks(execute=True):
        client.get(return_url)
        client.get(return_url)
    with scopes_disabled():
        order.refresh_from_db()
        attempt.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PAID
        assert order.payment_provider == "stripe"
        assert order.payment_reference == attempt.payment_intent == "pi_test_1"
        assert attempt.payment_method_id == ""
        assert order.organization is not None
        assert order.can_download_invoice
        assert attempt.state == State.PAID
        assert ExhibitionEmailQueue.objects.filter(exhibition_order=order, role=mail.ORDER_PAID).count() == 1
        assert Order.objects.count() == ticket_order_count


@override_settings(SITE_URL="https://testserver")
def test_retry_transport_failure_reuses_idempotency_key(stripe_event, stripe_api):
    order = make_order(stripe_event)
    stripe_api.fail_after_create = True
    with pytest.raises(StripeCheckoutError):
        start(order)
    assert order.stripe_checkouts.count() == 1
    assert order.has_unresolved_stripe_checkout
    assert start(order) == "https://checkout.stripe.com/pay/cs_test_1"
    assert start(order) == "https://checkout.stripe.com/pay/cs_test_1"
    assert len(stripe_api.by_key) == 1
    assert len(stripe_api.calls) == 2
    assert stripe_api.calls[0] == stripe_api.calls[1]
    with pytest.raises(ExhibitionOrderStateError):
        order.change_payment_provider("manual")
    with pytest.raises(ExhibitionOrderStateError):
        order.mark_paid(provider="manual")
    with pytest.raises(ExhibitionOrderStateError):
        order.cancel()
    with pytest.raises(ExhibitionOrderStateError):
        order.expire()
    reconcile_order_checkout(order, cancel=True)
    assert order.stripe_checkouts.get().state == State.EXPIRED
    order.change_payment_provider("manual")
    assert order.payment_provider == "manual"
    order.change_payment_provider("stripe")
    assert start(order) == "https://checkout.stripe.com/pay/cs_test_2"
    assert order.stripe_checkouts.count() == 2


def test_rejected_creation_allows_manual_retry(stripe_event, stripe_api):
    order = make_order(stripe_event)
    stripe_api.reject_create = True
    with pytest.raises(StripeCheckoutError):
        start(order)
    assert order.stripe_checkouts.get().state == State.FAILED
    order.change_payment_provider("manual")
    assert order.payment_provider == "manual"


@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("field,value", [("amount_total", 1), ("currency", "usd"), ("livemode", True)])
def test_mismatched_api_session_never_marks_order_paid(stripe_event, stripe_api, field, value):
    order = make_order(stripe_event)
    start(order)
    attempt = order.stripe_checkouts.get()
    stripe_api.succeed(attempt.session_id)
    stripe_api.sessions[attempt.session_id][field] = value
    reconcile_order_checkout(order)
    attempt.refresh_from_db()
    assert order.status == ExhibitionOrderStatus.PENDING
    assert attempt.state == State.REVIEW
    assert order.has_unresolved_stripe_checkout
    with pytest.raises(ExhibitionOrderStateError):
        order.mark_paid(provider="manual")
    with pytest.raises(ExhibitionOrderStateError):
        order.cancel()
    organizer = organizer_user(stripe_event)
    client = Client()
    client.force_login(organizer)
    endpoint = url(stripe_event, "orders.stripe_cancel", code=order.code)
    # The still-invalid response must not release the hold.
    assert client.post(endpoint).status_code == 302
    attempt.refresh_from_db()
    assert attempt.state == State.REVIEW
    assert not stripe_api.expirations
    # Correct the Stripe response without creating a second Checkout Session.
    stripe_api.sessions[attempt.session_id][field] = {
        "amount_total": attempt.amount_minor,
        "currency": attempt.currency.lower(),
        "livemode": attempt.livemode,
    }[field]
    client.get(order_url(order, "shop.order.stripe.return"))
    attempt.refresh_from_db()
    assert attempt.state == State.REVIEW  # Buyer cannot recover REVIEW.
    assert client.post(endpoint).status_code == 302
    attempt.refresh_from_db()
    order.refresh_from_db()
    assert attempt.state == State.PAID
    assert order.status == ExhibitionOrderStatus.PAID
    assert order.payment_reference == "pi_cs_test_1"
    assert order.stripe_checkouts.count() == 1
    assert len(stripe_api.calls) == 1
    assert (
        LogEntry.objects.filter(action_type=LOG_ORDER_STRIPE_RECONCILED, object_id=order.pk, user=organizer).count()
        == 2
    )
    recovery = LogEntry.objects.filter(action_type=LOG_ORDER_STRIPE_RECONCILED, object_id=order.pk).latest("datetime")
    assert recovery.parsed_data["from"] == State.REVIEW
    assert recovery.parsed_data["to"] == State.PAID
    assert recovery.parsed_data["session_id"] == attempt.session_id


def organizer_user(event):
    with scopes_disabled():
        user = User.objects.create_user(email="reconciler@example.invalid", password="secret", fullname="Organizer")
        team = event.organizer.teams.create(name="Reconcile", all_events=True, can_change_event_settings=True)
        team.members.add(user)
    return user


@override_settings(SITE_URL="https://testserver")
def test_unknown_review_recovers_verified_original_only(stripe_event, stripe_api):
    order = make_order(stripe_event)
    stripe_api.fail_after_create = True
    with pytest.raises(StripeCheckoutError):
        start(order)
    attempt = order.stripe_checkouts.get()
    assert attempt.session_id is None
    # Simulate an unknown original session beyond Stripe's idempotency window.
    attempt.created = timezone.now() - timedelta(hours=24)
    attempt.save(update_fields=["created"])
    with pytest.raises(StripeCheckoutError):
        start(order)
    attempt.refresh_from_db()
    assert attempt.state == State.REVIEW
    client = Client()
    client.force_login(organizer_user(stripe_event))
    endpoint = url(stripe_event, "orders.stripe_cancel", code=order.code)
    detail = client.get(url(stripe_event, "orders.detail", code=order.code))
    assert 'name="stripe_session_id"' in detail.content.decode()
    correct = stripe_api.by_key[stripe_api.calls[0]["idempotency_key"]]
    foreign = "cs_test_other"
    stripe_api.sessions[foreign] = deepcopy(stripe_api.sessions[correct])
    stripe_api.sessions[foreign].update(id=foreign, client_reference_id="another-attempt")
    # Neither a buyer-provided reference nor an invalid organizer reference
    # is proof of non-payment or allows another charge.
    public = Client()
    assert public.post(order_url(order, "shop.order.stripe.cancel"), {"stripe_session_id": correct}).status_code == 302
    with scopes_disabled():
        viewer = User.objects.create_user(email="readonly@example.invalid", password="secret", fullname="Viewer")
        team = stripe_event.organizer.teams.create(name="Read-only", all_events=True, can_view_orders=True)
        team.members.add(viewer)
    public.force_login(viewer)
    assert public.post(endpoint, {"stripe_session_id": correct}).status_code in (302, 403, 404)
    assert len(stripe_api.retrieves) == 0
    for candidate in ("cs_test_nonexistent", foreign, "not-a-session"):
        assert client.post(endpoint, {"stripe_session_id": candidate}).status_code == 302
        attempt.refresh_from_db()
        assert attempt.state == State.REVIEW
        assert attempt.session_id is None
        assert not stripe_api.expirations
    # The original session is verified, explicitly closed, and verified again.
    assert client.post(endpoint, {"stripe_session_id": correct}).status_code == 302
    attempt.refresh_from_db()
    assert attempt.state == State.EXPIRED
    assert attempt.session_id == correct
    assert stripe_api.expirations == [correct]
    assert len(stripe_api.calls) == 1
    order.refresh_from_db()
    assert not order.has_unresolved_stripe_checkout
    order.change_payment_provider("manual")


def stripe_list_page(records=(), *, has_more=False):
    return {"object": "list", "data": list(records), "has_more": has_more}


def stripe_list_record(attempt, identifier, *, matching=False, session=True, livemode=False):
    record = {
        "id": identifier,
        "livemode": livemode,
        "created": int(attempt.created.timestamp()) + 60,
        "metadata": {"exhibition_checkout": str(attempt.token)} if matching else {},
    }
    if session:
        record["client_reference_id"] = str(attempt.token) if matching else None
    return record


def make_unknown_review(event, api, *, created_remotely=False):
    order = make_order(event)
    api.fail_after_create = created_remotely
    api.fail_before_create = not created_remotely
    with pytest.raises(StripeCheckoutError):
        start(order)
    attempt = order.stripe_checkouts.get()
    assert attempt.session_id is None
    attempt.created = timezone.now() - timedelta(hours=24)
    attempt.save(update_fields=["created"])
    with pytest.raises(StripeCheckoutError):
        start(order)
    attempt.refresh_from_db()
    assert attempt.state == State.REVIEW
    return order, attempt


def age_unknown(attempt):
    attempt.created = timezone.now() - timedelta(hours=49)
    attempt.save(update_fields=["created"])


@override_settings(SITE_URL="https://testserver")
def test_no_session_review_releases_only_after_both_complete_scans(stripe_event, stripe_api):
    order, attempt = make_unknown_review(stripe_event, stripe_api)
    client = Client()
    organizer = organizer_user(stripe_event)
    client.force_login(organizer)
    endpoint = url(stripe_event, "orders.stripe_cancel", code=order.code)
    # Even an organizer cannot infer absence during the possible payment window.
    assert client.post(endpoint).status_code == 302
    assert not stripe_api.list_calls
    attempt.refresh_from_db()
    assert attempt.state == State.REVIEW
    age_unknown(attempt)
    # Include an unrelated checkout on the first page and prove the second
    # page is checked, as well as the separate PaymentIntent collection.
    unrelated = stripe_list_record(attempt, "cs_test_unrelated")
    stripe_api.session_list_responses = [
        stripe_list_page([unrelated], has_more=True),
        stripe_list_page(),
    ]
    stripe_api.intent_list_responses = [stripe_list_page()]
    assert client.post(endpoint).status_code == 302
    attempt.refresh_from_db()
    order.refresh_from_db()
    assert attempt.state == State.FAILED
    assert attempt.session_id is None
    assert not order.has_unresolved_stripe_checkout
    assert len(stripe_api.calls) == 1
    assert not stripe_api.retrieves and not stripe_api.expirations
    assert [kind for kind, _ in stripe_api.list_calls] == ["sessions", "sessions", "intents"]
    assert stripe_api.list_calls[1][1]["starting_after"] == unrelated["id"]
    assert all(params["api_key"] == "sk_test_not_a_real_key" for _, params in stripe_api.list_calls)
    entry = LogEntry.objects.filter(action_type=LOG_ORDER_STRIPE_RECONCILED, object_id=order.pk).latest("datetime")
    assert entry.user == organizer
    assert entry.parsed_data["lookup"] == "verified_absent"
    assert entry.parsed_data["session_pages"] == 2
    assert entry.parsed_data["intent_pages"] == 1
    order.change_payment_provider("manual")


@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize(
    "result",
    [
        "failed_page",
        "partial_page",
        "repeated_page",
        "wrong_mode",
        "multiple",
        "orphan_intent",
        "intent_error",
        "scan_limit",
        "changed_account",
    ],
)
def test_no_session_review_inconclusive_keeps_hold(stripe_event, stripe_api, monkeypatch, result):
    order, attempt = make_unknown_review(stripe_event, stripe_api)
    age_unknown(attempt)
    client = Client()
    client.force_login(organizer_user(stripe_event))
    endpoint = url(stripe_event, "orders.stripe_cancel", code=order.code)
    unrelated = stripe_list_record(attempt, "cs_test_unrelated")
    if result == "failed_page":
        stripe_api.session_list_responses = [
            stripe_list_page([unrelated], has_more=True),
            stripe.APIConnectionError("Synthetic page failure"),
        ]
    elif result == "partial_page":
        stripe_api.session_list_responses = [stripe_list_page(has_more=True)]
    elif result == "repeated_page":
        stripe_api.session_list_responses = [
            stripe_list_page([unrelated], has_more=True),
            stripe_list_page([unrelated]),
        ]
    elif result == "wrong_mode":
        stripe_api.session_list_responses = [
            stripe_list_page([stripe_list_record(attempt, "cs_test_other", livemode=True)])
        ]
    elif result == "multiple":
        stripe_api.session_list_responses = [
            stripe_list_page(
                [
                    stripe_list_record(attempt, "cs_test_one", matching=True),
                    stripe_list_record(attempt, "cs_test_two", matching=True),
                ]
            )
        ]
    elif result in ("orphan_intent", "intent_error"):
        stripe_api.session_list_responses = [stripe_list_page()]
        stripe_api.intent_list_responses = [
            stripe_list_page([stripe_list_record(attempt, "pi_possible", matching=True, session=False)])
            if result == "orphan_intent"
            else stripe.APIConnectionError("Synthetic intent lookup failure")
        ]
    elif result == "scan_limit":
        monkeypatch.setattr("exhibition.stripe_payments.REVIEW_SCAN_MAX_PAGES", 1)
        stripe_api.session_list_responses = [stripe_list_page([unrelated], has_more=True)]
    else:
        key = "sk_test_changed_account_not_real"
        stripe_api.accounts[key] = "acct_changed"
        stripe_event.settings.set("payment_stripe_secret_key", key)
    assert client.post(endpoint).status_code == 302
    attempt.refresh_from_db()
    order.refresh_from_db()
    assert attempt.session_id is None and attempt.state == State.REVIEW
    assert order.has_unresolved_stripe_checkout
    with pytest.raises(ExhibitionOrderStateError):
        order.change_payment_provider("manual")
    assert not stripe_api.retrieves and not stripe_api.expirations
    assert len(stripe_api.calls) == 1


@override_settings(SITE_URL="https://testserver")
def test_no_session_lookup_finds_and_verifies_original_paid_session(stripe_event, stripe_api):
    order, attempt = make_unknown_review(stripe_event, stripe_api, created_remotely=True)
    age_unknown(attempt)
    original = stripe_api.by_key[stripe_api.calls[0]["idempotency_key"]]
    stripe_api.succeed(original)
    stripe_api.session_list_responses = [
        stripe_list_page([stripe_list_record(attempt, "cs_test_unrelated")], has_more=True),
        stripe_list_page([stripe_list_record(attempt, original, matching=True)]),
    ]
    client = Client()
    client.force_login(organizer_user(stripe_event))
    endpoint = url(stripe_event, "orders.stripe_cancel", code=order.code)
    assert client.post(endpoint).status_code == 302
    attempt.refresh_from_db()
    order.refresh_from_db()
    assert attempt.session_id == original and attempt.state == State.PAID
    assert order.status == ExhibitionOrderStatus.PAID
    assert len(stripe_api.calls) == 1
    assert stripe_api.retrieves == [original]
    assert not stripe_api.expirations


def test_unknown_attempt_cannot_retry_under_different_account(stripe_event, stripe_api):
    order = make_order(stripe_event)
    stripe_api.fail_after_create = True
    with pytest.raises(StripeCheckoutError):
        start(order)
    attempt = order.stripe_checkouts.get()
    assert attempt.stripe_api_account == "acct_original"
    assert attempt.session_id is None
    different_key = "sk_test_different_account_not_a_real_key"
    stripe_api.accounts[different_key] = "acct_different"
    stripe_event.settings.set("payment_stripe_secret_key", different_key)
    with pytest.raises(StripeCheckoutError):
        start(order)
    attempt.refresh_from_db()
    assert attempt.session_id is None
    assert order.has_unresolved_stripe_checkout
    assert len(stripe_api.calls) == 1
    assert not stripe_api.retrieves
    # A legitimately rotated key on the same account is safe; no reconnect.
    stripe_event.settings.set("payment_stripe_secret_key", "sk_test_rotated_original_not_a_real_key")
    assert start(order) == "https://checkout.stripe.com/pay/cs_test_1"
    assert len(stripe_api.calls) == 2
    assert stripe_api.calls[0]["idempotency_key"] == stripe_api.calls[1]["idempotency_key"]
    assert len(stripe_api.by_key) == 1
    assert order.stripe_checkouts.count() == 1


def test_invalid_retry_after_ambiguous_creation_keeps_hold(stripe_event, stripe_api):
    order = make_order(stripe_event)
    stripe_api.fail_after_create = True
    with pytest.raises(StripeCheckoutError):
        start(order)
    stripe_api.reject_create = True
    with pytest.raises(StripeCheckoutError):
        start(order)
    assert order.stripe_checkouts.get().state == State.REVIEW
    assert order.has_unresolved_stripe_checkout


def test_snapshot_currency_and_connected_account(stripe_event, stripe_api):
    stripe_event.settings.set("payment_stripe_connect_client_id", "ca_test")
    stripe_event.settings.set("payment_stripe_connect_user_id", "acct_test")
    stripe_event.settings.set("payment_stripe_connect_test_secret_key", "sk_test_connect_not_real")
    stripe_event.settings.set("payment_stripe_endpoint", "test")
    order = make_order(stripe_event)
    order.currency = "JPY"
    order.save(update_fields=["currency"])
    start(order)
    call = stripe_api.calls[0]
    assert call["stripe_account"] == "acct_test"
    assert call["api_key"] == "sk_test_connect_not_real"
    assert call["line_items"][0]["price_data"]["currency"] == "jpy"
    assert call["line_items"][0]["price_data"]["unit_amount"] == 150
    attempt = order.stripe_checkouts.get()
    assert attempt.stripe_account == "acct_test"
    assert attempt.stripe_api_account == "acct_test"


def test_approval_required_until_organizer_approves(stripe_event, stripe_api):
    order = make_order(stripe_event, approval=True)
    with pytest.raises(StripeCheckoutError):
        start(order)
    assert not stripe_api.calls
    assert not order.stripe_checkouts.exists()
    order.approve()
    order.change_payment_provider("stripe")
    assert start(order).startswith("https://checkout.stripe.com/")


def test_periodic_task_reconciles_without_browser_return(stripe_event, stripe_api, django_capture_on_commit_callbacks):
    order = make_order(stripe_event)
    start(order)
    attempt = order.stripe_checkouts.get()
    stripe_api.succeed(attempt.session_id)
    attempt.checked_at = timezone.now() - timedelta(minutes=3)
    attempt.save(update_fields=["checked_at"])
    with django_capture_on_commit_callbacks(execute=True):
        expire_overdue_exhibition_orders(None)
    order.refresh_from_db()
    assert order.status == ExhibitionOrderStatus.PAID
    assert order.payment_reference == "pi_cs_test_1"
    assert ExhibitionEmailQueue.objects.filter(exhibition_order=order, role=mail.ORDER_PAID).count() == 1


def test_periodic_expiry_closes_remote_session_before_releasing_order(stripe_event, stripe_api):
    order = make_order(stripe_event)
    start(order)
    attempt = order.stripe_checkouts.get()
    order.expires = timezone.now() - timedelta(minutes=1)
    order.save(update_fields=["expires"])
    attempt.checked_at = timezone.now() - timedelta(minutes=3)
    attempt.save(update_fields=["checked_at"])
    expire_overdue_exhibition_orders(None)
    attempt.refresh_from_db()
    order.refresh_from_db()
    assert attempt.state == State.EXPIRED
    assert stripe_api.sessions[attempt.session_id]["status"] == "expired"
    assert order.status == ExhibitionOrderStatus.EXPIRED


def test_completed_payment_wins_race_against_session_expiration(stripe_event, stripe_api):
    order = make_order(stripe_event)
    start(order)
    stripe_api.complete_on_expire = True
    reconcile_order_checkout(order, cancel=True)
    assert order.status == ExhibitionOrderStatus.PAID
    assert order.stripe_checkouts.get().state == State.PAID


def test_provider_restriction_does_not_expose_stripe(stripe_event, stripe_api):
    stripe_event.settings.set("payment_stripe__hidden", True)
    assert "stripe" not in usable_payment_providers(stripe_event, Decimal("150.00"))
    assert "manual" in usable_payment_providers(stripe_event, Decimal("150.00"))
    assert not stripe_api.calls


def test_nonzero_ticket_provider_fee_is_not_silently_ignored(stripe_event, stripe_api):
    stripe_event.settings.set("payment_stripe__fee_abs", "1.00")
    assert "stripe" not in usable_payment_providers(stripe_event, Decimal("150.00"))
    assert "manual" in usable_payment_providers(stripe_event, Decimal("150.00"))
    assert not stripe_api.calls


def test_ticket_limits_do_not_compare_different_currencies(stripe_event, stripe_api):
    order = make_order(stripe_event)
    order.currency = "JPY"
    order.save(update_fields=["currency"])
    stripe_event.settings.set("payment_stripe__total_min", "100.00")
    assert "stripe" in usable_payment_providers(stripe_event, order.total, currency="EUR")
    providers = usable_payment_providers(stripe_event, order.total, currency=order.currency)
    assert "manual" in providers and "stripe" not in providers
    with pytest.raises(StripeCheckoutError):
        start_direct(order)
    assert not stripe_api.intent_calls


def test_stripe_limits_and_country_restrictions_fail_closed(stripe_event, stripe_api):
    stripe_event.settings.set("payment_stripe__total_max", "100.00")
    assert "stripe" not in usable_payment_providers(stripe_event, Decimal("150.00"))
    assert "stripe" in usable_payment_providers(stripe_event, Decimal("80.00"))
    stripe_event.settings.set("payment_stripe__restricted_countries", ["DE"])
    assert "stripe" not in usable_payment_providers(stripe_event, Decimal("80.00"))


@override_settings(SITE_URL="https://testserver")
def test_organizer_checkout_cancellation_needs_change_permission(stripe_event, stripe_api):
    order = make_order(stripe_event)
    start(order)
    endpoint = url(stripe_event, "orders.stripe_cancel", code=order.code)
    with scopes_disabled():
        viewer = User.objects.create_user(email="viewer@example.invalid", password="secret", fullname="Viewer")
        team = stripe_event.organizer.teams.create(name="Viewers", all_events=True, can_view_orders=True)
        team.members.add(viewer)
        changer = User.objects.create_user(email="owner@example.invalid", password="secret", fullname="Owner")
        team = stripe_event.organizer.teams.create(name="Owners", all_events=True, can_change_event_settings=True)
        team.members.add(changer)
    client = Client()
    client.force_login(viewer)
    assert client.post(endpoint).status_code in (302, 403, 404)
    assert order.stripe_checkouts.get().state == State.OPEN
    client.force_login(changer)
    assert client.post(endpoint).status_code == 302
    assert order.stripe_checkouts.get().state == State.EXPIRED


def test_direct_card_preserves_order_currency_and_connect_destination(stripe_event, stripe_api):
    stripe_event.settings.set("payment_stripe_connect_client_id", "ca_test")
    stripe_event.settings.set("payment_stripe_connect_user_id", "acct_test")
    stripe_event.settings.set("payment_stripe_connect_test_secret_key", "sk_test_connect_not_real")
    stripe_event.settings.set("payment_stripe_connect_destination", "acct_destination")
    order = make_order(stripe_event)
    order.currency = "JPY"
    order.save(update_fields=["currency"])
    start_direct(order)
    call = stripe_api.intent_calls[0]
    assert (call["amount"], call["currency"]) == (150, "jpy")
    assert call["stripe_account"] == "acct_test"
    assert call["transfer_data"] == {"destination": "acct_destination"}
    stripe_api.succeed_intent("pi_test_1")
    reconcile_order_checkout(order)
    assert order.status == ExhibitionOrderStatus.PAID
    assert order.currency == "JPY"
    assert stripe_event.currency == "EUR"


def test_direct_card_retry_sca_and_verified_cancellation(stripe_event, stripe_api):
    order = make_order(stripe_event)
    with scopes_disabled():
        signature = card_public_config(stripe_event.get_payment_providers()["stripe"])["signature"]
    with pytest.raises(StripeCheckoutError):
        start_card_payment(order, "pm_test_card", "https://testserver/return", "bad")
    result = start_card_payment(order, "pm_test_card", "https://testserver/return", signature)
    assert result["client_secret"] == "pi_test_1_secret_test"
    stripe_api.intents["pi_test_1"]["status"] = "requires_action"
    assert start_card_payment(order, "", "https://testserver/return") == result
    assert len(stripe_api.intent_calls) == 1
    with pytest.raises(StripeCheckoutError):
        start_card_payment(order, "pm_another_card", "https://testserver/return", signature)
    reconcile_order_checkout(order)
    order.refresh_from_db()
    assert order.status == ExhibitionOrderStatus.PENDING
    reconcile_order_checkout(order, cancel=True)
    assert order.stripe_checkouts.get().state == State.EXPIRED
    assert not order.has_unresolved_stripe_checkout


def start_direct(order, method="pm_test_card"):
    with scopes_disabled():
        signature = card_public_config(order.event.get_payment_providers()["stripe"])["signature"]
    return start_card_payment(order, method, "https://testserver/return", signature)


@pytest.mark.parametrize("version", ["2024-11-20.acacia", "2026-09-30.endive"])
def test_direct_card_uses_correct_stripe_api_and_verifies_payment_method(stripe_event, stripe_api, version):
    with override_settings(STRIPE_API_VERSION=version):
        order = make_order(stripe_event)
        assert start_direct(order)["client_secret"] == "pi_test_1_secret_test"
        call = stripe_api.intent_calls[0]
        assert call["stripe_version"] == version
        if version >= "2026-09-30":
            assert "payment_method_types" not in call
            assert stripe_api.method_retrieves
            assert all(params["stripe_version"] == version for _, params in stripe_api.method_retrieves)
        else:
            assert call["payment_method_types"] == ["card"]
        stripe_api.succeed_intent("pi_test_1")
        reconcile_order_checkout(order)
        assert order.status == ExhibitionOrderStatus.PAID


@override_settings(STRIPE_API_VERSION="2026-09-30.endive")
def test_modern_api_rejects_non_card_before_creation_and_during_reconciliation(stripe_event, stripe_api):
    order = make_order(stripe_event)
    stripe_api.method_type = "sepa_debit"
    with pytest.raises(StripeCheckoutError):
        start_direct(order)
    assert not stripe_api.intent_calls
    assert not order.has_unresolved_stripe_checkout
    stripe_api.method_type = "card"
    start_direct(order)
    stripe_api.method_type = "sepa_debit"
    stripe_api.succeed_intent("pi_test_1")
    reconcile_order_checkout(order)
    assert order.status == ExhibitionOrderStatus.PENDING
    assert order.stripe_checkouts.filter(state=State.REVIEW).exists()


@pytest.mark.parametrize("entrypoint", ["return", "start"])
def test_declined_card_entrypoint_closes_verified_unpaid_attempt_and_allows_new_card(
    stripe_event, stripe_api, entrypoint
):
    order = make_order(stripe_event)
    start_direct(order)
    stripe_api.intents["pi_test_1"].update(status="requires_payment_method", payment_method=None)
    client = Client()
    if entrypoint == "return":
        response = client.get(order_url(order, "shop.order.stripe.return"))
    else:
        response = client.post(order_url(order, "shop.order.stripe.start"))
    assert response.status_code == 302
    assert order.stripe_checkouts.get().state == State.EXPIRED
    assert stripe_api.intent_cancellations == ["pi_test_1"]
    page = client.get(order_url(order)).content.decode()
    assert "Your card was declined" in page
    assert "exhibition-stripe-card" in page
    assert "Continue Stripe payment" not in page
    with scopes_disabled():
        signature = card_public_config(order.event.get_payment_providers()["stripe"])["signature"]
    response = client.post(
        order_url(order, "shop.order.stripe.start"),
        {
            "exhibition_stripe_payment_method_id": "pm_new_card",
            "exhibition_stripe_config_signature": signature,
        },
    )
    assert response.status_code == 200
    assert "pi_test_2_secret_test" in response.content.decode()


@pytest.mark.parametrize("result", ["succeeded", "processing"])
def test_declined_recovery_rechecks_cancel_race(stripe_event, stripe_api, result):
    order = make_order(stripe_event)
    start_direct(order)
    # The original card might complete a racing confirmation before cancellation.
    stripe_api.intents["pi_test_1"]["status"] = "requires_payment_method"
    stripe_api.intent_cancel_result = result
    client = Client()
    assert client.get(order_url(order, "shop.order.stripe.return")).status_code == 302
    order.refresh_from_db()
    if result == "succeeded":
        assert order.status == ExhibitionOrderStatus.PAID
        assert order.stripe_checkouts.get().state == State.PAID
    else:
        assert order.status == ExhibitionOrderStatus.PENDING
        assert order.has_unresolved_stripe_checkout
        with pytest.raises(StripeCheckoutError):
            start_direct(order, "pm_new_card")
    assert len(stripe_api.intent_calls) == 1


@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("condition", ["early", "incomplete", "account", "mismatch", "absent", "verified"])
def test_unknown_direct_intent_recovery_is_fail_closed(stripe_event, stripe_api, condition):
    order = make_order(stripe_event)
    stripe_api.intent_fail_after_create = condition in ("mismatch", "verified")
    stripe_api.intent_fail_before_create = not stripe_api.intent_fail_after_create
    with pytest.raises(StripeCheckoutError):
        start_direct(order)
    attempt = order.stripe_checkouts.get()
    assert not attempt.payment_intent
    attempt.created = timezone.now() - timedelta(hours=25 if condition == "early" else 49)
    attempt.save(update_fields=["created"])
    with pytest.raises(StripeCheckoutError):
        start_direct(order)
    attempt.refresh_from_db()
    assert attempt.state == State.REVIEW
    if condition == "incomplete":
        stripe_api.intent_list_responses = [stripe_list_page(has_more=True)]
    elif condition == "account":
        key = "sk_test_other_account"
        stripe_api.accounts[key] = "acct_changed"
        stripe_event.settings.set("payment_stripe_secret_key", key)
    elif condition in ("mismatch", "verified"):
        record = stripe_list_record(attempt, "pi_test_1", matching=True, session=False)
        # SDK objects still pass through the same evidence-validation path.
        stripe_api.intent_list_responses = [stripe.ListObject.construct_from(stripe_list_page([record]), "sk_test")]
        if condition == "mismatch":
            stripe_api.intents["pi_test_1"]["amount"] += 1
    elif condition == "absent":
        stripe_api.intent_list_responses = [stripe_list_page()]
    client = Client()
    client.force_login(organizer_user(stripe_event))
    endpoint = url(stripe_event, "orders.stripe_cancel", code=order.code)
    response = client.post(endpoint)
    assert response.status_code == 302 and not response.url.endswith(endpoint)
    order.refresh_from_db()
    attempt.refresh_from_db()
    if condition in ("absent", "verified"):
        assert attempt.state == (State.FAILED if condition == "absent" else State.EXPIRED)
        assert not order.has_unresolved_stripe_checkout
    else:
        assert attempt.state == State.REVIEW
        assert order.has_unresolved_stripe_checkout
        assert not stripe_api.intent_cancellations
        with pytest.raises(ExhibitionOrderStateError):
            order.change_payment_provider("manual")
    if condition in ("early", "account"):
        assert not stripe_api.list_calls
    assert len(stripe_api.intent_calls) == 1


@override_settings(STRIPE_API_VERSION="2026-09-30.endive")
@pytest.mark.parametrize(
    "method",
    [
        {"id": "pm_test_card", "type": "card", "livemode": False},
        {"id": "pm_test_other", "type": "card", "livemode": False},
        {"id": "pm_test_card", "type": "sepa_debit", "livemode": False},
    ],
)
def test_modern_api_validates_expanded_payment_method(stripe_event, stripe_api, method):
    order = make_order(stripe_event)
    start_direct(order)
    stripe_api.succeed_intent("pi_test_1")
    stripe_api.intents["pi_test_1"]["payment_method"] = method
    reconcile_order_checkout(order)
    if method["id"] == "pm_test_card" and method["type"] == "card":
        assert order.status == ExhibitionOrderStatus.PAID
    else:
        assert order.status == ExhibitionOrderStatus.PENDING
        assert order.stripe_checkouts.get().state == State.REVIEW
