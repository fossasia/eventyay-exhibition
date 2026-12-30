import datetime as dt

import pytest
from bs4 import BeautifulSoup
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scopes_disabled
from eventyay.base.models import Team
from eventyay.base.models.auth import User
from eventyay.base.models.event import EventMetaProperty, EventMetaValue

from exhibition.forms import ExhibitionGeneralSettingsForm
from exhibition.models import (
    ExhibitionCurrency,
    ExhibitionOrderError,
    ExhibitionProduct,
    ExhibitionQuota,
    ExhibitorSettings,
    exhibition_general_settings,
    get_exhibition_currency,
    waiting_list_sales_open,
)
from exhibition.orders import place_exhibition_order
from exhibition.shop import checkout_session_key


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
    assert len(form.select('select[name="currency"]')) == 1
    assert "Exhibition currently uses the event currency" not in html
    data = {
        "action": "save_general_settings",
        "tab": "general",
        "currency": "JPY" if event.currency != "JPY" else "USD",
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
        assert get_exhibition_currency(event) == data["currency"]
        assert ExhibitionCurrency.objects.get(event=event).currency == data["currency"]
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
@override_settings(SITE_URL="https://testserver")
def test_waiting_list_settings_tabs_save_independently(client, exhibition_event, settings):
    event = exhibition_event
    login(client, event, settings)
    with scopes_disabled():
        event.settings.set("waiting_list_enabled", False)
        event.settings.set("waiting_list_auto", True)
        event.settings.set("waiting_list_hours", 96)
        obj = ExhibitorSettings.objects.create(
            event=event,
            call_enabled=True,
            waiting_list_enabled=True,
            waiting_list_auto=False,
            waiting_list_hours=72,
        )

    basics_url = url(event, "settings.general")
    waitinglist_url = url(event, "settings.general.waitinglist")
    basics = client.get(basics_url, secure=True)
    assert basics.status_code == 200
    basics_soup = BeautifulSoup(basics.content, "html.parser")
    form = basics_soup.select_one("form:has(.tabbed-form)")
    assert [field["id"] for field in form.select(".tabbed-form > fieldset")] == [
        "exhibition-general-basics",
        "exhibition-general-waitinglist",
    ]
    assert form.select_one('#exhibition-general-basics input[name="waiting_list_enabled"][checked]')
    assert form.select_one('#exhibition-general-waitinglist input[name="waiting_list_auto"]:not([checked])')
    assert form.select_one('#exhibition-general-waitinglist input[name="waiting_list_hours"]')["value"] == "72"
    assert len(form.select('button[type="submit"]')) == 1
    assert form.select_one('input[name="include_waitinglist"][value="1"]')

    waitinglist = client.get(waitinglist_url, secure=True)
    assert waitinglist.status_code == 200
    waitinglist_soup = BeautifulSoup(waitinglist.content, "html.parser")
    assert waitinglist_soup.select_one(".tabbed-form")["data-initial-tab"] == "exhibition-general-waitinglist"
    assert waitinglist_soup.select_one('#exhibition-general-basics input[name="waiting_list_enabled"]')
    assert waitinglist_soup.select_one(f'.nav-second-level a.active[href="{basics_url}"]')

    # The shared form saves both panes together, and invalid waiting-list settings
    # cannot partially save the Basics or currency settings.
    combined = {
        "action": "save_general_settings",
        "include_waitinglist": "1",
        "currency": get_exhibition_currency(event),
        "sales_channels": ["web"],
        "waiting_list_enabled": "on",
        "waiting_list_hours": "0",
    }
    response = client.post(basics_url, combined, secure=True)
    assert response.status_code == 200
    assert "waiting_list_hours" in response.context["waitinglist_settings_form"].errors
    with scopes_disabled():
        obj.refresh_from_db()
        assert not obj.general_settings_configured
        assert obj.waiting_list_hours == 72
    combined["waiting_list_hours"] = "36"
    response = client.post(basics_url, combined, secure=True)
    assert response.status_code == 302
    assert response.url == basics_url
    with scopes_disabled():
        obj.refresh_from_db()
        assert obj.waiting_list_enabled
        assert not obj.waiting_list_auto
        assert obj.waiting_list_hours == 36
        assert obj.general_settings_configured

    # Configuring assignment and duration must not overwrite enablement or any Basics settings.
    response = client.post(
        waitinglist_url,
        {
            "action": "save_waitinglist_settings",
            "waiting_list_auto": "on",
            "waiting_list_hours": "24",
            "sales_channels": ["web"],
            "currency": "JPY",
        },
        secure=True,
    )
    assert response.status_code == 302
    assert response.url == waitinglist_url
    with scopes_disabled():
        obj.refresh_from_db()
        assert obj.waiting_list_enabled
        assert obj.waiting_list_auto
        assert obj.waiting_list_hours == 24
        assert obj.general_settings_configured
        assert obj.call_enabled

    # Unchecking enablement in Basics must leave assignment and duration unchanged.
    response = client.post(
        basics_url,
        {
            "action": "save_general_settings",
            "currency": get_exhibition_currency(event),
            "sales_channels": ["web"],
            "waiting_list_hours": "999",
        },
        secure=True,
    )
    assert response.status_code == 302
    assert response.url == basics_url
    with scopes_disabled():
        obj.refresh_from_db()
        assert not obj.waiting_list_enabled
        assert obj.waiting_list_auto
        assert obj.waiting_list_hours == 24
        assert obj.sales_channels == ["web"]
        assert obj.general_settings_configured
        assert obj.call_enabled

    response = client.post(
        waitinglist_url,
        {"action": "save_waitinglist_settings", "waiting_list_hours": "0", "waiting_list_auto": "on"},
        secure=True,
    )
    assert response.status_code == 200
    assert "waiting_list_hours" in response.context["waitinglist_settings_form"].errors
    with scopes_disabled():
        obj.refresh_from_db()
        assert not obj.waiting_list_enabled
        assert obj.waiting_list_auto
        assert obj.waiting_list_hours == 24
        assert obj.sales_channels == ["web"]
        assert not event.settings.waiting_list_enabled
        assert event.settings.waiting_list_auto
        assert event.settings.waiting_list_hours == 96

    # Entry management no longer presents or accepts the old settings form.
    entries_url = url(event, "products.waitinglist")
    entries = client.get(entries_url, secure=True)
    assert entries.status_code == 200
    entries_soup = BeautifulSoup(entries.content, "html.parser")
    assert entries_soup.select_one(f'.alert-danger a[href="{basics_url}"]')
    assert not entries_soup.select_one(
        '[name="waiting_list_enabled"], [name="waiting_list_auto"], [name="waiting_list_hours"]'
    )
    assert entries_soup.select_one('input[name="action"][value="auto"]')
    response = client.post(
        entries_url,
        {"action": "settings", "waiting_list_enabled": "on", "waiting_list_hours": 1},
        secure=True,
    )
    assert response.status_code == 302
    with scopes_disabled():
        obj.refresh_from_db()
        assert not obj.waiting_list_enabled
        assert obj.waiting_list_hours == 24


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_waiting_list_settings_route_requires_event_settings_permission(client, exhibition_event, settings):
    event = exhibition_event
    login(client, event, settings, can_change_event_settings=False)
    waitinglist_url = url(event, "settings.general.waitinglist")
    assert client.get(waitinglist_url, secure=True).status_code in (302, 403)
    response = client.post(
        waitinglist_url,
        {"action": "save_waitinglist_settings", "waiting_list_hours": "2"},
        secure=True,
    )
    assert response.status_code in (302, 403)
    with scopes_disabled():
        obj = exhibition_general_settings(event)
        assert obj.waiting_list_hours == 48
        assert obj.waiting_list_auto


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
    assert buyer.post(
        url(event, "shop"), {"currency": get_exhibition_currency(event), "product": [product.pk]}
    ).url.endswith("#exhibition-packages")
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
    response = buyer.post(url(event, "shop"), {"currency": get_exhibition_currency(event), "product": [product.pk]})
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
    assert buyer.post(
        url(event, "shop"), {"currency": get_exhibition_currency(event), "product": [product.pk]}
    ).url.endswith("#exhibition-packages")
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


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_general_currency_and_basics_save_atomically(client, exhibition_event, settings):
    event = exhibition_event
    login(client, event, settings)
    with scopes_disabled():
        event.currency = "EUR"
        event.save(update_fields=["currency"])
        obj = ExhibitorSettings.objects.create(event=event)
        currency = ExhibitionCurrency.objects.get(event=event)
        assert currency.currency == "EUR"
    general_url = url(event, "settings.general")
    payload = {"action": "save_general_settings", "tab": "general", "sales_channels": ["web"], "currency": "USD"}
    response = client.post(general_url, {**payload, "currency": "INVALID"}, secure=True)
    assert response.status_code == 200
    assert "currency" in response.context["currency_form"].errors
    with scopes_disabled():
        obj.refresh_from_db()
        currency.refresh_from_db()
        assert not obj.general_settings_configured
        assert currency.currency == "EUR"
    response = client.post(general_url, {**payload, "sales_channels": ["forged"]}, secure=True)
    assert response.status_code == 200
    assert "sales_channels" in response.context["general_settings_form"].errors
    with scopes_disabled():
        obj.refresh_from_db()
        currency.refresh_from_db()
        assert not obj.general_settings_configured
        assert currency.currency == "EUR"
    assert client.post(general_url, payload, secure=True).status_code == 302
    with scopes_disabled():
        obj.refresh_from_db()
        currency.refresh_from_db()
        event.refresh_from_db()
        assert obj.sales_channels == ["web"]
        assert obj.general_settings_configured
        assert currency.currency == "USD"
        assert event.currency == "EUR"
        event.currency = "GBP"
        event.save(update_fields=["currency"])
        assert get_exhibition_currency(event) == "USD"


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_cart_confirmation_describes_replacement_not_additive_selection(exhibition_event):
    event = exhibition_event
    with scopes_disabled():
        first = ExhibitionProduct.objects.create(event=event, name={"en": "First booth"}, price=0)
        second = ExhibitionProduct.objects.create(event=event, name={"en": "Second booth"}, price=0)
        quota = ExhibitionQuota.objects.create(event=event, name="First capacity", size=1)
        quota.products.add(first)
        ExhibitorSettings.objects.create(
            event=event, redirect_to_checkout_directly=False, general_settings_configured=True
        )
    buyer = Client()
    assert (
        buyer.post(url(event, "shop"), {"currency": get_exhibition_currency(event), "product": [first.pk]}).status_code
        == 302
    )
    assert buyer.session[checkout_session_key(event)]["products"] == [first.pk]
    buyer.get(url(event, "public_call"))
    with scopes_disabled():
        quota.size = 0
        quota.save(update_fields=["size"])
    response = buyer.post(url(event, "shop"), {"currency": get_exhibition_currency(event), "product": [second.pk]})
    assert response.status_code == 302
    assert buyer.session[checkout_session_key(event)]["products"] == [second.pk]
    body = buyer.get(url(event, "public_call")).content.decode()
    assert "Your cart now contains: Second booth." in body
    assert "Your cart now contains: First booth." not in body


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize(
    "tab,action,fields",
    [
        ("exhibitors", "save_exhibitor_settings", {"exhibitors_access_voucher": ["attendee_name"]}),
        ("leads", "save_lead_settings", {"device_default_count": "4"}),
        (
            "vouchers",
            "save_voucher_settings",
            {"paid_voucher_default_count": "1", "non_paid_voucher_default_count": "2", "voucher_default_count": "3"},
        ),
        ("call", "save_call_settings", {"call_enabled": "on"}),
    ],
)
def test_sibling_settings_lock_before_saving_and_preserve_general(
    client, exhibition_event, settings, tab, action, fields
):
    event = exhibition_event
    login(client, event, settings)
    with scopes_disabled():
        obj = ExhibitorSettings.objects.create(
            event=event,
            sales_channels=["organizer"],
            general_settings_configured=True,
            presale_end=now() - dt.timedelta(days=1),
            redirect_to_checkout_directly=False,
        )
        before = (
            obj.sales_channels,
            obj.presale_end,
            obj.redirect_to_checkout_directly,
            obj.general_settings_configured,
        )
    with CaptureQueriesContext(connection) as queries:
        response = client.post(url(event, f"settings.{tab}"), {"action": action, "tab": tab, **fields}, secure=True)
    assert response.status_code == 302, response.content.decode()
    statements = [q["sql"].upper() for q in queries.captured_queries]
    table = ExhibitorSettings._meta.db_table.upper()
    locks = [i for i, sql in enumerate(statements) if table in sql and "FOR UPDATE" in sql]
    writes = [i for i, sql in enumerate(statements) if table in sql and sql.startswith("UPDATE ")]
    assert locks and writes and min(locks) < min(writes)
    with scopes_disabled():
        obj.refresh_from_db()
        assert (
            obj.sales_channels,
            obj.presale_end,
            obj.redirect_to_checkout_directly,
            obj.general_settings_configured,
        ) == before
        assert not obj.web_sales_open
