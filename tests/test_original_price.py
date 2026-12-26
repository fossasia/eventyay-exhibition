from decimal import Decimal

import pytest
from bs4 import BeautifulSoup
from django.test import Client, override_settings
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models.auth import User

from exhibition.models import (
    ExhibitionOrder,
    ExhibitionProduct,
    ExhibitionProductAddOn,
    ExhibitionProductCategory,
    ExhibitionProductVariation,
    get_exhibition_currency,
)

CUSTOMER_DATA = {
    "organization_name": "Acme Inc",
    "name": "Ada Lovelace",
    "email": "ada@example.com",
}


def _url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


@pytest.fixture
def shop_event(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        event.settings.set("payment_manual__enabled", True)
    return event


def _product(event, name="Booth", price="50.00", **kwargs):
    return ExhibitionProduct.objects.create(event=event, name={"en": name}, price=Decimal(price), **kwargs)


def _del_text(html):
    return [del_tag.get_text() for del_tag in BeautifulSoup(html, "html.parser").select("del")]


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_organizer_can_create_edit_and_clear_original_price(shop_event):
    with scopes_disabled():
        user = User.objects.create_user(email="organizer@example.com", password="secret", fullname="Organizer")
        team = shop_event.organizer.teams.create(name="Organizers", all_events=True, can_change_event_settings=True)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    data = {
        "name_0": "Booth",
        "purpose": "exhibition",
        "price": "50.00",
        "original_price": "100.00",
        "active": "on",
    }
    form_html = client.get(_url(shop_event, "products.add")).content.decode()
    assert 'name="original_price"' in form_html
    assert form_html.index('name="free_price_max"') < form_html.index('name="original_price"')
    assert client.post(_url(shop_event, "products.add"), data).status_code == 302
    with scopes_disabled():
        product = ExhibitionProduct.objects.get(event=shop_event)
        assert product.original_price == Decimal("100.00")
        assert product.price == Decimal("50.00")
    edit_url = _url(shop_event, "products.edit", pk=product.pk)
    assert client.post(edit_url, {**data, "original_price": "invalid"}).status_code == 200
    with scopes_disabled():
        product.refresh_from_db()
        assert product.original_price == Decimal("100.00")
    assert client.post(edit_url, {**data, "original_price": "-1.00"}).status_code == 200
    with scopes_disabled():
        product.refresh_from_db()
        assert product.original_price == Decimal("100.00")
    assert client.post(edit_url, {**data, "original_price": "120.00"}).status_code == 302
    with scopes_disabled():
        product.refresh_from_db()
        assert product.original_price == Decimal("120.00")
    assert client.post(edit_url, {**data, "original_price": ""}).status_code == 302
    with scopes_disabled():
        product.refresh_from_db()
        assert product.original_price is None
        assert product.price == Decimal("50.00")


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize(
    "original_price,expected",
    [(None, False), ("-1.00", False), ("0.00", False), ("40.00", False), ("50.00", False), ("100.00", True)],
)
def test_only_higher_original_price_is_displayed(shop_event, original_price, expected):
    with scopes_disabled():
        product = _product(shop_event, original_price=Decimal(original_price) if original_price is not None else None)
    html = Client().get(_url(shop_event, "public_call")).content.decode()
    row = BeautifulSoup(html, "html.parser").select_one(f"#exhibition-product-{product.pk}")
    assert row is not None
    assert bool(row.select_one(".price del")) == expected
    if expected:
        assert "100.00" in row.select_one(".price del").get_text()
        assert "50.00" in row.select_one(".price ins").get_text()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_variation_original_price_overrides_or_inherits_product_price(shop_event):
    with scopes_disabled():
        product = _product(shop_event, original_price=Decimal("100.00"))
        for name, price, original_price in (
            ("Inherited", "50.00", None),
            ("Custom", "60.00", "150.00"),
            ("No discount", "70.00", "60.00"),
            ("Zero override", "50.00", "0.00"),
        ):
            ExhibitionProductVariation.objects.create(
                product=product,
                value={"en": name},
                price=Decimal(price),
                original_price=Decimal(original_price) if original_price is not None else None,
            )
    html = Client().get(_url(shop_event, "public_call")).content.decode()
    rows = BeautifulSoup(html, "html.parser").select(f"#exhibition-product-{product.pk} .variation-option")
    by_name = {row.h5.get_text(strip=True): row for row in rows}
    assert "100.00" in by_name["Inherited"].select_one(".price del").get_text()
    assert "50.00" in by_name["Inherited"].select_one(".price ins").get_text()
    assert "150.00" in by_name["Custom"].select_one(".price del").get_text()
    assert "60.00" in by_name["Custom"].select_one(".price ins").get_text()
    assert by_name["No discount"].select_one(".price del") is None
    assert by_name["Zero override"].select_one(".price del") is None


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("has_variation", [False, True])
def test_free_price_input_is_wrapped_in_ticket_style_comparison_markup(shop_event, has_variation):
    with scopes_disabled():
        product = _product(shop_event, original_price=Decimal("100.00"), free_price=True)
        if has_variation:
            ExhibitionProductVariation.objects.create(product=product, value={"en": "Large"})
    html = Client().get(_url(shop_event, "public_call")).content.decode()
    row = BeautifulSoup(html, "html.parser").select_one(f"#exhibition-product-{product.pk}")
    assert "100.00" in row.select_one(".price del").get_text()
    assert row.select_one(".price ins input.input-product-price")["value"] == "50.00"


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize(
    "free_price,chosen_price,expected_discount",
    [(False, "1.00", True), (True, "75.00", True), (True, "100.00", False), (True, "120.00", False)],
)
def test_checkout_original_price_is_cosmetic(shop_event, free_price, chosen_price, expected_discount):
    with scopes_disabled():
        product = _product(shop_event, original_price=Decimal("100.00"), free_price=free_price)
    client = Client()
    assert (
        client.post(
            _url(shop_event, "shop"),
            {
                "currency": get_exhibition_currency(shop_event),
                "product": str(product.pk),
                f"price_{product.pk}": chosen_price,
            },
        ).status_code
        == 302
    )
    assert client.post(_url(shop_event, "shop.checkout.details"), CUSTOMER_DATA).status_code == 302
    assert client.post(_url(shop_event, "shop.checkout.payment"), {"payment": "manual"}).status_code == 302
    confirm = client.get(_url(shop_event, "shop.checkout.confirm"))
    assert confirm.status_code == 200
    summary = confirm.context["summary_entries"][0]
    charged = Decimal(chosen_price if free_price else "50.00")
    assert summary["price"] == charged
    assert summary["original_price"] == (Decimal("100.00") if expected_discount else None)
    assert any("100.00" in t for t in _del_text(confirm.content)) == expected_discount
    assert confirm.context["total"] == charged
    assert client.post(_url(shop_event, "shop.checkout.confirm")).status_code == 302
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=shop_event)
        assert order.total == charged
        assert order.positions.get().price == charged


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_variation_checkout_uses_the_selected_variation_comparison_price(shop_event):
    with scopes_disabled():
        product = _product(shop_event, original_price=Decimal("100.00"))
        variation = ExhibitionProductVariation.objects.create(
            product=product,
            value={"en": "Large"},
            price=Decimal("80.00"),
        )
    client = Client()
    assert (
        client.post(
            _url(shop_event, "shop"), {"currency": get_exhibition_currency(shop_event), "variation": str(variation.pk)}
        ).status_code
        == 302
    )
    client.post(_url(shop_event, "shop.checkout.details"), CUSTOMER_DATA)
    client.post(_url(shop_event, "shop.checkout.payment"), {"payment": "manual"})
    confirm = client.get(_url(shop_event, "shop.checkout.confirm"))
    assert confirm.status_code == 200
    assert confirm.context["summary_entries"][0]["original_price"] == Decimal("100.00")
    assert confirm.context["total"] == Decimal("80.00")
    assert any("100.00" in text for text in _del_text(confirm.content))


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_zero_variation_override_is_not_replaced_at_checkout(shop_event):
    with scopes_disabled():
        product = _product(shop_event, original_price=Decimal("100.00"))
        variation = ExhibitionProductVariation.objects.create(
            product=product, value={"en": "Large"}, price=Decimal("50.00"), original_price=Decimal("0.00")
        )
    client = Client()
    client.post(
        _url(shop_event, "shop"), {"currency": get_exhibition_currency(shop_event), "variation": str(variation.pk)}
    )
    client.post(_url(shop_event, "shop.checkout.details"), CUSTOMER_DATA)
    client.post(_url(shop_event, "shop.checkout.payment"), {"payment": "manual"})
    confirm = client.get(_url(shop_event, "shop.checkout.confirm"))
    assert confirm.status_code == 200
    assert confirm.context["summary_entries"][0]["original_price"] is None
    assert not _del_text(confirm.content)


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_product_original_price_respects_currency_precision(shop_event):
    with scopes_disabled():
        shop_event.currency = "JPY"
        shop_event.save(update_fields=["currency"])
        user = User.objects.create_user(email="organizer@example.com", password="secret", fullname="Organizer")
        team = shop_event.organizer.teams.create(name="Organizers", all_events=True, can_change_event_settings=True)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    data = {"name_0": "Booth", "purpose": "exhibition", "price": "50", "original_price": "100.10", "active": "on"}
    response = client.post(_url(shop_event, "products.add"), data)
    assert response.status_code == 200
    assert "original_price" in response.context["form"].errors
    with scopes_disabled():
        assert not ExhibitionProduct.objects.filter(event=shop_event).exists()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("price_included", [True, False])
