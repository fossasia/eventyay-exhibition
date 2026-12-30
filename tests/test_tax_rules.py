from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import RestrictedError
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.timezone import now
from django.utils.translation import override
from django_scopes import scopes_disabled
from eventyay.base.models import Event, Product, TaxRule
from eventyay.base.models.auth import User
from eventyay.base.services.pricing import get_price
from pypdf import PdfReader

from exhibition.forms import ExhibitionOrderPricesForm, ExhibitionOrderProductsForm, ExhibitionProductForm
from exhibition.invoice import render_order_invoice_pdf
from exhibition.mail import order_product_list
from exhibition.models import (
    ExhibitionCurrency,
    ExhibitionOrder,
    ExhibitionOrderError,
    ExhibitionProduct,
    ExhibitionProductAddOn,
    ExhibitionProductCategory,
    ExhibitionProductVariation,
    ExhibitionTaxRule,
    ExhibitorSettings,
)
from exhibition.orders import place_exhibition_order
from exhibition.shop import ShopCheckoutMixin, checkout_session_key

CUSTOMER = {"organization_name": "Acme", "name": "Ada", "email": "ada@example.com"}
FORM_DATA = {"name_0": "Booth", "purpose": "exhibition", "price": "100.00", "active": "on"}


def url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


def rule(event, includes_tax=True, rate="20.00", **kwargs):
    return ExhibitionTaxRule.objects.create(
        event=event, name={"en": "VAT"}, rate=Decimal(rate), price_includes_tax=includes_tax, **kwargs
    )


def ticket_rule(event, includes_tax=True, rate="20.00", **kwargs):
    return TaxRule.objects.create(
        event=event, name={"en": "VAT"}, rate=Decimal(rate), price_includes_tax=includes_tax, **kwargs
    )


def set_net(event, value):
    ExhibitorSettings.objects.update_or_create(event=event, defaults={"display_net_prices": value})
    event._exhibition_display_net_prices = value


def product(event, tax_rule=None, price="100.00", **kwargs):
    return ExhibitionProduct.objects.create(
        event=event, tax_rule=tax_rule, name={"en": "Booth"}, price=Decimal(price), **kwargs
    )


def enable_plugin(event):
    event.plugins = "exhibition"
    event.save()
    event.settings.set("payment_manual__enabled", True)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("includes_tax", "configured", "gross", "net", "tax"),
    [
        (True, "120.00", "120.00", "100.00", "20.00"),
        (False, "100.00", "120.00", "100.00", "20.00"),
        (True, "10.00", "10.00", "8.33", "1.67"),
    ],
)
def test_order_prices_and_tax_snapshot(event, includes_tax, configured, gross, net, tax):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event, includes_tax)
        item = product(event, vat, configured)
        order = place_exhibition_order(event, [item], payment_provider="manual", **CUSTOMER)
        assert order.total == Decimal(gross)
        assert order.net_total == Decimal(net)
        assert order.tax_total == Decimal(tax)
        position = order.positions.get()
        assert position.price == Decimal(gross)
        assert position.net_price == Decimal(net)
        assert position.tax_value == Decimal(tax)
        assert position.tax_rate == Decimal("20")
        assert position.tax_name == "VAT"

        # Tax rate/name, current price and selected tax rule can change after purchase.
        vat.rate = Decimal("5")
        vat.name = {"en": "New tax"}
        vat.save()
        item.tax_rule = None
        item.price = Decimal("99")
        item.save()
        order = ExhibitionOrder.objects.get(pk=order.pk)
        assert order.total == Decimal(gross)
        assert order.tax_total == Decimal(tax)
        assert order.tax_breakdown == [{"name": "VAT", "rate": Decimal("20"), "amount": Decimal(tax)}]
        assert "VAT" in order_product_list(order)


@pytest.mark.django_db
def test_untaxed_products_and_existing_position_defaults(event):
    with scopes_disabled():
        enable_plugin(event)
        item = product(event)
        order = place_exhibition_order(event, [item], payment_provider="manual", **CUSTOMER)
        position = order.positions.get()
        assert order.total == Decimal("100")
        assert order.net_total == order.total
        assert order.tax_breakdown == []
        assert position.tax_name == ""
        assert position.tax_rate == position.tax_value == Decimal("0")
        assert "VAT" not in order_product_list(order)


