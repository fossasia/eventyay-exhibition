from decimal import Decimal

import pytest
from django.core import mail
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
)
from exhibition.orders import (
    ExhibitionOrderError,
    paid_products_lack_payment_method,
    place_exhibition_order,
)
from exhibition.shop import checkout_session_key

CUSTOMER_DATA = {
    "organization_name": "Acme Inc",
    "name": "Ada Lovelace",
    "email": "ada@example.com",
}


def _product(event, name="Supporter Booth", price="50.00", **kwargs):
    return ExhibitionProduct.objects.create(event=event, name={"en": name}, price=Decimal(price), **kwargs)


def _enable_plugin(event, *, manual_payment=True):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        if manual_payment:
            event.settings.set("payment_manual__enabled", True)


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


def _url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_organizer_can_enable_free_price_and_validate_bounds(event):
    client = _organizer_client(event)
    with scopes_disabled():
        product = _product(event, price="100.00")

    base_data = {
        "name_0": "Supporter Booth",
        "purpose": "exhibition",
        "includes_booth": "on",
        "price": "100.00",
        "free_price": "on",
        "free_price_min": "120.00",
        "free_price_max": "250.00",
        "active": "on",
    }

    bad_max_below_price = {**base_data, "free_price_min": "", "free_price_max": "80.00"}
    resp = client.post(_url(event, "products.edit", pk=product.pk), bad_max_below_price)
    assert resp.status_code == 200
    assert "Maximum price must be greater than or equal to the effective minimum" in resp.content.decode()

    bad_max_below_min = {**base_data, "free_price_min": "150.00", "free_price_max": "130.00"}
    resp = client.post(_url(event, "products.edit", pk=product.pk), bad_max_below_min)
    assert resp.status_code == 200
    assert "Maximum price must be greater than or equal to the effective minimum" in resp.content.decode()

    negative_min = {**base_data, "free_price_min": "-5.00"}
    resp = client.post(_url(event, "products.edit", pk=product.pk), negative_min)
    assert resp.status_code == 200
    assert "The minimum price must not be negative." in resp.content.decode()

    min_above_checkout_limit = {**base_data, "price": "0.00", "free_price_min": "100000001.00", "free_price_max": ""}
    resp = client.post(_url(event, "products.edit", pk=product.pk), min_above_checkout_limit)
    assert resp.status_code == 200
    assert "The effective minimum price must not be above 100000000" in resp.content.decode()

    with scopes_disabled():
        ExhibitionProductVariation.objects.create(product=product, value={"en": "Large booth"}, price=Decimal("300.00"))
    bad_max_below_variation = {**base_data, "free_price_max": "250.00"}
    resp = client.post(_url(event, "products.edit", pk=product.pk), bad_max_below_variation)
    assert resp.status_code == 200
    assert "every active variation" in resp.content.decode()

    with scopes_disabled():
        product.variations.update(price=Decimal("200.00"))

    ok_resp = client.post(_url(event, "products.edit", pk=product.pk), base_data)
    assert ok_resp.status_code == 302
    with scopes_disabled():
        product.refresh_from_db()
        assert product.free_price is True
        assert product.free_price_min == Decimal("120.00")
        assert product.free_price_max == Decimal("250.00")
        assert product.effective_min_price == Decimal("120.00")

    # Turning free_price off clears stored min/max bounds.
    disable_data = {**base_data}
    disable_data.pop("free_price")
    disable_resp = client.post(_url(event, "products.edit", pk=product.pk), disable_data)
    assert disable_resp.status_code == 302
    with scopes_disabled():
        product.refresh_from_db()
        assert product.free_price is False
        assert product.free_price_min is None
        assert product.free_price_max is None


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_addon_products_cannot_use_free_price_input(event):
    client = _organizer_client(event)
    with scopes_disabled():
        addon_cat = ExhibitionProductCategory.objects.create(event=event, name={"en": "Extras"}, is_addon=True)
        regular_cat = ExhibitionProductCategory.objects.create(event=event, name={"en": "Packages"}, is_addon=False)
        addon_prod = _product(event, "Extra Badge", price="20.00", category=addon_cat)
        _product(event, "Sponsor Tier", price="100.00", category=regular_cat, free_price=True)

    enable_resp = client.post(
        _url(event, "products.edit", pk=addon_prod.pk),
        {
            "name_0": "Extra Badge",
            "category": str(addon_cat.pk),
            "purpose": "sponsorship",
            "price": "20.00",
            "free_price": "on",
            "active": "on",
        },
    )
    assert enable_resp.status_code == 200
    assert "Add-on products cannot use free price input." in enable_resp.content.decode()
    with scopes_disabled():
        addon_prod.refresh_from_db()
        assert addon_prod.free_price is False

    cat_resp = client.post(
        _url(event, "products.categories.edit", pk=regular_cat.pk),
        {"name_0": "Packages", "is_addon": "on"},
    )
    assert cat_resp.status_code == 200
    assert "Categories containing products with free price input cannot be marked as add-on categories." in (
        cat_resp.content.decode()
    )
    with scopes_disabled():
        regular_cat.refresh_from_db()
        assert regular_cat.is_addon is False

        # Even if set on DB, add-on checkout uses fixed price and never applies custom free-price amounts.
        addon_prod.free_price = True
        addon_prod.save(update_fields=["free_price"])
        base = _product(event, "Main Stand", price="200.00")
        rule = ExhibitionProductAddOn.objects.create(
            base_product=base, addon_category=addon_cat, min_count=0, max_count=1
        )
        _enable_plugin(event)

    shop_client = Client()
    shop_client.post(_url(event, "shop"), {"product": str(base.pk)})
    addon_resp = shop_client.post(
        _url(event, "shop.checkout.addons"),
        {f"addon_0_{rule.pk}": str(addon_prod.pk), f"price_{addon_prod.pk}": "99.00"},
    )
    assert addon_resp.status_code == 302
    assert shop_client.session[checkout_session_key(event)]["addons"] == [
        {"base_index": 0, "product_id": addon_prod.pk, "price": "20.00", "rule_id": rule.pk}
    ]


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_public_checkout_free_price_validation_order_and_emails(event, django_capture_on_commit_callbacks):
    _enable_plugin(event, manual_payment=False)
    with scopes_disabled():
        product = _product(
            event,
            "Pay What You Want",
            price="50.00",
            free_price=True,
            free_price_min=Decimal("60.00"),
            free_price_max=Decimal("200.00"),
        )
        assert paid_products_lack_payment_method(event) is True
        event.settings.set("payment_manual__enabled", True)
        fixed = _product(event, "Fixed Booth", price="300.00", free_price=False)

    client = Client()
    call_html = client.get(_url(event, "public_call")).content.decode()
    assert f'name="price_{product.pk}"' in call_html
    assert 'min="60.00"' in call_html
    assert 'max="200.00"' in call_html
    assert f'id="price-error-exhibition-product-{product.pk}"' in call_html
    assert "free-price-validation.js" in call_html

    for bad_val in ("59.99", "200.01", "-10", "not-a-number"):
        bad_resp = client.post(
            _url(event, "shop"),
            {"product": str(product.pk), f"price_{product.pk}": bad_val},
        )
        assert bad_resp.status_code == 302
        assert bad_resp.url.endswith("#exhibition-packages")
        assert checkout_session_key(event) not in client.session

    # Tampered price on a fixed-price product is ignored.
    fixed_resp = client.post(
        _url(event, "shop"),
        {"product": str(fixed.pk), f"price_{fixed.pk}": "1.00"},
    )
    assert fixed_resp.status_code == 302
    assert client.session[checkout_session_key(event)]["prices"] == ["300.00"]

    mail.outbox.clear()
    ok_resp = client.post(
        _url(event, "shop"),
        {"product": str(product.pk), f"price_{product.pk}": "125.50"},
    )
    assert ok_resp.status_code == 302
    assert client.session[checkout_session_key(event)]["prices"] == ["125.50"]

    details_resp = client.post(_url(event, "shop.checkout.details"), CUSTOMER_DATA)
    assert details_resp.status_code == 302
    assert details_resp.url == _url(event, "shop.checkout.payment")

    confirm_page = client.post(_url(event, "shop.checkout.payment"), {"payment": "manual"})
    assert confirm_page.status_code == 302
    confirm_html = client.get(_url(event, "shop.checkout.confirm")).content.decode()
    assert "125.50" in confirm_html

    with django_capture_on_commit_callbacks(execute=True):
        place_resp = client.post(_url(event, "shop.checkout.confirm"))
    assert place_resp.status_code == 302

    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=event)
        assert order.total == Decimal("125.50")
        assert order.positions.get().price == Decimal("125.50")

    order_html = client.get(place_resp.url).content.decode()
    assert "125.50" in order_html
    assert len(mail.outbox) == 1
    assert "125.50" in mail.outbox[0].body


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_free_price_zero_min_and_mid_checkout_bound_change(event):
    _enable_plugin(event, manual_payment=True)
    with scopes_disabled():
        donation = _product(event, "Optional Donation", price="0.00", free_price=True)

    client = Client()
    assert (
        client.post(_url(event, "shop"), {"product": str(donation.pk), f"price_{donation.pk}": "0.00"}).status_code
        == 302
    )
    details = client.post(_url(event, "shop.checkout.details"), CUSTOMER_DATA)
    # 0.00 order skips payment directly to confirmation.
    assert details.url == _url(event, "shop.checkout.confirm")

    # Organizer raises minimum above the cart's 0.00 mid-checkout.
    with scopes_disabled():
        donation.free_price_min = Decimal("25.00")
        donation.save(update_fields=["free_price_min"])

    confirm_resp = client.get(_url(event, "shop.checkout.confirm"))
    assert confirm_resp.status_code == 302
    assert confirm_resp.url.endswith("#exhibition-packages")


