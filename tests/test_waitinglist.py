from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

import pytest
from django.core import mail as django_mail
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django_scopes import scopes_disabled
from eventyay.base.models.auth import User

from exhibition.forms import ExhibitionWaitingListSettingsForm
from exhibition.models import (
    ExhibitionOrder,
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitionQuota,
    ExhibitionQuotaExceeded,
    ExhibitionWaitingListEntry,
    ExhibitionWaitingListException,
    get_exhibition_currency,
)
from exhibition.orders import place_exhibition_order
from exhibition.waitinglist import active_invite_for_code, assign_automatically, waiting_list_settings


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


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_expired_invite_does_not_requeue_and_releases_capacity(event):
    with scopes_disabled():
        product = _product(event)
        quota = _quota(event, product, size=1)
        _enable_waiting_list(event)
        first = ExhibitionWaitingListEntry.objects.create(
            event=event, product=product, email="first@example.com", priority=1
        )
        second = ExhibitionWaitingListEntry.objects.create(event=event, product=product, email="second@example.com")

        assert assign_automatically(event) == 1
        first.refresh_from_db()
        first_code = first.invite_code
        assert first_code
        assert quota.count_active_invites() == 1

        first.invite_valid_until = timezone.now() - timedelta(seconds=1)
        first.save(update_fields=["invite_valid_until"])
        assert active_invite_for_code(event, first_code) is None

        # Even though the first waiter has higher priority, only the second receives an invite.
        assert assign_automatically(event) == 1
        first.refresh_from_db()
        second.refresh_from_db()
        assert first.invite_code == first_code
        assert not first.is_waiting
        assert second.has_active_invite

        second.invite_valid_until = timezone.now() - timedelta(seconds=1)
        second.save(update_fields=["invite_valid_until"])
        assert assign_automatically(event) == 0
        assert assign_automatically(event, force=True) == 0
        assert quota.count_waitinglist() == 0
        assert product.remaining_capacity() == 1
        assert len(django_mail.outbox) == 2


@pytest.mark.django_db
def test_invite_requires_at_least_one_hour(event):
    with scopes_disabled():
        product = _product(event)
        _quota(event, product)
        settings_obj = _enable_waiting_list(event)
        form = ExhibitionWaitingListSettingsForm(
            {"waiting_list_enabled": True, "waiting_list_auto": True, "waiting_list_hours": 0},
            instance=settings_obj,
        )
        assert not form.is_valid()
        assert "waiting_list_hours" in form.errors

        entry = ExhibitionWaitingListEntry.objects.create(event=event, product=product, email="waiter@example.com")
        with pytest.raises(ExhibitionWaitingListException, match="at least one hour"):
            entry.send_invite(hours=0)
        entry.refresh_from_db()
        assert entry.invite_code is None


@pytest.mark.django_db
@pytest.mark.parametrize("closed", ["not_live", "over"])
def test_event_not_selling_prevents_automatic_and_manual_invites(event, closed):
    with scopes_disabled():
        now = timezone.now()
        if closed == "not_live":
            event.live = False
        else:
            event.date_from = now - timedelta(days=2)
            event.date_to = now - timedelta(days=1)
            # The event itself is over, even if presale dates would otherwise allow sending.
            event.presale_end = now + timedelta(days=1)
        event.save()
        product = _product(event)
        _quota(event, product)
        _enable_waiting_list(event)
        entry = ExhibitionWaitingListEntry.objects.create(event=event, product=product, email="waiter@example.com")

        assert assign_automatically(event) == 0
        assert assign_automatically(event, force=True) == 0
        with pytest.raises(ExhibitionWaitingListException, match="Sales are not currently running"):
            entry.send_invite()
        entry.refresh_from_db()
        assert entry.invite_code is None