@pytest.mark.django_db
def test_tax_rule_form_is_event_scoped_and_independent_from_tickets(event):
    with scopes_disabled():
        own_rule = rule(event)
        foreign_event = Event.objects.create(
            organizer=event.organizer, name="Other", slug="other", live=True, date_from=now()
        )
        foreign_rule = rule(foreign_event)
        ticket_only = ticket_rule(event, eu_reverse_charge=True, home_country="DE")

        form = ExhibitionProductForm(data={**FORM_DATA, "tax_rule": own_rule.pk}, event=event)
        assert form.is_valid(), form.errors
        form.instance.event = event
        assert form.save().tax_rule_id == own_rule.pk
        assert form.fields["tax_rule"].queryset.model is ExhibitionTaxRule
        assert not form.fields["tax_rule"].queryset.filter(pk=foreign_rule.pk).exists()
        ticket_only.delete()
        assert ExhibitionTaxRule.objects.filter(pk=own_rule.pk).exists()
        for invalid in [foreign_rule]:
            form = ExhibitionProductForm(data={**FORM_DATA, "tax_rule": invalid.pk}, event=event)
            assert not form.is_valid()
            assert "tax_rule" in form.errors


@pytest.mark.django_db
def test_foreign_rule_prevents_placing_order(event):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event)
        item = product(event, vat)
        foreign_event = Event.objects.create(
            organizer=event.organizer, name="Other", slug="other", live=True, date_from=now()
        )
        item.tax_rule = rule(foreign_event)
        item.save()
        with pytest.raises(ExhibitionOrderError, match="unsupported tax rule"):
            place_exhibition_order(event, [item], payment_provider="manual", **CUSTOMER)
        assert not ExhibitionOrder.objects.filter(event=event).exists()


@pytest.mark.django_db
def test_free_price_variation_and_paid_and_included_addons_are_taxed(event):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event, includes_tax=False)
        set_net(event, True)
        base = product(event, vat, free_price=True)
        variation = ExhibitionProductVariation.objects.create(
            product=base, value={"en": "Large"}, price=Decimal("150.00")
        )
        category = ExhibitionProductCategory.objects.create(event=event, name={"en": "Extras"}, is_addon=True)
        addon = product(event, vat, "50.00", category=category)
        ExhibitionProductAddOn.objects.create(base_product=base, addon_category=category, min_count=0, max_count=1)
        included_category = ExhibitionProductCategory.objects.create(
            event=event, name={"en": "Included"}, is_addon=True
        )
        included = product(event, vat, "30.00", category=included_category)
        ExhibitionProductAddOn.objects.create(
            base_product=base, addon_category=included_category, min_count=0, max_count=1, price_included=True
        )
        order = place_exhibition_order(
            event,
            [base],
            variations=[variation],
            prices=[Decimal("200")],
            addons=[(0, addon, Decimal("1")), (0, included, Decimal("999"))],
            payment_provider="manual",
            **CUSTOMER,
        )
        assert order.total == Decimal("300")
        assert order.net_total == Decimal("250")
        assert order.tax_total == Decimal("50")
        assert order.positions.get(product=addon).price == Decimal("60")
        assert order.positions.get(product=included).price == Decimal("0")


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("display_net", [True, False])
def test_public_checkout_uses_gross_total_and_displays_tax_breakdown(event, display_net):
    with scopes_disabled():
        enable_plugin(event)
        set_net(event, display_net)
        item = product(event, rule(event, includes_tax=False))
        assert item.shop_price == Decimal("100" if display_net else "120")
    client = Client()
    listing = client.get(url(event, "public_call"))
    assert listing.status_code == 200
    assert "VAT" in listing.content.decode()
    assert ("100.00" if display_net else "120.00") in listing.content.decode()
    assert client.post(url(event, "shop"), {"product": [item.pk], "currency": event.currency}).status_code == 302
    assert client.post(url(event, "shop.checkout.details"), CUSTOMER).url == url(event, "shop.checkout.payment")
    assert client.post(url(event, "shop.checkout.payment"), {"payment": "manual"}).url == url(
        event, "shop.checkout.confirm"
    )
    confirm = client.get(url(event, "shop.checkout.confirm"))
    assert confirm.status_code == 200
    assert confirm.context["total"] == Decimal("120")
    assert confirm.context["net_total"] == Decimal("100")
    assert confirm.context["summary_entries"][0]["price"] == Decimal("100" if display_net else "120")
    assert ("plus 20% VAT" if display_net else "incl. 20% VAT") in confirm.content.decode()
    assert (
        client.post(
            url(event, "shop.checkout.confirm"), {"checkout_quote": confirm.context["checkout_quote"]}
        ).status_code
        == 302
    )

    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=event)
        assert order.total == Decimal("120")
    detail = client.get(url(event, "shop.order", code=order.code, secret=order.secret))
    assert detail.status_code == 200
    assert "VAT" in detail.content.decode()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_organizer_creates_taxed_order(event):
    with scopes_disabled():
        enable_plugin(event)
        user = User.objects.create_user(email="organizer@example.com", password="secret")
        team = event.organizer.teams.create(
            name="Organizer", all_events=True, can_change_orders=True, can_view_orders=True
        )
        team.members.add(user)
        item = product(event, rule(event, includes_tax=False))

    client = Client()
    client.force_login(user)
    response = client.post(
        url(event, "orders.add"),
        {**CUSTOMER, "products": [item.pk], "payment_status": "paid", "currency": event.currency},
    )
    assert response.status_code == 302
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=event)
        assert order.total == Decimal("120")
        assert order.net_total == Decimal("100")
    detail = client.get(url(event, "orders.detail", code=order.code))
    assert detail.status_code == 200
    assert "VAT" in detail.content.decode()