@pytest.mark.django_db
def test_place_exhibition_order_rejects_out_of_bounds_free_price(event):
    _enable_plugin(event, manual_payment=True)
    with scopes_disabled():
        product = _product(
            event,
            "Bounded Package",
            price="100.00",
            free_price=True,
            free_price_min=Decimal("120.00"),
            free_price_max=Decimal("200.00"),
        )
        for invalid_price in (Decimal("119.99"), Decimal("200.01"), Decimal("NaN"), Decimal("200000000")):
            with pytest.raises(ExhibitionOrderError):
                place_exhibition_order(
                    event,
                    [product],
                    prices=[invalid_price],
                    payment_provider="manual",
                    **CUSTOMER_DATA,
                )
        assert not ExhibitionOrder.objects.filter(event=event).exists()

        order = place_exhibition_order(
            event,
            [product],
            prices=[Decimal("175.00")],
            payment_provider="manual",
            **CUSTOMER_DATA,
        )
        assert order.total == Decimal("175.00")
        assert order.positions.get().price == Decimal("175.00")


@pytest.mark.django_db
def test_free_price_rounds_before_validating_zero_decimal_currency(event):
    with scopes_disabled():
        event.currency = "JPY"
        event.save(update_fields=["currency"])
        product = _product(
            event,
            price="100.00",
            free_price=True,
            free_price_min=Decimal("100.00"),
            free_price_max=Decimal("100.00"),
        )

    assert product.resolve_custom_price(Decimal("100.49")) == Decimal("100")
    with pytest.raises(ExhibitionOrderError):
        product.resolve_custom_price(Decimal("100.50"))


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_variation_free_price_input_uses_selected_variation_amount(event):
    _enable_plugin(event, manual_payment=True)
    with scopes_disabled():
        product = _product(
            event,
            price="50.00",
            free_price=True,
            free_price_min=Decimal("60.00"),
            free_price_max=Decimal("200.00"),
        )
        variation = ExhibitionProductVariation.objects.create(
            product=product,
            value={"en": "Large booth"},
            price=Decimal("100.00"),
        )

        other = ExhibitionProductVariation.objects.create(
            product=product, value={"en": "Small booth"}, price=Decimal("75.00")
        )

    client = Client()
    call_html = client.get(_url(event, "public_call")).content.decode()
    assert f'name="price_{product.pk}_{variation.pk}"' in call_html
    assert f'name="price_{product.pk}_{other.pk}"' in call_html
    assert f'id="price-exhibition-variation-{variation.pk}"' in call_html
    assert 'value="100.00"' in call_html
    assert 'value="75.00"' in call_html
    assert 'min="100.00"' in call_html

    response = client.post(
        _url(event, "shop"),
        {
            "variation": str(variation.pk),
            f"price_{product.pk}_{variation.pk}": "125.00",
            f"price_{product.pk}_{other.pk}": "175.00",
        },
    )
    assert response.status_code == 302
    assert client.session[checkout_session_key(event)]["prices"] == ["125.00"]
    assert client.session[checkout_session_key(event)]["variations"] == [variation.pk]
    call_html = client.get(_url(event, "public_call")).content.decode()
    assert 'value="125.00"' in call_html
    assert 'value="75.00"' in call_html

    response = client.post(
        _url(event, "shop"),
        {
            "variation": [str(variation.pk), str(other.pk)],
            f"price_{product.pk}_{variation.pk}": "125.00",
            f"price_{product.pk}_{other.pk}": "175.00",
        },
    )
    assert response.status_code == 302
    assert client.session[checkout_session_key(event)]["prices"] == ["125.00", "175.00"]
    assert client.post(_url(event, "shop.checkout.details"), CUSTOMER_DATA).status_code == 302
    assert client.post(_url(event, "shop.checkout.payment"), {"payment": "manual"}).status_code == 302
    assert client.post(_url(event, "shop.checkout.confirm")).status_code == 302
    with scopes_disabled():
        order = ExhibitionOrder.objects.get(event=event)
        assert order.total == Decimal("300.00")
        assert dict(order.positions.values_list("variation_id", "price")) == {
            variation.pk: Decimal("125.00"),
            other.pk: Decimal("175.00"),
        }


