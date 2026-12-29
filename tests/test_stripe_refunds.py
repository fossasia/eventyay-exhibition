"""Provider tests run against the verified Stripe checkout model after #440 lands."""

import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import stripe
from django.apps import apps
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from django_scopes import scopes_disabled
from eventyay.base.models.auth import User

from exhibition.models import ExhibitionOrderStatus, ExhibitionProduct, ExhibitionRefundState
from exhibition.orders import place_exhibition_order
from exhibition.refunds import (
    ExhibitionRefundError,
    cancel_pending_refund,
    complete_external_refund,
    refund_summary,
    start_refund,
)
from exhibition.stripe_refunds import check_stripe_refund, stripe_refund_available


@pytest.fixture
def stripe_payment(event, monkeypatch):
    try:
        checkout_model = apps.get_model("exhibition", "ExhibitionStripeCheckout")
    except LookupError:
        pytest.skip("Verified Exhibition Stripe Checkout is introduced by #440")
    from exhibition import stripe_payments

    with scopes_disabled():
        event.currency = "EUR"
        event.save(update_fields=["currency"])
        event.settings.set("payment_manual__enabled", True)
        product = ExhibitionProduct.objects.create(event=event, name={"en": "Booth"}, price=Decimal("100"))
        order = place_exhibition_order(
            event,
            [product],
            name="Ada",
            email="ada@example.com",
            organization_name="Acme",
            payment_provider="stripe",
            payment_reference="pi_verified",
            paid=True,
            check_availability=False,
        )
        attempt = checkout_model.objects.create(
            order=order,
            state="paid",
            session_id="cs_test_verified",
            payment_intent="pi_verified",
            currency=order.currency,
            amount_minor=10000,
            stripe_account="acct_original",
            stripe_destination="acct_destination",
            livemode=False,
            success_url="https://example.test/success",
            cancel_url="https://example.test/cancel",
        )
    config = Mock(return_value={"api_key": "sk_test_only_mock", "stripe_account": "acct_original"})
    monkeypatch.setattr(stripe_payments, "_config_for_attempt", config)
    return order, attempt, config


def _start(order):
    return start_refund(
        order,
        request_id=uuid.uuid4(),
        mode="partial",
        amount=Decimal("35"),
        expected_available=Decimal("100"),
        method="stripe",
    )


def _response(refund, *, state="pending", **overrides):
    return {
        "id": "re_verified",
        "payment_intent": "pi_verified",
        "amount": 3500,
        "currency": "eur",
        "metadata": {"exhibition_refund": str(refund.request_id), "exhibition_order": str(refund.order_id)},
        "object": "refund",
        "status": state,
        **overrides,
    }


@pytest.mark.django_db
def test_stripe_refund_stays_pending_until_verified_and_retrieves_existing_refund(stripe_payment, monkeypatch):
    order, attempt, config = stripe_payment
    with scopes_disabled():
        assert stripe_refund_available(order)
        refund = _start(order)
        create = Mock(return_value=stripe.Refund.construct_from(_response(refund), "sk_test_only_mock"))
        retrieve = Mock(return_value=_response(refund, state="succeeded"))
        monkeypatch.setattr("stripe.Refund.create", create)
        monkeypatch.setattr("stripe.Refund.retrieve", retrieve)
        assert check_stripe_refund(refund).state == ExhibitionRefundState.PENDING
        refund.refresh_from_db()
        assert refund.provider_refund_id == "re_verified"
        assert refund_summary(order)["available"] == Decimal("65")
        assert refund_summary(order)["refunded"] == 0
        create.assert_called_once_with(
            payment_intent=attempt.payment_intent,
            amount=3500,
            metadata=_response(refund)["metadata"],
            idempotency_key=f"exhibition-refund-{refund.pk}-{refund.request_id}",
            api_key="sk_test_only_mock",
            stripe_account="acct_original",
            reverse_transfer=True,
        )
        with pytest.raises(ExhibitionRefundError):
            complete_external_refund(refund, confirmed=True)
        with pytest.raises(ExhibitionRefundError):
            cancel_pending_refund(refund)
        assert check_stripe_refund(refund).state == ExhibitionRefundState.DONE
        assert check_stripe_refund(refund).state == ExhibitionRefundState.DONE
        retrieve.assert_called_once_with("re_verified", api_key="sk_test_only_mock", stripe_account="acct_original")
        assert create.call_count == 1
        assert refund_summary(order)["refunded"] == Decimal("35")
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PAID
        assert order.payment_reference == "pi_verified"
        assert config.call_args.args[0].pk == attempt.pk