@pytest.mark.django_db
def test_deleting_tax_rule_requires_detaching_products_but_keeps_order_snapshot(event):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event, includes_tax=False)
        item = product(event, vat)
        order = place_exhibition_order(event, [item], payment_provider="manual", **CUSTOMER)
        with pytest.raises(RestrictedError):
            vat.delete()
        item.tax_rule = None
        item.save()
        vat.delete()
        order.refresh_from_db()
        assert order.total == Decimal("120")
        assert order.tax_total == Decimal("20")
        assert order.positions.get().tax_name == "VAT"


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_tax_delete_view_keeps_rule_used_by_exhibition_product(event):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event)
        item = product(event, vat)
        user = User.objects.create_user(email="tax-organizer@example.com", password="secret")
        team = event.organizer.teams.create(name="Organizer", all_events=True, can_change_event_settings=True)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    delete_url = url(event, "settings.tax.delete", pk=vat.pk)
    response = client.post(delete_url, follow=True)
    assert response.status_code == 200
    assert "can not be deleted" in response.content.decode()
    with scopes_disabled():
        assert ExhibitionTaxRule.objects.filter(pk=vat.pk).exists()
        item.refresh_from_db()
        assert item.tax_rule_id == vat.pk


@pytest.mark.django_db
def test_paid_taxed_invoice_displays_original_net_and_tax(event):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event, includes_tax=False)
        item = product(event, vat)
        order = place_exhibition_order(event, [item], payment_provider="manual", **CUSTOMER)
        order.mark_paid(provider="manual")
        text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(render_order_invoice_pdf(order))).pages)
        for value in ("Net total", "VAT", "20.00", "100.00", "120.00"):
            assert value in text


