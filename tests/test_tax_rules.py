from decimal import Decimal
from io import BytesIO

import pytest
from django.db.models import RestrictedError
from django.test import Client, override_settings
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scopes_disabled
from eventyay.base.models import Event, Product, TaxRule
from eventyay.base.models.auth import User
from eventyay.base.services.pricing import get_price
from pypdf import PdfReader

from exhibition.forms import ExhibitionOrderPricesForm, ExhibitionProductForm
from exhibition.invoice import render_order_invoice_pdf
from exhibition.mail import order_product_list
from exhibition.models import (
    ExhibitionOrder,
    ExhibitionOrderError,
    ExhibitionProduct,
    ExhibitionProductAddOn,
    ExhibitionProductCategory,
    ExhibitionProductVariation,
)
from exhibition.orders import place_exhibition_order
from exhibition.shop import checkout_session_key

CUSTOMER = {"organization_name": "Acme", "name": "Ada", "email": "ada@example.com"}
FORM_DATA = {"name_0": "Booth", "purpose": "exhibition", "price": "100.00", "active": "on"}


def url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


def rule(event, includes_tax=True, rate="20.00", **kwargs):
    return TaxRule.objects.create(
        event=event, name={"en": "VAT"}, rate=Decimal(rate), price_includes_tax=includes_tax, **kwargs
    )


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
def test_tax_rule_form_is_event_scoped_and_rejects_country_dependent_rules(event):
    with scopes_disabled():
        own_rule = rule(event)
        foreign_event = Event.objects.create(
            organizer=event.organizer, name="Other", slug="other", live=True, date_from=now()
        )
        foreign_rule = rule(foreign_event)
        unsupported = rule(event, eu_reverse_charge=True, home_country="DE")
        custom = rule(event, custom_rules='[{"action": "block"}]')

        form = ExhibitionProductForm(data={**FORM_DATA, "tax_rule": own_rule.pk}, event=event)
        assert form.is_valid(), form.errors
        form.instance.event = event
        assert form.save().tax_rule_id == own_rule.pk
        for invalid in [foreign_rule, unsupported, custom]:
            form = ExhibitionProductForm(data={**FORM_DATA, "tax_rule": invalid.pk}, event=event)
            assert not form.is_valid()
            assert "tax_rule" in form.errors


@pytest.mark.django_db
def test_rule_changed_to_country_dependent_prevents_placing_order(event):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event)
        item = product(event, vat)
        vat.custom_rules = '[{"action": "block"}]'
        vat.save()
        with pytest.raises(ExhibitionOrderError, match="unsupported tax rule"):
            place_exhibition_order(event, [item], payment_provider="manual", **CUSTOMER)
        assert not ExhibitionOrder.objects.filter(event=event).exists()


@pytest.mark.django_db
def test_free_price_variation_and_paid_and_included_addons_are_taxed(event):
    with scopes_disabled():
        enable_plugin(event)
        vat = rule(event, includes_tax=False)
        event.settings.set("display_net_prices", True)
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
        event.settings.set("display_net_prices", display_net)
        item = product(event, rule(event, includes_tax=False))
        assert item.shop_price == Decimal("100" if display_net else "120")
    client = Client()
    listing = client.get(url(event, "public_call"))
    assert listing.status_code == 200
    assert "VAT" in listing.content.decode()
    assert ("100.00" if display_net else "120.00") in listing.content.decode()
    assert client.post(url(event, "shop"), {"product": [item.pk]}).status_code == 302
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
    assert client.post(url(event, "shop.checkout.confirm")).status_code == 302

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
    response = client.post(url(event, "orders.add"), {**CUSTOMER, "products": [item.pk], "payment_status": "paid"})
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
    delete_url = reverse(
        "control:event.settings.tax.delete",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, "rule": vat.pk},
    )
    response = client.post(delete_url, follow=True)
    assert response.status_code == 200
    assert "in use and cannot be deleted" in response.content.decode()
    with scopes_disabled():
        assert TaxRule.objects.filter(pk=vat.pk).exists()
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
        event.settings.set("display_net_prices", net_display)
        vat = rule(event, includes_tax=include_tax)
        bounds = {"free_price": True, "free_price_min": Decimal("120"), "free_price_max": Decimal("200")}
        ticket = Product.objects.create(
            event=event, name={"en": "Ticket"}, default_price=Decimal("100"), tax_rule=vat, **bounds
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
        event.settings.set("display_net_prices", False)
        item = product(event, rule(event, includes_tax=False), free_price=True, free_price_min=Decimal("100"))
    client = Client()
    listing = client.get(url(event, "public_call"))
    assert 'min="120.00"' in listing.content.decode()
    assert client.post(url(event, "shop"), {"product": item.pk, f"price_{item.pk}": "119.99"}).status_code == 302
    assert not client.session.get(checkout_session_key(event), {}).get("prices")
    assert client.post(url(event, "shop"), {"product": item.pk, f"price_{item.pk}": "150.00"}).status_code == 302
    cart = client.session[checkout_session_key(event)]
    assert cart["prices"] == ["150.00"]
    assert cart["price_basis"] == "gross"

    # The display preference changes, but the already chosen amount should not be silently reinterpreted.
    with scopes_disabled():
        event.settings.set("display_net_prices", True)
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
    assert client.post(url(event, "shop.checkout.confirm")).status_code == 302
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=event)
        assert order.total == Decimal("150")
        assert order.tax_total == Decimal("25")


@pytest.mark.django_db
def test_organizer_free_price_is_gross_like_ticket_forced_custom_price(event):
    with scopes_disabled():
        enable_plugin(event)
        event.settings.set("display_net_prices", True)
        vat = rule(event, includes_tax=False)
        ticket = Product.objects.create(event=event, name={"en": "Ticket"}, default_price=100, tax_rule=vat)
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
