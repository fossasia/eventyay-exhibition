import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest
from django.apps import apps
from django.db import close_old_connections, connection, connections
from django.test import Client, override_settings
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scopes_disabled
from eventyay.base.models import Event, LogEntry
from eventyay.base.models.auth import User

from exhibition.models import (
    LOG_ORDER_REFUND_CANCELLED,
    LOG_ORDER_REFUND_CREATED,
    LOG_ORDER_REFUND_DONE,
    ExhibitionOrder,
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitionQuota,
    ExhibitionRefundState,
)
from exhibition.orders import place_exhibition_order
from exhibition.refunds import (
    ExhibitionRefundError,
    cancel_pending_refund,
    complete_external_refund,
    refund_summary,
    start_refund,
)


def _order(event, *, price="100.00", paid=True, provider="manual", quota=False, **kwargs):
    event.settings.set("payment_manual__enabled", True)
    product = ExhibitionProduct.objects.create(event=event, name={"en": "Booth"}, price=Decimal(price))
    if quota:
        quota_obj = ExhibitionQuota.objects.create(event=event, name="Booths", size=1)
        quota_obj.products.add(product)
    return place_exhibition_order(
        event,
        [product],
        name="Ada Lovelace",
        email="ada@example.com",
        organization_name="Acme Inc",
        payment_provider=provider,
        payment_reference="PAY-1",
        paid=paid,
        check_availability=False,
        **kwargs,
    )


def _refund(order, *, mode="full", amount=None, request_id=None, expected_available=None, cancel=False):
    return start_refund(
        order,
        request_id=request_id or uuid.uuid4(),
        mode=mode,
        amount=amount,
        expected_available=refund_summary(order)["available"] if expected_available is None else expected_available,
        cancel_order=cancel,
        comment="Internal reason",
    )


def _client(event, email="manager@example.com", **permissions):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save(update_fields=["plugins"])
        user = User.objects.create_user(email=email, password="secret", fullname="Organizer", locale="en")
        team = event.organizer.teams.create(name=email, all_events=True, **permissions)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


def _url(event, name, order, **extra):
    return reverse(
        f"plugins:exhibition:orders.{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, "code": order.code, **extra},
    )


@pytest.mark.django_db
def test_partial_and_remaining_full_refunds_keep_order_and_original_payment(event):
    with scopes_disabled():
        event.settings.set("refund_original_method", False)
        event.settings.set("refund_specific_methods", False)
        event.settings.set("refund_methods", [])
        assert not event.allows_refund("manual")
        order = _order(event, quota=True)
        product = order.positions.get().product
        organization = order.organization
        refund = _refund(order, mode="partial", amount=Decimal("35.00"))
        assert refund.state == ExhibitionRefundState.PENDING
        assert refund.original_provider == "manual"
        assert refund.original_payment_reference == "PAY-1"
        assert refund.currency == order.currency
        assert refund_summary(order) == {
            "paid": Decimal("100"),
            "refunded": Decimal("0"),
            "pending": Decimal("35"),
            "net_paid": Decimal("100"),
            "available": Decimal("65"),
        }

        with pytest.raises(ExhibitionRefundError, match="already been returned"):
            complete_external_refund(refund, confirmed=False)
        complete_external_refund(refund, confirmed=True, reference="REF-1")
        refund.refresh_from_db()
        assert refund.state == ExhibitionRefundState.DONE
        assert refund.execution_date is not None
        assert refund.reference == "REF-1"
        assert refund_summary(order)["net_paid"] == Decimal("65")

        full = _refund(order)
        assert full.amount == Decimal("65")
        assert refund_summary(order)["available"] == 0
        complete_external_refund(full, confirmed=True)
        with pytest.raises(ExhibitionRefundError, match="no refundable"):
            _refund(order)

        # Refunds adjust the payment history but do not alter the commercial
        # entitlement unless cancellation is chosen explicitly.
        order.refresh_from_db()
        organization.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PAID
        assert order.total == Decimal("100")
        assert order.payment_date is not None
        assert organization.active
        assert product.remaining_capacity() == 0
        assert refund_summary(order)["net_paid"] == 0