@pytest.mark.django_db
@pytest.mark.parametrize("include_tax", [True, False])
@pytest.mark.parametrize("net_display", [True, False])
def test_exhibition_price_and_bounds_match_ticket_get_price(event, include_tax, net_display):
    with scopes_disabled():
        enable_plugin(event)
        set_net(event, net_display)
        vat = rule(event, includes_tax=include_tax)
        bounds = {"free_price": True, "free_price_min": Decimal("120"), "free_price_max": Decimal("200")}
        ticket = Product.objects.create(
            event=event,
            name={"en": "Ticket"},
            default_price=Decimal("100"),
            tax_rule=ticket_rule(event, includes_tax=include_tax),
            **bounds,
        )
        booth = product(event, vat, **bounds)
        basis = "net" if net_display else "gross"
        minimum = booth.price_in_basis(Decimal("120"), basis)
        maximum = booth.price_in_basis(Decimal("200"), basis)
        chosen = (minimum + maximum) / 2
        for invalid in [minimum - Decimal("0.01"), maximum + Decimal("0.01")]:
            with pytest.raises(ValueError):
                get_price(ticket, custom_price=invalid, custom_price_is_net=net_display)
            with pytest.raises(ExhibitionOrderError):
                place_exhibition_order(event, [booth], prices=[invalid], payment_provider="manual", **CUSTOMER)
        expected = get_price(ticket, custom_price=chosen, custom_price_is_net=net_display)
        actual = place_exhibition_order(event, [booth], prices=[chosen], payment_provider="manual", **CUSTOMER)
        assert actual.total == expected.gross
        assert actual.net_total == expected.net
        assert actual.tax_total == expected.tax


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_public_free_price_follows_display_basis_and_retains_it_in_cart(event):
    with scopes_disabled():
        enable_plugin(event)
        set_net(event, False)
        item = product(event, rule(event, includes_tax=False), free_price=True, free_price_min=Decimal("100"))
    client = Client()
    listing = client.get(url(event, "public_call"))
    assert 'min="120.00"' in listing.content.decode()
    assert (
        client.post(
            url(event, "shop"),
            {"product": item.pk, f"price_{item.pk}": "119.99", "price_basis": "gross", "currency": event.currency},
        ).status_code
        == 302
    )
    assert not client.session.get(checkout_session_key(event), {}).get("prices")
    assert (
        client.post(
            url(event, "shop"),
            {"product": item.pk, f"price_{item.pk}": "150.00", "price_basis": "gross", "currency": event.currency},
        ).status_code
        == 302
    )
    cart = client.session[checkout_session_key(event)]
    assert cart["prices"] == ["150.00"]
    assert cart["price_basis"] == "gross"

    # The display preference changes, but the already chosen amount should not be silently reinterpreted.
    with scopes_disabled():
        set_net(event, True)
    listing = client.get(url(event, "public_call"))
    assert 'value="125.00"' in listing.content.decode()
    assert client.post(url(event, "shop.checkout.details"), CUSTOMER).url == url(event, "shop.checkout.payment")
    assert client.post(url(event, "shop.checkout.payment"), {"payment": "manual"}).url == url(
        event, "shop.checkout.confirm"
    )
    confirm = client.get(url(event, "shop.checkout.confirm"))
    assert confirm.context["total"] == Decimal("150")
    assert confirm.context["net_total"] == Decimal("125")
    assert confirm.context["summary_entries"][0]["price"] == Decimal("125")
    assert (
        client.post(
            url(event, "shop.checkout.confirm"), {"checkout_quote": confirm.context["checkout_quote"]}
        ).status_code
        == 302
    )
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=event)
        assert order.total == Decimal("150")
        assert order.tax_total == Decimal("25")


@pytest.mark.django_db
def test_organizer_free_price_is_gross_like_ticket_forced_custom_price(event):
    with scopes_disabled():
        enable_plugin(event)
        set_net(event, True)
        vat = rule(event, includes_tax=False)
        ticket = Product.objects.create(
            event=event, name={"en": "Ticket"}, default_price=100, tax_rule=ticket_rule(event, includes_tax=False)
        )
        booth = product(event, vat, free_price=True)
        form = ExhibitionOrderPricesForm(event=event, line_items=[(booth, None)])
        assert form.fields[f"price_{booth.pk}"].initial == Decimal("120")
        override = Decimal("150")
        expected = get_price(ticket, custom_price=override, force_custom_price=True)
        actual = place_exhibition_order(
            event, [booth], prices=[override], check_availability=False, paid=True, **CUSTOMER
        )
        assert actual.total == expected.gross
        assert actual.net_total == expected.net
        assert actual.tax_total == expected.tax


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_tax_settings_crud_isolated_from_ticket_rules(event):
    with scopes_disabled():
        enable_plugin(event)
        event.settings.set("display_net_prices", False)
        core = ticket_rule(event, rate="7.00")
        user = User.objects.create_user(email="tax-admin@example.com", password="secret")
        team = event.organizer.teams.create(name="Organizer", all_events=True, can_change_event_settings=True)
        team.members.add(user)
    client = Client()
    client.force_login(user)

    def assert_tax_settings_layout(response, *, has_rules):
        assert response.status_code == 200
        soup = BeautifulSoup(response.content, "html.parser")
        assert len(soup.find_all(["h1", "h2"], string="Tax rules")) == 1
        form = soup.select_one("form#exhibition-tax-settings")
        assert form.select_one("input[name=display_net_prices]") is not None
        assert len(form.select("button[type=submit]")) == 1
        assert form.find_all(recursive=False)[-1].select_one("button.btn-save") is not None
        assert form.select_one(f'a[href="{url(event, "settings.tax.add")}"]') is not None
        assert (form.select_one("table.table-quotas") is not None) == has_rules
        return form

    assert_tax_settings_layout(client.get(url(event, "settings.tax")), has_rules=False)
    assert client.post(url(event, "settings.tax"), {"display_net_prices": "on"}).status_code == 302
    assert (
        client.post(
            url(event, "settings.tax.add"),
            {
                "name_0": "Exhibition VAT",
                "rate": "12.50",
                "price_includes_tax": "on",
            },
        ).status_code
        == 302
    )
    with scopes_disabled():
        vat = ExhibitionTaxRule.objects.get(event=event)
        assert vat.rate == Decimal("12.50")
        assert ExhibitorSettings.objects.get(event=event).display_net_prices
        event.refresh_from_db()
        assert not event.settings.display_net_prices
        assert TaxRule.objects.filter(pk=core.pk, rate=Decimal("7")).exists()
    populated_form = assert_tax_settings_layout(client.get(url(event, "settings.tax")), has_rules=True)
    assert populated_form.select_one("input[name=display_net_prices]").has_attr("checked")
    for action in ("edit", "delete"):
        assert populated_form.select_one(f'a[href="{url(event, f"settings.tax.{action}", pk=vat.pk)}"]') is not None
    assert client.get(url(event, "settings.tax.edit", pk=vat.pk)).status_code == 200
    assert (
        client.post(
            url(event, "settings.tax.edit", pk=vat.pk),
            {
                "name_0": "Exhibition VAT",
                "rate": "20",
            },
        ).status_code
        == 302
    )
    assert client.post(url(event, "settings.tax.delete", pk=vat.pk)).status_code == 302
    with scopes_disabled():
        assert not ExhibitionTaxRule.objects.filter(pk=vat.pk).exists()
        assert TaxRule.objects.filter(pk=core.pk).exists()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("variation", [False, True])
