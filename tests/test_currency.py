from decimal import Decimal
from importlib import import_module
from io import BytesIO
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, override_settings
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models import Event
from eventyay.base.models.auth import User
from i18nfield.strings import LazyI18nString
from pypdf import PdfReader

from exhibition.currency import ExhibitionCurrencyForm
from exhibition.invoice import render_order_invoice_pdf
from exhibition.models import (
    ExhibitionCurrency,
    ExhibitionOrder,
    ExhibitionProduct,
    ExhibitionProductVariation,
    ExhibitorSettings,
    get_exhibition_currency,
    get_exhibition_currency_setting,
)
from exhibition.orders import ExhibitionOrderError, payment_instructions, place_exhibition_order


def _url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}", kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs}
    )


@pytest.fixture
def shop_event(event):
    with scopes_disabled():
        event.currency = "EUR"
        event.plugins = "exhibition"
        event.save()
        event.settings.set("payment_manual__enabled", True)
    return event


def _save_currency(event, currency):
    settings = get_exhibition_currency_setting(event)
    form = ExhibitionCurrencyForm({"currency": currency}, instance=settings)
    assert form.is_valid(), form.errors
    return form.save()


def _product(event, **kwargs):
    return ExhibitionProduct.objects.create(event=event, name={"en": "Booth"}, price=Decimal("50.00"), **kwargs)


def _order(event, product, **kwargs):
    return place_exhibition_order(
        event, [product], name="Ada", email="ada@example.com", payment_provider="manual", **kwargs
    )


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_currency_selector_is_independent_from_tickets(shop_event):
    with scopes_disabled():
        user = User.objects.create_user(email="organizer@example.com", password="secret", fullname="Organizer")
        team = shop_event.organizer.teams.create(name="Organizers", all_events=True, can_change_event_settings=True)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    url = _url(shop_event, "settings.general")
    response = client.get(url)
    assert response.status_code == 200
    assert "data-searchable-select" in response.content.decode()
    assert response.context["currency_form"].initial["currency"] == "EUR"
    assert response.content.decode().count('name="currency"') == 1
    assert 'name="currency"' not in client.get(_url(shop_event, "settings.exhibitors")).content.decode()
    bad = client.post(
        url, {"action": "save_general_settings", "tab": "general", "sales_channels": ["web"], "currency": "INVALID"}
    )
    assert bad.status_code == 200
    assert "currency" in bad.context["currency_form"].errors
    assert (
        client.post(
            url,
            {
                "action": "save_general_settings",
                "tab": "general",
                "sales_channels": ["web", "organizer"],
                "currency": "USD",
            },
        ).status_code
        == 302
    )
    with scopes_disabled():
        shop_event.refresh_from_db()
        assert shop_event.currency == "EUR"
        assert get_exhibition_currency(shop_event) == "USD"
        assert get_exhibition_currency(Event.objects.get(pk=shop_event.pk)) == "USD"
        product = _product(shop_event)
        order = _order(shop_event, product)
        assert order.currency == "USD"
    product_html = client.get(_url(shop_event, "products.edit", pk=product.pk)).content.decode()
    assert "USD" in product_html


@pytest.mark.django_db
def test_first_use_snapshots_currency_and_orders_keep_their_currency(shop_event):
    with scopes_disabled():
        assert get_exhibition_currency(shop_event) == "EUR"
        assert not ExhibitionCurrency.objects.filter(event=shop_event).exists()
        product = _product(shop_event)
        assert ExhibitionCurrency.objects.get(event=shop_event).currency == "EUR"
        assert not ExhibitorSettings.objects.filter(event=shop_event).exists()
        shop_event.get_payment_providers()["manual"].settings.set(
            "email_instructions", LazyI18nString({"en": "{amount} {currency}"})
        )
        existing = _order(shop_event, product)
        shop_event.currency = "GBP"
        shop_event.save(update_fields=["currency"])
        assert get_exhibition_currency(shop_event) == "EUR"
        _save_currency(shop_event, "USD")
        new = _order(shop_event, product)
        existing.refresh_from_db()
        assert existing.currency == "EUR"
        assert new.currency == "USD"
        assert existing.total == new.total == Decimal("50.00")
        assert shop_event.currency == "GBP"
        # Payment instructions and generated invoices continue using stored currency.
        assert "EUR" in payment_instructions(existing)
        existing.mark_paid(provider="manual")
        pdf_text = "\n".join(
            page.extract_text() for page in PdfReader(BytesIO(render_order_invoice_pdf(existing))).pages
        )
        assert "€" in pdf_text or "EUR" in pdf_text
        assert "$" not in pdf_text and "USD" not in pdf_text


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_checkout_uses_exhibition_currency_and_rejects_stale_cart(shop_event):
    with scopes_disabled():
        _save_currency(shop_event, "JPY")
        product = _product(shop_event, free_price=True)
    client = Client()
    listing = client.get(_url(shop_event, "public_call"))
    assert listing.status_code == 200
    assert 'name="currency" value="JPY"' in listing.content.decode()
    assert (
        client.post(_url(shop_event, "shop"), {"product": str(product.pk), f"price_{product.pk}": "51.60"}).status_code
        == 302
    )
    details = client.get(_url(shop_event, "shop.checkout.details"))
    assert details.status_code == 200
    assert details.context["total"] == Decimal("52")
    with scopes_disabled():
        _save_currency(shop_event, "USD")
    stale = client.get(_url(shop_event, "shop.checkout.details"))
    assert stale.status_code == 302
    assert "#exhibition-packages" in stale.url
    refreshed_listing = client.get(_url(shop_event, "public_call"))
    assert refreshed_listing.status_code == 200
    assert not refreshed_listing.context["selected"]
    refreshed_product = refreshed_listing.context["products_by_category"][0][1][0]
    assert refreshed_product.initial_price == Decimal("50.00")
    assert 'name="currency" value="USD"' in refreshed_listing.content.decode()
    with scopes_disabled():
        assert not ExhibitionOrder.objects.filter(event=shop_event).exists()
        with pytest.raises(ExhibitionOrderError, match="currency has changed"):
            _order(shop_event, product, expected_currency="JPY")
    client.post(
        _url(shop_event, "shop"), {"product": str(product.pk), f"price_{product.pk}": "51.60", "currency": "USD"}
    )
    client.post(
        _url(shop_event, "shop.checkout.details"),
        {"name": "Ada Lovelace", "email": "ada@example.com", "organization_name": "Acme"},
    )
    client.post(_url(shop_event, "shop.checkout.payment"), {"payment": "manual"})
    confirmed = client.post(_url(shop_event, "shop.checkout.confirm"))
    assert confirmed.status_code == 302
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=shop_event)
        assert order.currency == "USD"
        assert order.total == Decimal("51.60")


