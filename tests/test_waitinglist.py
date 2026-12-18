from decimal import Decimal

import pytest
from django.core import mail as django_mail
from django.test import Client, override_settings
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models.auth import User

from exhibition.models import (
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitionQuota,
    ExhibitionWaitingListEntry,
)
from exhibition.orders import place_exhibition_order
from exhibition.waitinglist import assign_automatically, waiting_list_settings


def _product(event, name="Gold Booth", price="100.00", **kwargs):
    return ExhibitionProduct.objects.create(event=event, name={"en": name}, price=Decimal(price), **kwargs)


def _quota(event, product, size=1):
    quota = ExhibitionQuota.objects.create(event=event, name="Hall", size=size)
    quota.products.add(product)
    return quota


def _enable_waiting_list(event, **kwargs):
    settings_obj = waiting_list_settings(event)
    settings_obj.waiting_list_enabled = True
    settings_obj.waiting_list_auto = kwargs.get("auto", True)
    settings_obj.waiting_list_hours = kwargs.get("hours", 48)
    settings_obj.save()
    return settings_obj


def _enable_manual_payment(event):
    event.settings.set("payment_manual__enabled", True)


def _url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


def _organizer_client(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        user = User.objects.create_user(
            email="organizer@example.com", password="secret", fullname="Organizer", locale="en"
        )
        team = event.organizer.teams.create(name="Organizers", all_events=True, can_change_event_settings=True)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


@pytest.mark.django_db
def test_sold_out_product_shows_waiting_list_link(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        product = _product(event)
        _quota(event, product, size=0)
        _enable_waiting_list(event)

    client = Client()
    response = client.get(_url(event, "public_call"), secure=True)
    assert response.status_code == 200
    html = response.content.decode()
    assert "SOLD OUT" in html
    assert "Waiting list" in html
    assert f"waitinglist/?product={product.pk}" in html or f"waitinglist/?product={product.pk}" in html.replace(
        "&amp;", "&"
    )


@pytest.mark.django_db
def test_join_waiting_list_and_confirmation(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        product = _product(event)
        _quota(event, product, size=0)
        _enable_waiting_list(event)

    client = Client()
    url = _url(event, "waitinglist") + f"?product={product.pk}"
    response = client.get(url, secure=True)
    assert response.status_code == 200

    response = client.post(url, {"name": "Ada", "email": "ada@example.com"}, secure=True, follow=True)
    assert response.status_code == 200
    assert b"waiting list" in response.content.lower()
    with scopes_disabled():
        entry = ExhibitionWaitingListEntry.objects.get(event=event, email="ada@example.com")
        assert entry.product_id == product.pk
        assert entry.name == "Ada"
        assert entry.invite_code is None


@pytest.mark.django_db
def test_cannot_join_when_product_still_available(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        product = _product(event)
        _quota(event, product, size=2)
        _enable_waiting_list(event)

    client = Client()
    url = _url(event, "waitinglist") + f"?product={product.pk}"
    response = client.post(url, {"email": "ada@example.com"}, secure=True, follow=True)
    assert response.status_code == 200
    with scopes_disabled():
        assert not ExhibitionWaitingListEntry.objects.filter(event=event).exists()


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_assign_invite_on_cancel_and_redeem(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        _enable_manual_payment(event)
        product = _product(event)
        _quota(event, product, size=1)
        _enable_waiting_list(event)
        order = place_exhibition_order(
            event,
            [product],
            name="Buyer",
            email="buyer@example.com",
            organization_name="Acme",
            payment_provider="manual",
            paid=True,
        )
        entry = ExhibitionWaitingListEntry.objects.create(
            event=event, product=product, email="waiter@example.com", name="Waiter", locale="en"
        )
        assert product.remaining_capacity(count_waitinglist=True) == 0

        order.cancel()
        entry.refresh_from_db()
        assert entry.invite_code
        assert entry.has_active_invite
        assert len(django_mail.outbox) >= 1
        assert entry.invite_code in django_mail.outbox[-1].body

        invite_code = entry.invite_code
        redeemed = place_exhibition_order(
            event,
            [product],
            name="Waiter",
            email="waiter@example.com",
            organization_name="Wait Co",
            payment_provider="manual",
            waiting_invite_code=invite_code,
        )
        entry.refresh_from_db()
        assert entry.invite_redeemed_at is not None
        assert entry.redeemed_order_id == redeemed.pk
        assert redeemed.status in (ExhibitionOrderStatus.PENDING, ExhibitionOrderStatus.PAID)


@pytest.mark.django_db
@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SITE_URL="https://testserver",
)
def test_manual_assign_and_organizer_list(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        product = _product(event)
        _quota(event, product, size=1)
        _enable_waiting_list(event, auto=False)
        entry = ExhibitionWaitingListEntry.objects.create(
            event=event, product=product, email="waiter@example.com", locale="en"
        )

    client = _organizer_client(event)
    response = client.get(_url(event, "products.waitinglist"))
    assert response.status_code == 200
    assert b"waiter@example.com" in response.content

    with scopes_disabled():
        sent = assign_automatically(event)
        assert sent == 0  # auto disabled
        entry.send_invite()
        entry.refresh_from_db()
        assert entry.invite_code
        assert len(django_mail.outbox) >= 1


@pytest.mark.django_db
def test_duplicate_join_rejected(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        product = _product(event)
        _quota(event, product, size=0)
        _enable_waiting_list(event)
        ExhibitionWaitingListEntry.objects.create(event=event, product=product, email="ada@example.com", locale="en")

    client = Client()
    url = _url(event, "waitinglist") + f"?product={product.pk}"
    response = client.post(url, {"email": "ada@example.com"}, secure=True)
    assert response.status_code == 200
    with scopes_disabled():
        assert ExhibitionWaitingListEntry.objects.filter(event=event, email__iexact="ada@example.com").count() == 1


@pytest.mark.django_db
def test_product_allow_waitinglist_off_hides_link(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        product = _product(event, allow_waitinglist=False)
        _quota(event, product, size=0)
        _enable_waiting_list(event)

    client = Client()
    response = client.get(_url(event, "public_call"), secure=True)
    html = response.content.decode()
    assert "SOLD OUT" in html
    assert f"waitinglist/?product={product.pk}" not in html.replace("&amp;", "&")