@pytest.mark.django_db
def test_refund_cancellation_releases_reservation_and_completion_is_idempotent(event):
    with scopes_disabled():
        order = _order(event)
        refund = _refund(order, mode="partial", amount=Decimal("20"))
        cancel_pending_refund(refund)
        cancel_pending_refund(refund)
        assert refund_summary(order)["available"] == Decimal("100")
        with pytest.raises(ExhibitionRefundError, match="no longer pending"):
            complete_external_refund(refund, confirmed=True)

        refund = _refund(order)
        complete_external_refund(refund, confirmed=True, reference="ORIGINAL")
        complete_external_refund(refund, confirmed=True, reference="DO NOT OVERWRITE")
        refund.refresh_from_db()
        assert refund.reference == "ORIGINAL"
        with pytest.raises(ExhibitionRefundError, match="no longer pending"):
            cancel_pending_refund(refund)
        assert LogEntry.objects.filter(object_id=order.pk, action_type=LOG_ORDER_REFUND_CANCELLED).count() == 1
        assert LogEntry.objects.filter(object_id=order.pk, action_type=LOG_ORDER_REFUND_DONE).count() == 1


@pytest.mark.django_db
def test_refund_cancel_order_reuses_cancellation_and_does_not_reactivate_if_refund_cancelled(event):
    with scopes_disabled():
        order = _order(event, quota=True)
        product = order.positions.get().product
        organization = order.organization
        request_id = uuid.uuid4()
        refund = _refund(order, request_id=request_id, cancel=True)
        order.refresh_from_db()
        organization.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.CANCELLED
        assert not organization.active
        assert product.remaining_capacity() == 1

        # A repeated submission must not create another refund or cancel again.
        duplicate = _refund(order, request_id=request_id, cancel=True, expected_available=Decimal("100"))
        assert duplicate.pk == refund.pk
        assert order.refunds.count() == 1

        cancel_pending_refund(refund)
        order.refresh_from_db()
        organization.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.CANCELLED
        assert not organization.active
        assert product.remaining_capacity() == 1
        # Paid then cancelled orders remain eligible for refund.
        later = _refund(order)
        assert later.amount == Decimal("100")


@pytest.mark.django_db
def test_cancel_without_refund_keeps_payment_refundable_and_historical_provider(event):
    with scopes_disabled():
        order = _order(event, provider="banktransfer")
        original_currency = order.currency
        order.cancel()
        event.currency = "USD" if original_currency != "USD" else "EUR"
        event.save(update_fields=["currency"])
        assert order.refunds.count() == 0
        refund = _refund(order)
        assert refund.original_provider == "banktransfer"
        assert refund.currency == original_currency


@pytest.mark.django_db
@pytest.mark.parametrize(
    "price,paid,cancel", [("0.00", True, False), ("100.00", False, False), ("100.00", False, True)]
)
def test_unpaid_and_free_orders_are_not_refundable(event, price, paid, cancel):
    with scopes_disabled():
        order = _order(event, price=price, paid=paid)
        if cancel:
            order.cancel()
        with pytest.raises(ExhibitionRefundError, match="no refundable"):
            _refund(order)


@pytest.mark.django_db
@pytest.mark.parametrize("amount", [Decimal("0"), Decimal("-1"), Decimal("100.01"), Decimal("0.001"), Decimal("NaN")])
def test_invalid_amount_does_not_create_refund(event, amount):
    with scopes_disabled():
        order = _order(event)
        with pytest.raises(ExhibitionRefundError):
            _refund(order, mode="partial", amount=amount)
        assert not order.refunds.exists()


@pytest.mark.django_db
def test_stale_refundable_amount_fails_without_consuming_another_amount(event):
    with scopes_disabled():
        order = _order(event)
        _refund(order, mode="partial", amount=Decimal("20"))
        with pytest.raises(ExhibitionRefundError, match="has changed"):
            _refund(order, expected_available=Decimal("100"))
        assert order.refunds.count() == 1


@pytest.mark.django_db
def test_cancel_and_refund_is_atomic_if_order_cancellation_fails(event, monkeypatch):
    with scopes_disabled():
        order = _order(event)

        def fail_cancel(*args, **kwargs):
            raise RuntimeError("simulated cancellation failure")

        monkeypatch.setattr(ExhibitionOrder, "cancel", fail_cancel)
        with pytest.raises(RuntimeError):
            _refund(order, cancel=True)
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PAID
        assert order.refunds.count() == 0
        assert not LogEntry.objects.filter(object_id=order.pk, action_type=LOG_ORDER_REFUND_CREATED).exists()