@pytest.mark.django_db
def test_fractional_zero_decimal_currency_bounds(event):
    with scopes_disabled():
        event.currency = "JPY"
        event.save(update_fields=["currency"])
        product = _product(event, price="10.40", free_price=True, free_price_max=Decimal("20.50"))
        assert product.effective_min_price == Decimal("11")
        assert product.effective_max_price == Decimal("20")
        assert product.resolve_custom_price() == Decimal("11")
        with pytest.raises(ExhibitionOrderError):
            product.resolve_custom_price("10.40")
        with pytest.raises(ExhibitionOrderError):
            product.resolve_custom_price("20.50")
        assert product.resolve_custom_price("11") == Decimal("11")
        assert product.resolve_custom_price("20") == Decimal("20")


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_active_variation_bounds_use_final_variations_and_not_base_price(event):
    client = _organizer_client(event)
    with scopes_disabled():
        product = _product(event, price="200.00")
        variation = ExhibitionProductVariation.objects.create(
            product=product, value={"en": "Small"}, price=Decimal("100.00")
        )
    data = {
        "name_0": "Supporter Booth",
        "purpose": "exhibition",
        "includes_booth": "on",
        "price": "200.00",
        "free_price": "on",
        "free_price_max": "150.00",
        "active": "on",
    }
    assert client.post(_url(event, "products.edit", pk=product.pk), data).status_code == 302
    with scopes_disabled():
        variation.price = Decimal("100000001.00")
        variation.save(update_fields=["price"])
    response = client.post(_url(event, "products.edit", pk=product.pk), {**data, "free_price_max": ""})
    assert response.status_code == 200
    assert "highest amount checkout accepts" in response.content.decode()
    with scopes_disabled():
        variation.price = Decimal("180.00")
        variation.save(update_fields=["price"])
    response = client.post(
        _url(event, "products.edit", pk=product.pk),
        {
            **data,
            "variations-TOTAL_FORMS": "0",
            "variations-INITIAL_FORMS": "0",
        },
    )
    assert response.status_code == 200
    assert "every active variation" in response.content.decode()


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_product_editor_rejects_unrepresentable_retained_variation_bound(event):
    client = _organizer_client(event)
    with scopes_disabled():
        event.currency = "JPY"
        event.save(update_fields=["currency"])
        product = _product(event, price="5.00")
        ExhibitionProductVariation.objects.create(
            product=product, value={"en": "Fractional legacy price"}, price=Decimal("10.40")
        )
    response = client.post(
        _url(event, "products.edit", pk=product.pk),
        {
            "name_0": "Supporter Booth",
            "purpose": "exhibition",
            "includes_booth": "on",
            "price": "5",
            "free_price": "on",
            "free_price_max": "10",
            "active": "on",
        },
    )
    assert response.status_code == 200
    assert "every active variation" in response.content.decode()