def test_stale_catalog_price_basis_requires_fresh_selection(event, variation):
    with scopes_disabled():
        enable_plugin(event)
        item = product(event, rule(event, includes_tax=False), free_price=True)
        if variation:
            option = ExhibitionProductVariation.objects.create(product=item, value={"en": "Large"}, price=100)
    client = Client()
    listing = client.get(url(event, "public_call"))
    assert listing.context["price_basis"] == "gross"
    with scopes_disabled():
        set_net(event, True)
    selection = (
        {"variation": option.pk, f"price_{item.pk}_{option.pk}": "120.00"}
        if variation
        else {"product": item.pk, f"price_{item.pk}": "120.00"}
    )
    response = client.post(url(event, "shop"), {**selection, "price_basis": "gross", "currency": event.currency})
    assert response.status_code == 302
    assert not client.session.get(checkout_session_key(event), {}).get("products")
    response = client.post(url(event, "shop"), {**selection, "price_basis": "net", "currency": event.currency})
    assert response.status_code == 302
    assert client.session[checkout_session_key(event)]["price_basis"] == "net"


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_tax_change_requires_new_confirmation(event):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event, includes_tax=False, rate="10")
        item = product(event, vat)
    client = Client()
    client.get(url(event, "public_call"))
    client.post(url(event, "shop"), {"product": item.pk, "currency": event.currency})
    client.post(url(event, "shop.checkout.details"), CUSTOMER)
    client.post(url(event, "shop.checkout.payment"), {"payment": "manual"})
    confirm = client.get(url(event, "shop.checkout.confirm"))
    assert confirm.context["total"] == Decimal("110")
    with scopes_disabled():
        vat.rate = Decimal("20")
        vat.save()
    response = client.post(url(event, "shop.checkout.confirm"), {"checkout_quote": confirm.context["checkout_quote"]})
    assert response.url == url(event, "shop.checkout.confirm")
    with scopes_disabled():
        assert not ExhibitionOrder.objects.filter(event=event).exists()
    fresh = client.get(url(event, "shop.checkout.confirm"))
    assert fresh.context["total"] == Decimal("120")
    client.post(url(event, "shop.checkout.confirm"), {"checkout_quote": fresh.context["checkout_quote"]})
    with scopes_disabled():
        assert ExhibitionOrder.objects.get(event=event).total == Decimal("120")


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_tax_management_requires_permission_and_event_scope(event):
    with scopes_disabled():
        enable_plugin(event)
        own_rule = rule(event)
        other = Event.objects.create(
            organizer=event.organizer, name="Other", slug="other-tax", live=True, date_from=now()
        )
        foreign_rule = rule(other)
        manager = User.objects.create_user(email="tax-admin@example.com", password="secret")
        reviewer = User.objects.create_user(email="read-only@example.com", password="secret")
        team = event.organizer.teams.create(name="Tax managers", all_events=False, can_change_event_settings=True)
        team.limit_events.add(event)
        team.members.add(manager)
        read_only = event.organizer.teams.create(name="Read-only", all_events=True, can_view_orders=True)
        read_only.members.add(reviewer)
    client = Client()
    client.force_login(manager)
    assert client.get(url(event, "settings.tax.edit", pk=own_rule.pk)).status_code == 200
    assert client.get(url(event, "settings.tax.edit", pk=foreign_rule.pk)).status_code == 404
    assert client.post(url(event, "settings.tax.delete", pk=foreign_rule.pk)).status_code == 404
    client.force_login(reviewer)
    assert client.get(url(event, "settings.tax")).status_code == 403
    assert client.post(url(event, "settings.tax.delete", pk=own_rule.pk)).status_code == 403
    with scopes_disabled():
        assert ExhibitionTaxRule.objects.filter(pk=own_rule.pk).exists()
        assert ExhibitionTaxRule.objects.filter(pk=foreign_rule.pk).exists()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_original_prices_use_the_same_net_gross_basis(event):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event, includes_tax=False)
        booth = product(event, vat, price="100", original_price=Decimal("150"))
        varied = product(event, vat, original_price=Decimal("200"))
        option = ExhibitionProductVariation.objects.create(product=varied, value={"en": "Large"}, price=Decimal("120"))
        assert booth.original_price_for_display(booth.shop_price) == Decimal("180")
        assert varied.original_price_for_display(option.shop_price, option) == Decimal("240")
        set_net(event, True)
        assert booth.original_price_for_display(booth.shop_price) == Decimal("150")
        assert varied.original_price_for_display(option.shop_price, option) == Decimal("200")


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("display_net", [True, False])
@pytest.mark.parametrize("max_count", [1, 2])
def test_discounted_addon_displays_tax_label(event, display_net, max_count):
    with scopes_disabled():
        enable_plugin(event)
        set_net(event, display_net)
        vat = rule(event, includes_tax=False)
        base = product(event, vat)
        category = ExhibitionProductCategory.objects.create(event=event, name={"en": "Extras"}, is_addon=True)
        addon = product(event, vat, "50.00", category=category, original_price=Decimal("75"))
        addon_rule = ExhibitionProductAddOn.objects.create(
            base_product=base, addon_category=category, min_count=0, max_count=max_count
        )
    client = Client()
    assert client.post(url(event, "shop"), {"product": [base.pk], "currency": event.currency}).url == url(
        event, "shop.checkout.addons"
    )
    response = client.get(url(event, "shop.checkout.addons"))
    assert response.status_code == 200
    soup = BeautifulSoup(response.content, "html.parser")
    if max_count == 1:
        choice = soup.select_one(f'input[name="addon_0_{addon_rule.pk}"][value="{addon.pk}"]').find_parent("label")
    else:
        choice = soup.select_one(f'input[name="addon_0_{addon_rule.pk}_{addon.pk}"]').find_parent("tr")
    assert ("50.00" if display_net else "60.00") in choice.select_one("ins").get_text()
    assert ("75.00" if display_net else "90.00") in choice.select_one("del").get_text()
    assert ("plus 20% VAT" if display_net else "incl. 20% VAT") in choice.get_text()