@pytest.mark.django_db
@pytest.mark.parametrize("closed_presale", ["before_presale", "after_presale"])
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", SITE_URL="https://testserver")
def test_closed_ticket_presale_allows_shop_orders_and_waiting_list_invites(
    event, closed_presale, django_capture_on_commit_callbacks
):
    with scopes_disabled():
        now = timezone.now()
        event.plugins = "exhibition"
        event.date_from = now + timedelta(days=5)
        event.date_to = now + timedelta(days=6)
        if closed_presale == "before_presale":
            event.presale_start = now + timedelta(hours=1)
        else:
            event.presale_end = now - timedelta(hours=1)
        event.save()
        assert not event.presale_is_running

        shop_product = _product(event, name="Community Booth", price="0.00")
        wl_product = _product(
            event,
            name="Gold Booth",
            available_from=now - timedelta(hours=1),
            available_until=now + timedelta(hours=1),
        )
        quota = _quota(event, wl_product, size=1)
        _enable_waiting_list(event)

    # Exhibition packages can be bought through the shop even when ticket presale is closed.
    client = Client()
    call_response = client.get(_url(event, "public_call"), secure=True)
    assert call_response.status_code == 200
    assert "Community Booth" in call_response.content.decode()
    client.post(
        _url(event, "shop"), {"currency": get_exhibition_currency(event), "product": [shop_product.pk]}, secure=True
    )
    client.post(
        _url(event, "shop.checkout.details"),
        {"organization_name": "Acme Inc", "name": "Ada Lovelace", "email": "ada@example.com"},
        secure=True,
    )
    with django_capture_on_commit_callbacks(execute=True):
        client.post(_url(event, "shop.checkout.confirm"), secure=True)

    with scopes_disabled():
        assert ExhibitionOrder.objects.filter(event=event, status=ExhibitionOrderStatus.PAID).exists()

        # Waiting-list invites rely on the package's own sales window, not ticket presale.
        auto_entry = ExhibitionWaitingListEntry.objects.create(
            event=event, product=wl_product, email="auto@example.com"
        )
        assert assign_automatically(event) == 1
        auto_entry.refresh_from_db()
        assert auto_entry.invite_code is not None

        quota.size = 2
        quota.save()
        manual_entry = ExhibitionWaitingListEntry.objects.create(
            event=event, product=wl_product, email="manual@example.com"
        )
        manual_entry.send_invite()
        manual_entry.refresh_from_db()
        assert manual_entry.invite_code is not None