@pytest.mark.parametrize("addon_price", ["0.00", "10.00"])
def test_addon_original_price_does_not_confuse_included_packages(shop_event, price_included, addon_price):
    with scopes_disabled():
        category = ExhibitionProductCategory.objects.create(event=shop_event, name={"en": "Add-ons"}, is_addon=True)
        product = _product(shop_event)
        addon = _product(shop_event, price=addon_price, original_price=Decimal("15.00"), category=category)
        rule = ExhibitionProductAddOn.objects.create(
            base_product=product,
            addon_category=category,
            min_count=1,
            max_count=1,
            price_included=price_included,
        )
    client = Client()
    client.post(_url(shop_event, "shop"), {"currency": get_exhibition_currency(shop_event), "product": str(product.pk)})
    addons_page = client.get(_url(shop_event, "shop.checkout.addons"))
    assert any("15.00" in text for text in _del_text(addons_page.content)) == (not price_included)
    client.post(_url(shop_event, "shop.checkout.addons"), {f"addon_0_{rule.pk}": str(addon.pk)})
    client.post(_url(shop_event, "shop.checkout.details"), CUSTOMER_DATA)
    client.post(_url(shop_event, "shop.checkout.payment"), {"payment": "manual"})
    confirm = client.get(_url(shop_event, "shop.checkout.confirm"))
    assert confirm.status_code == 200
    assert confirm.context["total"] == Decimal("50.00") + (Decimal("0.00") if price_included else Decimal(addon_price))
    assert any("15.00" in text for text in _del_text(confirm.content)) == (not price_included)
