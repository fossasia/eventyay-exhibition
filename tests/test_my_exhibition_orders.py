from decimal import Decimal

import pytest
from allauth.account.models import EmailAddress
from django.contrib.sessions.backends.db import SessionStore
from django.test import Client, RequestFactory
from django.urls import resolve, reverse
from django_scopes import scopes_disabled
from eventyay.base.models import Event
from eventyay.base.models.auth import User
from eventyay.eventyay_common.navigation import get_global_navigation

from exhibition.models import (
    ExhibitionOrder,
    ExhibitionOrderPosition,
    ExhibitionOrderStatus,
    ExhibitionProduct,
    get_exhibition_currency,
)
from exhibition.orders import place_exhibition_order
from exhibition.signals import (
    exhibition_orders_nav_global,
    exhibition_orders_user_dashboard_link,
    exhibition_orders_user_menu_item,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def site_settings(settings):
    settings.SITE_URL = "https://testserver"
    settings.DEBUG = True
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()


def _nav_request(url_name, user):
    path = reverse(url_name)
    request = RequestFactory().get(path)
    request.user = user
    request.session = SessionStore()
    request.resolver_match = resolve(path)
    return request


def _user(email, *, verified=True):
    user = User.objects.create_user(email=email, password="pw")
    EmailAddress.objects.create(user=user, email=email, verified=verified, primary=True)
    return user


def _order(event, account=None, **kwargs):
    return ExhibitionOrder.objects.create(
        event=event,
        account=account,
        name="Sample Buyer",
        email="buyer@example.invalid",
        currency="EUR",
        total=Decimal("12.00"),
        **kwargs,
    )


def _url(event=None, name="my_exhibition_purchases", **kwargs):
    if event:
        kwargs.update(organizer=event.organizer.slug, event=event.slug)
    return reverse(f"plugins:exhibition:{name}", kwargs=kwargs)


def _event_enabled(event):
    event.plugins = "exhibition"
    event.save(update_fields=["plugins"])


def _order_url(order, name="shop.order", secret=None):
    return _url(order.event, name, code=order.code, secret=secret or order.secret)


def _client(user=None):
    client = Client()
    if user:
        client.force_login(user)
    return client


def test_authenticated_checkout_links_order_to_the_authenticated_account(event):
    with scopes_disabled():
        _event_enabled(event)
        user = _user("signed-in@example.invalid")
        product = ExhibitionProduct.objects.create(event=event, name="Free sponsorship", price=Decimal("0"))
    client = _client(user)
    client.post(_url(event, "shop"), {"currency": get_exhibition_currency(event), "product": [product.pk]})
    response = client.post(
        _url(event, "shop.checkout.details"),
        {"name": "Buyer", "organization_name": "Example", "email": "different@example.invalid"},
    )
    assert response.url == _url(event, "shop.checkout.confirm")
    response = client.post(_url(event, "shop.checkout.confirm"))
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=event)
        assert order.account_id == user.pk
        assert order.status == ExhibitionOrderStatus.PAID
        assert order.email == "different@example.invalid"
    assert response.url.startswith(_order_url(order))
    response = client.get(_url())
    assert response.status_code == 200
    assert order.code in response.content.decode()


def test_only_explicitly_linked_orders_appear_even_when_contact_email_matches(event):
    with scopes_disabled():
        owner = _user("buyer@example.invalid", verified=False)
        other = _user("other@example.invalid")
        mine = _order(event, owner)
        theirs = _order(event, other)
        guest = _order(event)
    response = _client(owner).get(_url())
    html = response.content.decode()
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert mine.code in html and mine.secret in html
    for order in (theirs, guest):
        assert order.code not in html and order.secret not in html
    assert _client().get(_url()).status_code == 302


def test_guest_order_claim_requires_login_valid_secret_and_post(event):
    with scopes_disabled():
        _event_enabled(event)
        user = _user("buyer@example.invalid")
        guest = _order(event)
    valid = _order_url(guest, "shop.order.claim")
    invalid = _order_url(guest, "shop.order.claim", secret="incorrect")
    assert _client().get(_order_url(guest)).status_code == 200
    assert _client().post(valid).status_code == 404
    client = _client(user)
    assert client.get(valid).status_code == 405
    assert client.post(invalid).status_code == 404
    with scopes_disabled():
        guest.refresh_from_db()
        assert guest.account_id is None
    # Claiming uses POST with Django's existing CSRF middleware.
    enforcing_client = Client(enforce_csrf_checks=True)
    enforcing_client.force_login(user)
    assert enforcing_client.post(valid).status_code == 403

    assert "Add to my account" in client.get(_order_url(guest)).content.decode()
    assert client.post(valid).url == _url()
    with scopes_disabled():
        guest.refresh_from_db()
        assert guest.account_id == user.pk
    assert guest.secret in client.get(_url()).content.decode()
    assert _client().get(_order_url(guest)).status_code == 200


def test_existing_account_link_cannot_be_overwritten_even_with_secret(event):
    with scopes_disabled():
        _event_enabled(event)
        owner = _user("owner@example.invalid")
        other = _user("other@example.invalid")
        order = _order(event, owner)
    assert _client(other).post(_order_url(order, "shop.order.claim")).status_code == 404
    assert _client(owner).post(_order_url(order, "shop.order.claim")).url == _url()
    with scopes_disabled():
        order.refresh_from_db()
        assert order.account_id == owner.pk