@pytest.mark.django_db
@pytest.mark.parametrize("closed", ["inactive", "before_available", "after_available"])
def test_product_not_on_sale_prevents_automatic_and_manual_invites(event, closed):
    with scopes_disabled():
        now = timezone.now()
        kwargs = {
            "inactive": {"active": False},
            "before_available": {"available_from": now + timedelta(hours=1)},
            "after_available": {"available_until": now - timedelta(hours=1)},
        }[closed]
        product = _product(event, **kwargs)
        _quota(event, product)
        _enable_waiting_list(event)
        entry = ExhibitionWaitingListEntry.objects.create(event=event, product=product, email="waiter@example.com")

        assert assign_automatically(event) == 0
        assert assign_automatically(event, force=True) == 0
        with pytest.raises(ExhibitionWaitingListException, match="not currently on sale"):
            entry.send_invite()
        entry.refresh_from_db()
        assert entry.invite_code is None


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", SITE_URL="https://testserver")
def test_quota_reports_order_positions_separately_from_waiting_list_reservations(event):
    with scopes_disabled():
        _enable_manual_payment(event)
        product = _product(event)
        quota = _quota(event, product, size=5)
        _enable_waiting_list(event)
        place_exhibition_order(
            event, [product], name="Buyer", email="buyer@example.com", payment_provider="manual", paid=True
        )
        first = ExhibitionWaitingListEntry.objects.create(event=event, product=product, email="first@example.com")
        first.send_invite()
        ExhibitionWaitingListEntry.objects.create(event=event, product=product, email="second@example.com")
        ExhibitionWaitingListEntry.objects.create(
            event=event,
            product=product,
            email="expired@example.com",
            invite_code="EXPIRED",
            invite_valid_until=timezone.now() - timedelta(seconds=1),
        )

        usage = ExhibitionQuota.objects.with_usage().get(pk=quota.pk)
        assert usage.sold == 1
        assert usage.reserved == 2  # one active invitation and one uninvited waiter
        assert usage.used == 3
        assert usage.remaining == 2
        assert usage.used == quota.count_used()

    client = _organizer_client(event)
    response = client.get(_url(event, "products.quotas"), secure=True)
    assert response.status_code == 200
    assert b'data-label="Sold">1</td>' in response.content
    assert b'data-label="Reserved (waiting list)">2</td>' in response.content


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", SITE_URL="https://testserver")
def test_an_invite_waits_for_and_reserves_the_minimum_per_order(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        product = _product(event, price="0.00", min_per_order=2)
        quota = _quota(event, product, size=1)
        _enable_waiting_list(event)
        entry = ExhibitionWaitingListEntry.objects.create(event=event, product=product, email="waiter@example.com")

        # One released place cannot cover the minimum, so nobody is invited.
        assert assign_automatically(event) == 0
        with pytest.raises(ExhibitionWaitingListException):
            entry.send_invite()

        quota.size = 2
        quota.save()
        assert assign_automatically(event) == 1
        entry.refresh_from_db()
        assert quota.count_active_invites() == quota.count_waitinglist() == 2
        assert ExhibitionQuota.objects.with_usage().get(pk=quota.pk).reserved == 2
        with pytest.raises(ExhibitionQuotaExceeded):
            place_exhibition_order(event, [product, product], name="Other", email="other@example.com")

    client = Client()
    response = client.get(_url(event, "public_call"), {"waiting_invite": entry.invite_code}, secure=True)
    assert response.url == _url(event, "shop.checkout.details")
    details = {"organization_name": "Acme Inc", "name": "Ada Lovelace", "email": "waiter@example.com"}
    response = client.post(response.url, details, secure=True)
    assert response.url == _url(event, "shop.checkout.confirm")
    client.post(response.url, secure=True)

    with scopes_disabled():
        entry.refresh_from_db()
        assert entry.redeemed_order.positions.count() == 2
        assert product.remaining_capacity() == 0


@pytest.mark.django_db
def test_can_join_when_the_places_left_cannot_cover_the_minimum(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        product = _product(event, min_per_order=2)
        _quota(event, product, size=1)
        _enable_waiting_list(event)

    url = _url(event, "waitinglist") + f"?product={product.pk}"
    Client().post(url, {"name": "Ada", "email": "ada@example.com"}, secure=True)

    with scopes_disabled():
        assert ExhibitionWaitingListEntry.objects.filter(event=event, email="ada@example.com").exists()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("action", ["send", "move_top", "delete"])
def test_row_actions_return_to_the_list_page_they_came_from(event, action):
    client = _organizer_client(event)
    with scopes_disabled():
        _enable_waiting_list(event, auto=False)
        product = _product(event)
        for number in range(51):
            entry = ExhibitionWaitingListEntry.objects.create(
                event=event, product=product, email=f"waiting{number}@example.com"
            )
    list_url = _url(event, "products.waitinglist")
    came_from = f"{list_url}?status=w&page_size=50&page=2"
    next_query = urlencode({"next": came_from})

    if action == "delete":
        url = f"{_url(event, 'products.waitinglist.delete', pk=entry.pk)}?{next_query}"
        assert f'href="{escape(came_from)}"' in client.get(url).content.decode()
        response = client.post(url)
    else:
        response = client.post(f"{list_url}?{next_query}", {action: entry.pk})

    assert response.url == came_from
    assert client.get(response.url).status_code == 200
    with scopes_disabled():
        remaining = ExhibitionWaitingListEntry.objects.filter(pk=entry.pk).first()
    if action == "send":
        assert remaining.invite_code
    elif action == "move_top":
        assert remaining.priority == 1
    else:
        assert remaining is None


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_deleting_an_entry_ignores_a_foreign_next_url(event):
    client = _organizer_client(event)
    with scopes_disabled():
        entry = ExhibitionWaitingListEntry.objects.create(event=event, product=_product(event), email="ada@example.com")

    response = client.post(_url(event, "products.waitinglist.delete", pk=entry.pk) + "?next=https://evil.example.com/")

    assert response.url == _url(event, "products.waitinglist")
