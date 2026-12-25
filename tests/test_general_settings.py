import datetime as dt

import pytest
from bs4 import BeautifulSoup
from django.test import Client, override_settings
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scopes_disabled
from eventyay.base.models import Team
from eventyay.base.models.auth import User
from eventyay.base.models.event import EventMetaProperty, EventMetaValue

from exhibition.forms import ExhibitionGeneralSettingsForm
from exhibition.models import (
    ExhibitionOrderError,
    ExhibitionProduct,
    ExhibitionQuota,
    ExhibitorSettings,
    exhibition_general_settings,
    waiting_list_sales_open,
)
from exhibition.orders import place_exhibition_order


def url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


@pytest.fixture
def exhibition_event(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.date_from = now() + dt.timedelta(days=10)
        event.date_to = now() + dt.timedelta(days=11)
        event.save()
        event.settings.timezone = "UTC"
    return event


def login(client, event, settings, *, can_change_event_settings=True, can_change_organizer_settings=False):
    settings.DEBUG = True
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()
    user = User.objects.create_user("settings@example.com", "password")
    with scopes_disabled():
        team = Team.objects.create(
            organizer=event.organizer,
            all_events=True,
            can_change_event_settings=can_change_event_settings,
            can_change_organizer_settings=can_change_organizer_settings,
        )
        team.members.add(user)
    client.force_login(user)


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_general_tab_saves_basics_and_separate_metadata(client, exhibition_event, settings):
    event = exhibition_event
    login(client, event, settings)
    with scopes_disabled():
        editable = EventMetaProperty.objects.create(
            organizer=event.organizer, name="category", allowed_values="Gold\nSilver"
        )
        protected = EventMetaProperty.objects.create(organizer=event.organizer, name="protected", protected=True)
        EventMetaValue.objects.create(event=event, property=editable, value="Silver")
        obj = ExhibitorSettings.objects.create(
            event=event, call_enabled=True, general_metadata={str(protected.pk): "untouched"}
        )
        previous = (event.currency, event.presale_start, event.presale_end, list(event.sales_channels))
    page = client.get(url(event, "settings.general"), secure=True)
    assert page.status_code == 200
    html = page.content.decode()
    assert "General settings" in html
    assert "Basics" in html
    assert "Restrict to specific sales channels" in html
    assert 'id="id_presale_start_0"' in html
    assert f'id="id_meta_{editable.pk}"' in html
    assert f'href="{url(event, "settings.general")}" class="active"' in html
    form = (
        BeautifulSoup(html, "html.parser")
        .select_one('input[name="action"][value="save_general_settings"]')
        .find_parent("form")
    )
    assert len(form.select('button[type="submit"]')) == 1
    data = {
        "action": "save_general_settings",
        "tab": "general",
        "sales_channels": ["web"],
        "presale_start_0": "2027-02-01",
        "presale_start_1": "10:00",
        "presale_end_0": "2027-02-02",
        "presale_end_1": "12:00",
        "presale_start_show_date": "on",
        f"meta_{editable.pk}": "Gold",
        f"meta_{protected.pk}": "forged",
    }
    response = client.post(url(event, "settings.general"), data, secure=True)
    assert response.status_code == 302, response.content.decode()
    assert response.url == url(event, "settings.general")
    with scopes_disabled():
        obj.refresh_from_db()
        event.refresh_from_db()
        assert obj.sales_channels == ["web"]
        assert obj.presale_start == dt.datetime(2027, 2, 1, 10, tzinfo=dt.UTC)
        assert obj.presale_end == dt.datetime(2027, 2, 2, 12, tzinfo=dt.UTC)
        assert not obj.redirect_to_checkout_directly
        assert not obj.show_products_outside_presale_period
        assert obj.presale_start_show_date
        assert obj.general_settings_configured
        assert obj.call_enabled
        assert obj.exhibition_metadata == {"category": "Gold", "protected": "untouched"}
        assert event.meta_data["category"] == "Silver"
        assert (event.currency, event.presale_start, event.presale_end, list(event.sales_channels)) == previous


@pytest.mark.django_db
def test_invalid_dates_and_unknown_metadata_value_do_not_save(exhibition_event):
    event = exhibition_event
    with scopes_disabled():
        obj = ExhibitorSettings.objects.create(event=event)
        prop = EventMetaProperty.objects.create(organizer=event.organizer, name="category", allowed_values="A\nB")
        form = ExhibitionGeneralSettingsForm(
            event=event,
            instance=obj,
            data={
                "sales_channels": ["web", "unknown"],
                "presale_start_0": "2027-02-02",
                "presale_start_1": "12:00",
                "presale_end_0": "2027-02-01",
                "presale_end_1": "12:00",
                f"meta_{prop.pk}": "forged",
            },
        )
        assert not form.is_valid()
        assert "sales_channels" in form.errors
        assert "presale_end" in form.errors
        assert f"meta_{prop.pk}" in form.errors
        obj.refresh_from_db()
        assert not obj.general_settings_configured


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_general_route_requires_settings_permissions(client, exhibition_event, settings):
    login(client, exhibition_event, settings, can_change_event_settings=False)
    response = client.get(url(exhibition_event, "settings.general"), secure=True)
    assert response.status_code in (302, 403)
    response = client.post(
        url(exhibition_event, "settings.general"),
        {"action": "save_general_settings", "sales_channels": ["web"]},
        secure=True,
    )
    assert response.status_code in (302, 403)
    assert not exhibition_general_settings(exhibition_event).general_settings_configured


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_global_presale_visibility_and_direct_checkout_enforcement(exhibition_event):
    event = exhibition_event
    with scopes_disabled():
        product = ExhibitionProduct.objects.create(event=event, name={"en": "Booth"}, price=0)
        obj = ExhibitorSettings.objects.create(
            event=event,
            presale_start=now() + dt.timedelta(days=2),
            general_settings_configured=True,
        )
    buyer = Client()
    response = buyer.get(url(event, "public_call"))
    assert "Booth" in response.content.decode()
    assert "Presale starts on" in response.content.decode()
    assert "fieldset disabled" in response.content.decode()
    assert buyer.post(url(event, "shop"), {"product": [product.pk]}).url.endswith("#exhibition-packages")
    with scopes_disabled():
        with pytest.raises(ExhibitionOrderError):
            place_exhibition_order(event, [product], organization_name="Demo", name="Buyer", email="buyer@example.com")
    with scopes_disabled():
        obj.presale_start_show_date = False
        obj.show_products_outside_presale_period = False
        obj.save()
    body = buyer.get(url(event, "public_call")).content.decode()
    assert "Booth" not in body
    assert "Presale has not started yet" in body
    with scopes_disabled():
        obj.presale_start = now() - dt.timedelta(days=1)
        obj.redirect_to_checkout_directly = False
        obj.save()
    response = buyer.post(url(event, "shop"), {"product": [product.pk]})
    assert response.url.endswith("#exhibition-packages")
    assert "Proceed to checkout" in buyer.get(url(event, "public_call")).content.decode()
    assert buyer.get(url(event, "shop") + "?checkout=1").url == url(event, "shop.checkout.details")
    with scopes_disabled():
        obj.presale_end = now() - dt.timedelta(seconds=1)
        obj.save()
    assert buyer.get(url(event, "shop.checkout.details")).url.endswith("#exhibition-packages")
    assert "Presale has ended" in buyer.get(url(event, "public_call")).content.decode()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_sales_channels_are_independent_and_guard_order_creation(exhibition_event):
    event = exhibition_event
    with scopes_disabled():
        product = ExhibitionProduct.objects.create(event=event, name={"en": "Booth"}, price=0)
        obj = ExhibitorSettings.objects.create(event=event, sales_channels=["organizer"], call_enabled=True)
    buyer = Client()
    body = buyer.get(url(event, "public_call")).content.decode()
    assert "Call for Exhibitors" in body
    assert "Sponsorship and exhibition packages" not in body
    assert buyer.post(url(event, "shop"), {"product": [product.pk]}).url.endswith("#exhibition-packages")
    with scopes_disabled():
        with pytest.raises(ExhibitionOrderError):
            place_exhibition_order(event, [product], organization_name="Demo", name="Buyer", email="buyer@example.com")
        obj.sales_channels = ["web"]
        obj.save()
        with pytest.raises(ExhibitionOrderError):
            place_exhibition_order(
                event,
                [product],
                organization_name="Demo",
                name="Buyer",
                email="buyer@example.com",
                check_availability=False,
            )


@pytest.mark.django_db
def test_unconfigured_existing_sales_keep_previous_availability(exhibition_event):
    event = exhibition_event
    with scopes_disabled():
        event.date_to = now() - dt.timedelta(days=1)
        event.save()
        obj = ExhibitorSettings.objects.create(event=event)
        assert obj.web_sales_open
        obj.general_settings_configured = True
        assert not obj.web_sales_open
        obj.presale_end = now() + dt.timedelta(days=1)
        assert obj.web_sales_open


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_waiting_list_obeys_exhibition_sales_period(exhibition_event):
    event = exhibition_event
    with scopes_disabled():
        product = ExhibitionProduct.objects.create(event=event, name={"en": "Booth"}, price=0, allow_waitinglist=True)
        quota = ExhibitionQuota.objects.create(event=event, name="Booths", size=0)
        quota.products.add(product)
        obj = ExhibitorSettings.objects.create(
            event=event,
            waiting_list_enabled=True,
            general_settings_configured=True,
            presale_start=now() + dt.timedelta(days=1),
        )
        assert not waiting_list_sales_open(event)
    buyer = Client()
    response = buyer.get(url(event, "waitinglist") + f"?product={product.pk}")
    assert response.status_code == 302
    assert response.url.endswith("#exhibition-packages")
    with scopes_disabled():
        obj.presale_start = now() - dt.timedelta(days=1)
        obj.save()
        assert waiting_list_sales_open(event)
    assert buyer.get(url(event, "waitinglist") + f"?product={product.pk}").status_code == 200