def test_organizer_placed_order_does_not_attach_to_organizer(event):
    with scopes_disabled():
        organizer_user = _user("organizer@example.invalid")
        product = ExhibitionProduct.objects.create(event=event, name="Free", price=Decimal("0"))
        order = place_exhibition_order(
            event,
            [product],
            name="Buyer",
            email="buyer@example.invalid",
            user=organizer_user,
            check_availability=False,
        )
        assert order.account_id is None


@pytest.mark.parametrize(
    ("status", "approval", "label"),
    [
        (ExhibitionOrderStatus.PENDING, True, "Approval pending"),
        (ExhibitionOrderStatus.PENDING, False, "Payment pending"),
        (ExhibitionOrderStatus.PAID, False, "Paid"),
        (ExhibitionOrderStatus.EXPIRED, False, "Expired"),
        (ExhibitionOrderStatus.CANCELLED, False, "Cancelled"),
    ],
)
def test_all_order_statuses_use_snapshot_names_and_stored_currency(event, status, approval, label):
    with scopes_disabled():
        owner = _user("owner@example.invalid")
        order = _order(event, owner, status=status, require_approval=approval)
        base = ExhibitionProduct.objects.create(event=event, name="Current product name", price=Decimal("10"))
        addon = ExhibitionProduct.objects.create(event=event, name="Current addon name", price=Decimal("2"))
        pos = ExhibitionOrderPosition.for_product(order, base)
        pos.name = "Original booth – Large"
        pos.save()
        add = ExhibitionOrderPosition.for_product(order, addon, addon_to=pos)
        add.name = "Original screen"
        add.save()
    response = _client(owner).get(_url())
    html = response.content.decode()
    assert response.status_code == 200
    assert "Original booth" in html and "Large" in html and "Original screen" in html and "Add-on" in html
    assert "Current product name" not in html
    assert label in html and ("€" in html or "EUR" in html)


def test_filter_events_and_personal_navigation(event):
    with scopes_disabled():
        user = _user("buyer@example.invalid")
        second = Event.objects.create(
            organizer=event.organizer, name="Second Event", slug="second-event", live=True, date_from=event.date_from
        )
        mine = _order(event, user)
        other = _order(second, user)
    client = _client(user)
    html = client.get(_url()).content.decode()
    assert mine.code in html and other.code in html
    filtered = client.get(_url() + f"?event={second.pk}").content.decode()
    assert other.code in filtered and mine.code not in filtered
    assert "No exhibition orders match your filters" in client.get(_url() + "?event=999999").content.decode()
    request = _nav_request("plugins:exhibition:my_exhibition_purchases", user)
    assert exhibition_orders_nav_global(None, request=request)[0]["active"]
    nav = get_global_navigation(request)
    assert not next(item["active"] for item in nav if str(item["label"]) == "My orders")
    assert "My exhibition orders" in exhibition_orders_user_dashboard_link(request)
    assert "My exhibition orders" in exhibition_orders_user_menu_item(event, request=request)
    request = _nav_request("eventyay_admin:admin.dashboard", user)
    assert exhibition_orders_nav_global(None, request=request) == []
    request = _nav_request("control:search.orders", user)
    assert exhibition_orders_nav_global(None, request=request) == []


def test_empty_state_and_navigation_without_orders(event):
    with scopes_disabled():
        user = _user("new@example.invalid")
    response = _client(user).get(_url())
    assert response.status_code == 200
    html = response.content.decode()
    assert "No exhibition orders yet" in html
    assert "personal-empty-state" in html
    request = _nav_request("plugins:exhibition:my_exhibition_purchases", user)
    assert exhibition_orders_nav_global(None, request=request) == []


def test_addons_are_displayed_beside_their_parent_without_extra_queries(event, django_assert_num_queries):
    with scopes_disabled():
        owner = _user("owner@example.invalid")
        order = _order(event, owner)
        first = ExhibitionProduct.objects.create(event=event, name="Booth A", price=Decimal("10"))
        second = ExhibitionProduct.objects.create(event=event, name="Booth B", price=Decimal("10"))
        screen = ExhibitionProduct.objects.create(event=event, name="Screen for Booth A", price=Decimal("2"))
        first_pos = ExhibitionOrderPosition.for_product(order, first)
        first_pos.save()
        ExhibitionOrderPosition.for_product(order, second).save()
        ExhibitionOrderPosition.for_product(order, screen, addon_to=first_pos).save()
        # Match the dashboard prefetch and ensure nesting consumes the cached queryset.
        prefetched = ExhibitionOrder.objects.prefetch_related("positions").get(pk=order.pk)
        with django_assert_num_queries(0):
            positions = prefetched.nested_positions(prefetched.positions.all())
        assert [str(position.name) for position in positions] == ["Booth A", "Screen for Booth A", "Booth B"]

    html = _client(owner).get(_url()).content.decode()
    assert html.index("Booth A") < html.index("Screen for Booth A") < html.index("Booth B")