@pytest.mark.django_db
@pytest.mark.parametrize("overrides", [{"object": "charge"}, {"livemode": True}, {"currency": "usd"}])
def test_unexpected_refund_evidence_keeps_reservation(stripe_payment, monkeypatch, overrides):
    order, _, _ = stripe_payment
    with scopes_disabled():
        refund = _start(order)
        result = _response(refund, state="succeeded", **overrides)
        monkeypatch.setattr(stripe.Refund, "create", Mock(return_value=result))
        with pytest.raises(ExhibitionRefundError):
            check_stripe_refund(refund)
        refund.refresh_from_db()
        assert refund.state == ExhibitionRefundState.PENDING
        assert refund_summary(order)["available"] == Decimal("65")


@pytest.mark.django_db
def test_stripe_refund_timeout_and_mismatched_result_do_not_release_reservation(stripe_payment, monkeypatch):
    order, _, _ = stripe_payment
    with scopes_disabled():
        refund = _start(order)
        create = Mock(
            side_effect=[ConnectionError(), _response(refund, amount=3600), _response(refund, state="failed")]
        )
        monkeypatch.setattr("stripe.Refund.create", create)
        with pytest.raises(ExhibitionRefundError, match="remains pending"):
            check_stripe_refund(refund)
        with pytest.raises(ExhibitionRefundError, match="unexpected result"):
            check_stripe_refund(refund)
        refund.refresh_from_db()
        assert refund.state == ExhibitionRefundState.PENDING
        assert not refund.provider_refund_id
        assert refund_summary(order)["available"] == Decimal("65")
        assert check_stripe_refund(refund).state == ExhibitionRefundState.FAILED
        assert refund_summary(order)["available"] == Decimal("100")
        assert len({call.kwargs["idempotency_key"] for call in create.call_args_list}) == 1
        assert refund_summary(order)["refunded"] == 0


@pytest.mark.django_db
def test_stripe_refund_never_recreates_an_old_uncertain_transfer(stripe_payment, monkeypatch):
    order, _, _ = stripe_payment
    with scopes_disabled():
        refund = _start(order)
        refund.provider_started_at = timezone.now() - timedelta(hours=24)
        refund.save(update_fields=["provider_started_at"])
        create = Mock()
        monkeypatch.setattr("stripe.Refund.create", create)
        listed = Mock(return_value=SimpleNamespace(auto_paging_iter=lambda: iter([])))
        monkeypatch.setattr("stripe.Refund.list", listed)
        with pytest.raises(ExhibitionRefundError, match="Keep it pending"):
            check_stripe_refund(refund)
        create.assert_not_called()
        assert refund_summary(order)["available"] == Decimal("65")
        listed.return_value = SimpleNamespace(auto_paging_iter=lambda: iter([_response(refund, state="succeeded")]))
        assert check_stripe_refund(refund).state == ExhibitionRefundState.DONE
        create.assert_not_called()


@pytest.mark.django_db
def test_stripe_refund_requires_verified_paid_checkout_and_original_configuration(stripe_payment, monkeypatch):
    from exhibition.stripe_payments import StripeCheckoutError

    order, attempt, config = stripe_payment
    create = Mock()
    monkeypatch.setattr("stripe.Refund.create", create)
    with scopes_disabled():
        attempt.amount_minor = 9999
        attempt.save(update_fields=["amount_minor"])
        assert not stripe_refund_available(order)
        with pytest.raises(ExhibitionRefundError, match="not available"):
            _start(order)
        assert order.refunds.count() == 0
        attempt.amount_minor = 10000
        attempt.save(update_fields=["amount_minor"])
        refund = _start(order)
        config.side_effect = StripeCheckoutError("Different account")
        with pytest.raises(ExhibitionRefundError, match="original Stripe account"):
            check_stripe_refund(refund)
        create.assert_not_called()
        assert refund_summary(order)["available"] == Decimal("65")