@pytest.mark.django_db
def test_organizer_product_choices_share_event_tax_settings(event):
    with scopes_disabled():
        vat = rule(event, includes_tax=False)
        ExhibitorSettings.objects.create(event=event, display_net_prices=True)
        product(event, vat)
        product(event, vat)
        varied = product(event, vat)
        ExhibitionProductVariation.objects.create(product=varied, value={"en": "Small"}, price=Decimal("50"))
        ExhibitionProductVariation.objects.create(product=varied, value={"en": "Large"}, price=Decimal("60"))
        with CaptureQueriesContext(connection) as captured:
            form = ExhibitionOrderProductsForm(event=event)
            labels = [str(field.label) for field in form.fields.values()]
        assert len(labels) == 4
        assert all("plus 20% VAT" in label for label in labels)
        assert sum("exhibition_exhibitorsettings" in query["sql"] for query in captured) == 1
        assert not any('FROM "base_event"' in query["sql"] for query in captured)


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_taxed_product_quantity_checkout_enforces_bounds_and_snapshots(event):
    with scopes_disabled():
        enable_plugin(event)
        set_net(event, True)
        booth = product(event, rule(event, includes_tax=False), min_per_order=2, max_per_order=3, free_price=True)
    client = Client()
    selection = {f"price_{booth.pk}": "125", "price_basis": "net", "currency": event.currency}
    for quantity in ("1", "4"):
        client.post(url(event, "shop"), {**selection, f"quantity_{booth.pk}": quantity})
        assert not client.session.get(checkout_session_key(event), {}).get("products")
    assert client.post(url(event, "shop"), {**selection, f"quantity_{booth.pk}": "3"}).url == url(
        event, "shop.checkout.details"
    )
    assert client.session[checkout_session_key(event)]["products"] == [booth.pk] * 3
    client.post(url(event, "shop.checkout.details"), CUSTOMER)
    client.post(url(event, "shop.checkout.payment"), {"payment": "manual"})
    confirmation = client.get(url(event, "shop.checkout.confirm"))
    assert confirmation.context["total"] == Decimal("450")
    assert confirmation.context["net_total"] == Decimal("375")
    client.post(url(event, "shop.checkout.confirm"), {"checkout_quote": confirmation.context["checkout_quote"]})
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=event)
        assert order.total == Decimal("450")
        assert order.positions.filter(price=Decimal("150"), tax_value=Decimal("25")).count() == 3


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_taxed_shop_uses_independent_jpy_currency_and_snapshots(event):
    with scopes_disabled():
        event.currency = "EUR"
        event.save()
        enable_plugin(event)
        ExhibitionCurrency.objects.update_or_create(event=event, defaults={"currency": "JPY"})
        set_net(event, True)
        item = product(event, rule(event, includes_tax=False, rate="10"), "105.00", free_price=True)
        assert item.shop_price == Decimal("105")
    client = Client()
    listing = client.get(url(event, "public_call"))
    assert listing.context["exhibition_currency"] == "JPY"
    assert 'min="105"' in listing.content.decode()
    selection = {"product": item.pk, f"price_{item.pk}": "105", "currency": "JPY", "price_basis": "net"}
    assert client.post(url(event, "shop"), selection).url == url(event, "shop.checkout.details")
    assert client.post(url(event, "shop.checkout.details"), CUSTOMER).url == url(event, "shop.checkout.payment")
    assert client.post(url(event, "shop.checkout.payment"), {"payment": "manual"}).url == url(
        event, "shop.checkout.confirm"
    )
    confirm = client.get(url(event, "shop.checkout.confirm"))
    assert confirm.context["total"] == Decimal("116")
    assert confirm.context["net_total"] == Decimal("105")
    client.post(url(event, "shop.checkout.confirm"), {"checkout_quote": confirm.context["checkout_quote"]})
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=event)
        assert order.currency == "JPY"
        assert order.total == Decimal("116")
        assert order.tax_total == Decimal("11")
        ExhibitionCurrency.objects.filter(event=event).update(currency="USD")
        order.refresh_from_db()
        assert order.currency == "JPY"
        assert order.tax_total == Decimal("11")
        assert event.currency == "EUR"