@pytest.mark.django_db
def test_creating_settings_snapshots_currency_before_any_products(shop_event):
    with scopes_disabled():
        ExhibitorSettings.objects.create(event=shop_event)
        assert ExhibitionCurrency.objects.get(event=shop_event).currency == "EUR"
        shop_event.currency = "GBP"
        shop_event.save(update_fields=["currency"])
        assert get_exhibition_currency(shop_event) == "EUR"


@pytest.mark.django_db
def test_currency_change_does_not_silently_round_existing_products(shop_event):
    with scopes_disabled():
        settings = _save_currency(shop_event, "USD")
        product = _product(shop_event)
        ExhibitionProductVariation.objects.create(product=product, value={"en": "Large"}, price=Decimal("51.25"))
        form = ExhibitionCurrencyForm({"currency": "JPY"}, instance=settings)
        assert not form.is_valid()
        assert "currency" in form.errors
        settings.refresh_from_db()
        assert settings.currency == "USD"


@pytest.mark.django_db
def test_upgrade_snapshot_preserves_existing_settings_and_orders(shop_event):
    with scopes_disabled():
        ExhibitorSettings.objects.create(event=shop_event)
        product = _product(shop_event)
        old_order = _order(shop_event, product)
        # Simulate the state immediately after the migration creates the new table.
        ExhibitionCurrency.objects.filter(event=shop_event).delete()
        other = Event.objects.create(
            organizer=shop_event.organizer,
            name="Other",
            slug="other",
            date_from=shop_event.date_from,
            currency="GBP",
        )
        _product(other)
        ExhibitionCurrency.objects.filter(event=other).delete()
        unrelated = Event.objects.create(
            organizer=shop_event.organizer, name="Unused", slug="unused", date_from=shop_event.date_from, plugins=""
        )
        migration = import_module("exhibition.migrations.0048_exhibition_general_and_currency")
        migration.snapshot_currency(apps, SimpleNamespace(connection=SimpleNamespace(alias="default")))
        assert get_exhibition_currency(shop_event) == "EUR"
        assert get_exhibition_currency(other) == "GBP"
        assert not ExhibitionCurrency.objects.filter(event=unrelated).exists()
        old_order.refresh_from_db()
        assert old_order.currency == "EUR"


@pytest.mark.django_db
def test_combined_migration_upgrades_populated_0047_database(shop_event):
    previous = ("exhibition", "0047_exhibitionproduct_picture")
    target = ("exhibition", "0048_exhibition_general_and_currency")
    with scopes_disabled():
        settings = ExhibitorSettings.objects.create(
            event=shop_event, call_enabled=True, device_default_count=4, paid_voucher_default_count=3
        )
        product = _product(shop_event)
        order = _order(shop_event, product)
        assert order.currency == "EUR"
        shop_event.currency = "GBP"
        shop_event.save(update_fields=["currency"])
        # PostgreSQL supports transactional DDL; settle deferred FK checks before
        # changing schema, then let pytest roll back instead of flushing unrelated core tables.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        executor = MigrationExecutor(connection)
        executor.migrate([previous])
        try:
            assert "exhibition_exhibitioncurrency" not in connection.introspection.table_names()
        finally:
            # Restore the latest schema even if a pre-upgrade assertion fails.
            executor = MigrationExecutor(connection)
            executor.migrate([target])
        assert MigrationExecutor(connection).loader.graph.leaf_nodes("exhibition") == [target]
        settings.refresh_from_db()
        order.refresh_from_db()
        shop_event.refresh_from_db()
        assert settings.call_enabled
        assert settings.device_default_count == 4
        assert settings.paid_voucher_default_count == 3
        assert settings.sales_channels == ["web", "organizer"]
        assert not settings.general_settings_configured
        assert get_exhibition_currency(shop_event) == "GBP"
        assert shop_event.currency == "GBP"
        assert order.currency == "EUR"
        assert order.total == Decimal("50.00")