@pytest.mark.django_db
def test_stripe_refund_uses_historical_zero_decimal_currency_after_event_currency_changes(stripe_payment, monkeypatch):
    order, attempt, _ = stripe_payment
    with scopes_disabled():
        # Represent a verified JPY order originally placed before the event's
        # current currency changed. Never use event.currency for the refund.
        order.currency = "JPY"
        order.total = Decimal("1000")
        order.save(update_fields=["currency", "total"])
        order.positions.update(price=Decimal("1000"))
        attempt.currency = "JPY"
        attempt.amount_minor = 1000
        attempt.save(update_fields=["currency", "amount_minor"])
        assert order.event.currency == "EUR"
        refund = start_refund(
            order,
            request_id=uuid.uuid4(),
            mode="partial",
            amount=Decimal("200"),
            expected_available=Decimal("1000"),
            method="stripe",
        )
        create = Mock(return_value=_response(refund, state="succeeded", amount=200, currency="jpy"))
        monkeypatch.setattr("stripe.Refund.create", create)
        assert check_stripe_refund(refund).state == ExhibitionRefundState.DONE
        assert create.call_args.kwargs["amount"] == 200
        assert refund.currency == "JPY"
        assert refund_summary(order)["available"] == Decimal("800")


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_stripe_refund_organizer_ui_submits_and_checks_provider_refund(stripe_payment, monkeypatch):
    order, _, _ = stripe_payment
    event = order.event
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save(update_fields=["plugins"])
        user = User.objects.create_user(email="manager@example.com", password="secret", fullname="Manager", locale="en")
        team = event.organizer.teams.create(name="Managers", all_events=True, can_change_event_settings=True)
        team.members.add(user)
    client = Client()
    client.force_login(user)

    def url(name, **extra):
        return reverse(
            f"plugins:exhibition:orders.{name}",
            kwargs={"organizer": event.organizer.slug, "event": event.slug, "code": order.code, **extra},
        )

    response = client.get(url("refund.start"))
    assert response.status_code == 200
    assert "Refund to original payment method (Stripe)" in response.content.decode()
    assert response.context["form"].initial["method"] == "stripe"
    request_id = response.context["form"].initial["request_id"]
    create = Mock(
        side_effect=lambda **kwargs: {
            "id": "re_verified",
            "payment_intent": kwargs["payment_intent"],
            "amount": kwargs["amount"],
            "metadata": kwargs["metadata"],
            "currency": "eur",
            "object": "refund",
            "status": "pending",
        }
    )
    monkeypatch.setattr("stripe.Refund.create", create)
    assert (
        client.post(
            url("refund.start"),
            {
                "request_id": str(request_id),
                "mode": "partial",
                "partial_amount": "35",
                "expected_available": "100",
                "action": "keep",
                "method": "stripe",
                "comment": "Internal reason",
            },
        ).status_code
        == 302
    )
    with scopes_disabled():
        refund = order.refunds.get()
        assert refund.state == ExhibitionRefundState.PENDING
    check_url = url("refund.check", refund=refund.pk)
    detail = client.get(url("detail")).content.decode()
    assert check_url in detail
    assert url("refund.done", refund=refund.pk) not in detail
    assert url("refund.cancel", refund=refund.pk) not in detail
    assert client.get(check_url).status_code == 200
    retrieve = Mock(return_value=_response(refund, state="succeeded"))
    monkeypatch.setattr("stripe.Refund.retrieve", retrieve)
    assert client.post(check_url).status_code == 302
    with scopes_disabled():
        refund.refresh_from_db()
        assert refund.state == ExhibitionRefundState.DONE
    assert check_url not in client.get(url("detail")).content.decode()
    create.assert_called_once()
    retrieve.assert_called_once()