@pytest.mark.django_db
def test_tax_migration_preserves_populated_stripe_baseline(event):
    from exhibition.models import ExhibitionStripeCheckout

    previous = ("exhibition", "0052_exhibition_stripe_checkout")
    target = ("exhibition", "0053_exhibition_tax_rules")
    with scopes_disabled():
        enable_plugin(event)
        settings = ExhibitorSettings.objects.create(event=event, device_default_count=3)
        item = product(event, price="100")
        order = place_exhibition_order(event, [item], payment_provider="manual", **CUSTOMER)
        checkout = ExhibitionStripeCheckout.objects.create(
            order=order,
            state="expired",
            amount_minor=10000,
            currency=order.currency,
            stripe_api_account="acct_test",
            livemode=False,
            success_url="https://example.test/success",
            cancel_url="https://example.test/cancel",
        )
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        executor = MigrationExecutor(connection)
        assert executor.loader.graph.leaf_nodes("exhibition") == [target]
        executor.migrate([previous])
        try:
            assert "exhibition_exhibitiontaxrule" not in connection.introspection.table_names()
        finally:
            MigrationExecutor(connection).migrate([target])
        assert target in MigrationExecutor(connection).loader.applied_migrations
        settings.refresh_from_db()
        order.refresh_from_db()
        checkout.refresh_from_db()
        assert settings.device_default_count == 3
        assert not settings.display_net_prices
        assert order.total == Decimal("100")
        assert order.positions.get().tax_value == Decimal("0")
        assert checkout.amount_minor == 10000
        assert checkout.state == "expired"


