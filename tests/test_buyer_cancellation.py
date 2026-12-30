from datetime import timedelta
from decimal import Decimal

import pytest
from bs4 import BeautifulSoup
from django.test import Client
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scopes_disabled
from eventyay.base.models import LogEntry
from eventyay.base.models.auth import User
from eventyay.base.reldate import RelativeDateWrapper

from exhibition.models import (
    LOG_ORDER_CANCELLED,
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitionQuota,
    ExhibitionStripeCheckout,
    ExhibitionStripeCheckoutState,
)
from exhibition.orders import place_exhibition_order

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _site_url(settings):
    settings.SITE_URL = "https://testserver"


def _url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


@pytest.fixture
def enabled_event(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        event.settings.set("payment_manual__enabled", True)
    return event


def _product(event, name="Booth", **kwargs):
    return ExhibitionProduct.objects.create(event=event, name={"en": name}, **kwargs)


def _order(event, *products, **kwargs):
    return place_exhibition_order(
        event,
        products,
        name="Ada",
        email="ada@example.com",
        payment_provider="manual",
        **kwargs,
    )


def _buyer_url(order, name="shop.order", **kwargs):
    return _url(order.event, name, code=order.code, secret=kwargs.pop("secret", order.secret), **kwargs)


def _organizer_client(event):
    with scopes_disabled():
        user = User.objects.create_user(email="organizer@example.com", password="secret", fullname="Organizer")
        team = event.organizer.teams.create(name="Organizers", all_events=True, can_change_event_settings=True)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


def test_organizer_can_disable_and_reenable_cancellation(enabled_event):
    event = enabled_event
    client = _organizer_client(event)
    with scopes_disabled():
        product = _product(event)
        assert product.allow_cancel is True
    url = _url(event, "products.edit", pk=product.pk)
    response = client.get(url)
    assert response.context["form"]["allow_cancel"].value() is True
    field = BeautifulSoup(response.content, "html.parser").select_one("#id_allow_cancel")
    assert field.find_parent("fieldset").legend.get_text(strip=True) == "Availability"
    data = {"name_0": "Booth", "purpose": "sponsorship", "price": "0.00", "active": "on", "includes_booth": "on"}

    assert client.post(url, data).status_code == 302
    with scopes_disabled():
        product.refresh_from_db()
        assert product.allow_cancel is False
    assert client.get(url).context["form"]["allow_cancel"].value() is False
    assert client.post(url, {**data, "allow_cancel": "on"}).status_code == 302
    with scopes_disabled():
        product.refresh_from_db()
        assert product.allow_cancel is True


@pytest.mark.parametrize(
    ("price", "paid", "requires_approval"),
    [("10.00", False, False), ("10.00", True, False), ("0.00", False, False), ("0.00", False, True)],
)
def test_buyer_can_cancel_allowed_order_and_release_capacity(enabled_event, price, paid, requires_approval):
    event = enabled_event
    with scopes_disabled():
        if paid:
            event.settings.set("cancel_allow_user_paid", True)
        product = _product(event, price=Decimal(price), require_approval=requires_approval)
        quota = ExhibitionQuota.objects.create(event=event, name="Booths", size=1)
        quota.products.add(product)
        order = _order(event, product, paid=paid)
        assert quota.count_used() == 1
    client = Client()
    url = _buyer_url(order, "shop.order.cancel")
    assert url in client.get(_buyer_url(order)).content.decode()
    confirmation = client.get(url)
    assert confirmation.status_code == 200
    if Decimal(price):
        assert "does not automatically refund payments" in confirmation.content.decode()
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status != ExhibitionOrderStatus.CANCELLED  # GET cannot cancel.
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.CANCELLED
        assert order.require_approval is False
        assert quota.count_used() == 0
        assert LogEntry.objects.filter(action_type=LOG_ORDER_CANCELLED, object_id=order.pk).count() == 1
        if order.organization_id:
            order.organization.refresh_from_db()
            assert not order.organization.active
    assert url not in client.get(_buyer_url(order)).content.decode()
    # Repeated or stale submissions cannot transition the order a second time.
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        assert LogEntry.objects.filter(action_type=LOG_ORDER_CANCELLED, object_id=order.pk).count() == 1


@pytest.mark.parametrize("as_addon", [False, True])
def test_buyer_is_blocked_if_any_product_disallows_cancellation(enabled_event, as_addon):
    event = enabled_event
    with scopes_disabled():
        base = _product(event, price=Decimal("10.00"))
        blocked = _product(event, "Non-cancelable package", allow_cancel=False, price=Decimal("5.00"))
        if as_addon:
            order = _order(event, base, check_availability=False, addons=[(0, blocked, blocked.price)])
        else:
            order = _order(event, base, blocked)
    client = Client()
    url = _buyer_url(order, "shop.order.cancel")
    content = client.get(_buyer_url(order)).content.decode()
    assert url not in content
    assert "contains a product that cannot be canceled by buyers" in content
    assert client.get(url).url == _buyer_url(order)
    assert client.post(url, follow=True).status_code == 200
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PENDING
        assert not LogEntry.objects.filter(action_type=LOG_ORDER_CANCELLED, object_id=order.pk).exists()

    # The organizer still has full cancellation access.
    organizer = _organizer_client(event)
    assert organizer.post(_url(event, "orders.cancel", code=order.code)).status_code == 302
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.CANCELLED


def test_stale_confirmation_is_rechecked_on_post(enabled_event):
    event = enabled_event
    with scopes_disabled():
        product = _product(event, price=Decimal("10.00"))
        order = _order(event, product)
    client = Client()
    url = _buyer_url(order, "shop.order.cancel")
    assert client.get(url).status_code == 200
    with scopes_disabled():
        product.allow_cancel = False
        product.save(update_fields=["allow_cancel"])
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PENDING


def test_cancel_requires_the_order_secret_and_csrf_token(enabled_event):
    event = enabled_event
    with scopes_disabled():
        product = _product(event, price=Decimal("10.00"))
        order = _order(event, product)
    client = Client()
    wrong_url = _buyer_url(order, "shop.order.cancel", secret="wrong")
    assert client.get(wrong_url).status_code == 404
    assert client.post(wrong_url).status_code == 404
    client = Client(enforce_csrf_checks=True)
    assert client.post(_buyer_url(order, "shop.order.cancel")).status_code == 403
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PENDING


def test_expired_order_cannot_be_canceled_by_buyer(enabled_event):
    event = enabled_event
    with scopes_disabled():
        product = _product(event, price=Decimal("10.00"))
        order = _order(event, product)
        order.expire()
    client = Client()
    url = _buyer_url(order, "shop.order.cancel")
    assert url not in client.get(_buyer_url(order)).content.decode()
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.EXPIRED


def test_positive_paid_order_requires_explicit_event_enablement(enabled_event):
    event = enabled_event
    with scopes_disabled():
        product = _product(event, price=Decimal("10.00"))
        order = _order(event, product, paid=True)
        assert not event.settings.cancel_allow_user_paid
    client = Client()
    url = _buyer_url(order, "shop.order.cancel")
    assert url not in client.get(_buyer_url(order)).content.decode()
    assert client.get(url).url == _buyer_url(order)
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PAID
        event.settings.set("cancel_allow_user_paid", True)
        event.settings.set("cancel_allow_user", False)
    # The paid rule is independent of the unpaid rule, as it is for tickets.
    assert url in client.get(_buyer_url(order)).content.decode()
    assert client.get(url).status_code == 200
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.CANCELLED


@pytest.mark.parametrize("price", ["0.00", "10.00"])
def test_unpaid_and_free_orders_obey_unpaid_event_setting(enabled_event, price):
    event = enabled_event
    with scopes_disabled():
        product = _product(event, price=Decimal(price))
        order = _order(event, product)
        status = order.status
        event.settings.set("cancel_allow_user", False)
        event.settings.set("cancel_allow_user_paid", True)
    client = Client()
    url = _buyer_url(order, "shop.order.cancel")
    assert url not in client.get(_buyer_url(order)).content.decode()
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == status


@pytest.mark.parametrize(
    ("price", "paid", "setting"),
    [
        ("10.00", False, "cancel_allow_user_until"),
        ("0.00", False, "cancel_allow_user_until"),
        ("10.00", True, "cancel_allow_user_paid_until"),
    ],
)
def test_order_cancellation_uses_matching_event_deadline(enabled_event, price, paid, setting):
    event = enabled_event
    with scopes_disabled():
        product = _product(event, price=Decimal(price))
        order = _order(event, product, paid=paid)
        status = order.status
        event.settings.set("cancel_allow_user_paid", True)
        event.settings.set(setting, RelativeDateWrapper(now() + timedelta(days=1)))
    client = Client()
    url = _buyer_url(order, "shop.order.cancel")
    assert client.get(url).status_code == 200
    with scopes_disabled():
        event.settings.set(setting, RelativeDateWrapper(now() - timedelta(days=1)))
    assert url not in client.get(_buyer_url(order)).content.decode()
    # The deadline is also checked at POST, after the confirmation page was loaded.
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == status


def test_event_approval_requirement_does_not_allow_immediate_buyer_cancellation(enabled_event):
    event = enabled_event
    with scopes_disabled():
        product = _product(event, price=Decimal("10.00"))
        order = _order(event, product, paid=True)
        event.settings.set("cancel_allow_user_paid", True)
    client = Client()
    url = _buyer_url(order, "shop.order.cancel")
    assert client.get(url).status_code == 200
    with scopes_disabled():
        event.settings.set("cancel_allow_user_paid_require_approval", True)
    content = client.get(_buyer_url(order)).content.decode()
    assert url not in content
    assert "Cancellation of this order requires organizer approval" in content
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PAID
    organizer = _organizer_client(event)
    assert organizer.post(_url(event, "orders.cancel", code=order.code)).status_code == 302
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.CANCELLED


@pytest.mark.parametrize("state", [ExhibitionStripeCheckoutState.OPEN, ExhibitionStripeCheckoutState.REVIEW])
def test_buyer_cancellation_waits_for_stripe_resolution(enabled_event, state):
    event = enabled_event
    with scopes_disabled():
        product = _product(event, price=Decimal("10.00"))
        order = _order(event, product)
    client = Client()
    url = _buyer_url(order, "shop.order.cancel")
    assert client.get(url).status_code == 200
    with scopes_disabled():
        checkout = ExhibitionStripeCheckout.objects.create(
            order=order,
            state=state,
            amount_minor=1000,
            currency=order.currency,
            stripe_api_account="acct_test",
            livemode=False,
            success_url="https://testserver/success",
            cancel_url="https://testserver/cancel",
        )
    assert url not in client.get(_buyer_url(order)).content.decode()
    assert client.get(url).url == _buyer_url(order)
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.PENDING
        assert not LogEntry.objects.filter(action_type=LOG_ORDER_CANCELLED, object_id=order.pk).exists()
        checkout.state = ExhibitionStripeCheckoutState.EXPIRED
        checkout.save(update_fields=["state"])
    assert client.get(url).status_code == 200
    assert client.post(url).url == _buyer_url(order)
    with scopes_disabled():
        order.refresh_from_db()
        assert order.status == ExhibitionOrderStatus.CANCELLED