@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
def test_concurrent_refunds_cannot_over_allocate_the_payment(event):
    if connection.vendor != "postgresql":
        pytest.skip("Requires row-level locks")
    with scopes_disabled():
        order = _order(event)
        order_pk = order.pk
    barrier = Barrier(2)

    def attempt():
        close_old_connections()
        try:
            with scopes_disabled():
                current = ExhibitionOrder.objects.get(pk=order_pk)
                barrier.wait(timeout=10)
                try:
                    _refund(current, mode="partial", amount=Decimal("70"), expected_available=Decimal("100"))
                except ExhibitionRefundError:
                    return False
                return True
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(results) == [False, True]
    with scopes_disabled():
        order.refresh_from_db()
        assert refund_summary(order)["available"] == Decimal("30")
        assert order.refunds.count() == 1


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_refund_workflow_ui_and_history(event):
    client = _client(event, can_change_orders=True, can_view_orders=True)
    with scopes_disabled():
        order = _order(event)
    detail_url = _url(event, "detail", order)
    start_url = _url(event, "refund.start", order)
    cancel_url = _url(event, "cancel", order)
    assert start_url in client.get(detail_url).content.decode()
    cancel_page = client.get(cancel_url).content.decode()
    assert "Cancel without refund" in cancel_page
    assert f"{start_url}?cancel=1" in cancel_page
    response = client.get(f"{start_url}?cancel=1")
    assert response.status_code == 200
    assert response.context["form"].initial["action"] == "cancel"
    request_id = response.context["form"].initial["request_id"]
    post = {
        "request_id": str(request_id),
        "mode": "partial",
        "partial_amount": "20",
        "expected_available": "100",
        "action": "cancel",
        "method": "manual",
        "comment": "Internal reason",
    }
    assert client.post(start_url, post).status_code == 302
    # Repeating the same form submission after cancellation is idempotent.
    assert client.post(start_url, post).status_code == 302
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.CANCELLED
        refund = order.refunds.get()
        assert refund.state == ExhibitionRefundState.PENDING
    done_url = _url(event, "refund.done", order, refund=refund.pk)
    abort_url = _url(event, "refund.cancel", order, refund=refund.pk)
    history = client.get(detail_url).content.decode()
    assert done_url in history and abort_url in history
    assert "Internal reason" in history
    assert client.get(done_url).status_code == 200
    assert client.post(done_url, {"reference": "REF-2"}).status_code == 200
    assert client.post(done_url, {"reference": "REF-2", "confirmed": "on"}).status_code == 302
    with scopes_disabled():
        refund.refresh_from_db()
        assert refund.state == ExhibitionRefundState.DONE
        assert refund.reference == "REF-2"
        assert order.refunds.count() == 1
    history = client.get(detail_url).content.decode()
    assert "REF-2" in history
    assert done_url not in history and abort_url not in history

    buyer_url = reverse(
        "plugins:exhibition:shop.order",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, "code": order.code, "secret": order.secret},
    )
    buyer_response = Client().get(buyer_url)
    assert buyer_response.status_code == 200
    buyer_html = buyer_response.content.decode()
    assert "Refunded amount:" in buyer_html
    assert "Internal reason" not in buyer_html
    assert "REF-2" not in buyer_html


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_view_only_and_other_event_permissions_and_csrf(event):
    manager = _client(event, can_change_orders=True, can_view_orders=True)
    viewer = _client(event, email="viewer@example.com", can_view_orders=True)
    with scopes_disabled():
        order = _order(event)
        refund = _refund(order, mode="partial", amount=Decimal("10"))
        other_event = Event.objects.create(
            organizer=event.organizer,
            name="Other Event",
            slug="other-event",
            live=True,
            date_from=now(),
        )
        other = _order(other_event)
        other_refund = _refund(other)
    start_url = _url(event, "refund.start", order)
    done_url = _url(event, "refund.done", order, refund=refund.pk)
    abort_url = _url(event, "refund.cancel", order, refund=refund.pk)
    detail = viewer.get(_url(event, "detail", order))
    assert detail.status_code == 200
    assert start_url not in detail.content.decode()
    for url in [start_url, done_url, abort_url]:
        assert viewer.get(url).status_code == 403
        assert viewer.post(url).status_code == 403
    assert manager.get(_url(event, "refund.done", order, refund=other_refund.pk)).status_code == 404
    assert manager.get(_url(event, "refund.start", other)).status_code == 404
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.cookies.update(manager.cookies)
    assert csrf_client.post(done_url, {"confirmed": "on"}).status_code == 403
    with scopes_disabled():
        refund.refresh_from_db()
        assert refund.state == ExhibitionRefundState.PENDING


@pytest.mark.django_db
def test_manual_refund_uses_historical_zero_decimal_currency(event):
    with scopes_disabled():
        event.currency = "JPY"
        event.save(update_fields=["currency"])
        order = _order(event, price="1000")
        event.currency = "EUR"
        event.save(update_fields=["currency"])
        with pytest.raises(ExhibitionRefundError, match="currency precision"):
            _refund(order, mode="partial", amount=Decimal("200.10"))
        refund = _refund(order, mode="partial", amount=Decimal("200"))
        assert refund.currency == "JPY"
        assert refund_summary(order)["available"] == Decimal("800")