@pytest.mark.django_db
@pytest.mark.parametrize("display_net", [True, False])
def test_checkout_summary_reuses_taxed_prices_and_currency(event, display_net):
    with scopes_disabled():
        enable_plugin(event)
        set_net(event, display_net)
        ExhibitionCurrency.objects.update_or_create(event=event, defaults={"currency": "JPY"})
        vat = rule(event, includes_tax=False)
        base = product(event, vat, free_price=True, original_price=Decimal("200"))
        variation = ExhibitionProductVariation.objects.create(
            product=base, value={"en": "Large"}, price=Decimal("100"), original_price=Decimal("180")
        )
        regular = product(event, vat)
        category = ExhibitionProductCategory.objects.create(event=event, name={"en": "Extras"}, is_addon=True)
        addon = product(event, vat, "50", category=category, original_price=Decimal("75"))
        paid_rule = ExhibitionProductAddOn.objects.create(
            base_product=base, addon_category=category, min_count=0, max_count=1
        )
        included_category = ExhibitionProductCategory.objects.create(
            event=event, name={"en": "Included"}, is_addon=True
        )
        included = product(event, vat, "30", category=included_category, original_price=Decimal("40"))
        included_rule = ExhibitionProductAddOn.objects.create(
            base_product=base, addon_category=included_category, min_count=0, max_count=1, price_included=True
        )
        cart = {
            "products": [base.pk, base.pk, regular.pk],
            "variations": [variation.pk, variation.pk, None],
            "prices": ["125", "135", None],
            "price_basis": "net",
            "currency": "JPY",
            "addons": [
                {"base_index": idx, "product_id": prod.pk, "rule_id": add_rule.pk}
                for idx in range(2)
                for prod, add_rule in [(addon, paid_rule), (included, included_rule)]
            ],
        }
        view = ShopCheckoutMixin()
        view.request = SimpleNamespace(event=event, session={checkout_session_key(event): cart})
        assert view.currency == "JPY"
        assert view.total == Decimal("552")
        assert view.net_total == Decimal("460")
        assert view.tax_breakdown == [{"name": "VAT", "rate": Decimal("20"), "amount": Decimal("92")}]
        with CaptureQueriesContext(connection) as captured:
            entries = view.summary_entries
        assert not any(ExhibitionCurrency._meta.db_table in query["sql"] for query in captured)
        assert len(entries) == 3
        assert [entry["price"] for entry in entries] == [
            Decimal(value) for value in (("125", "135", "100") if display_net else ("150", "162", "120"))
        ]
        assert entries[2]["original_price"] is None
        for entry in entries[:2]:
            assert entry["original_price"] == Decimal("180" if display_net else "216")
            assert entry["variation"].pk == variation.pk
            by_id = {item["product"].pk: item for item in entry["addons"]}
            assert by_id[addon.pk]["price"] == Decimal("50" if display_net else "60")
            assert by_id[addon.pk]["original_price"] == Decimal("75" if display_net else "90")
            assert by_id[included.pk]["price"] == Decimal("0")
            assert by_id[included.pk]["original_price"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("locale", "rate", "formatted_rate"),
    [("en", "19.50", "19.50%"), ("de", "19.50", "19,50%"), ("en", "20.00", "20%"), ("de", "20.00", "20%")],
)
def test_tax_rate_in_email_and_invoice_uses_recipient_locale(event, locale, rate, formatted_rate):
    with scopes_disabled():
        enable_plugin(event)
        item = product(event, rule(event, includes_tax=False, rate=rate))
        order = place_exhibition_order(event, [item], payment_provider="manual", **CUSTOMER)
        with override(locale):
            assert formatted_rate in order_product_list(order)
            pdf = render_order_invoice_pdf(order)
            assert formatted_rate in "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
