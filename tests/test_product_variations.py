import re
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from bs4 import BeautifulSoup
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django_scopes import scopes_disabled
from eventyay.base.models.auth import User
from eventyay.helpers.daterange import format_variation_sales_date
from PIL import Image

from exhibition.forms import ExhibitionOrderProductsForm, ExhibitionProductVariationsFormSet
from exhibition.models import (
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitionProductAddOn,
    ExhibitionProductCategory,
    ExhibitionProductVariation,
    ExhibitionQuota,
    ExhibitionQuotaExceeded,
    get_exhibition_currency,
)
from exhibition.orders import (
    ExhibitionOrderError,
    paid_products_lack_payment_method,
    place_exhibition_order,
)
from exhibition.shop import checkout_session_key, shop_products

CUSTOMER_DATA = {
    "organization_name": "Acme Inc",
    "name": "Ada Lovelace",
    "email": "ada@example.com",
}


def _product(event, name="Booth", price="1000.00", **kwargs):
    return ExhibitionProduct.objects.create(event=event, name={"en": name}, price=Decimal(price), **kwargs)


def _variation(product, value="Large", price=None, **kwargs):
    return ExhibitionProductVariation.objects.create(
        product=product,
        value={"en": value},
        price=Decimal(price) if price is not None else None,
        **kwargs,
    )


def _enable_manual_payment(event):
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
def test_variation_price_overrides_product_price(event):
    with scopes_disabled():
        _enable_manual_payment(event)
        product = _product(event, price="1000.00")
        large = _variation(product, "Large", price="1500.00")
        _variation(product, "Small")  # uses product price

        order = place_exhibition_order(event, [product], variations=[large], payment_provider="manual", **CUSTOMER_DATA)
        assert order.total == Decimal("1500.00")
        position = order.positions.get()
        assert position.variation_id == large.pk
        assert position.price == Decimal("1500.00")
        assert "Large" in str(position.name)


@pytest.mark.django_db
def test_product_with_variations_requires_a_choice(event):
    with scopes_disabled():
        _enable_manual_payment(event)
        product = _product(event)
        _variation(product, "Large")

        with pytest.raises(ExhibitionOrderError):
            place_exhibition_order(event, [product], payment_provider="manual", **CUSTOMER_DATA)


@pytest.mark.django_db
def test_variation_quota_sold_out_blocks_order(event):
    with scopes_disabled():
        _enable_manual_payment(event)
        product = _product(event)
        large = _variation(product, "Large", price="1200.00")
        small = _variation(product, "Small", price="800.00")
        quota = ExhibitionQuota.objects.create(event=event, name="Large booths", size=1)
        quota.variations.add(large)

        place_exhibition_order(event, [product], variations=[large], payment_provider="manual", **CUSTOMER_DATA)
        assert large.remaining_capacity() == 0
        assert small.remaining_capacity() is None

        with pytest.raises(ExhibitionQuotaExceeded):
            place_exhibition_order(
                event,
                [product],
                variations=[large],
                payment_provider="manual",
                email="bob@example.com",
                name="Bob",
                organization_name="Beta",
            )


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("creating", [True, False])
def test_organizer_can_manage_variations_on_product_form(event, creating):
    client = _organizer_client(event)
    with scopes_disabled():
        product = None if creating else _product(event, "Standard Booth")
    target = _url(event, "products.add") if creating else _url(event, "products.edit", pk=product.pk)
    response = client.get(target)
    assert response.status_code == 200
    assert b"Variations" in response.content
    assert b"variations-TOTAL_FORMS" in response.content

    data = {
        "name_0": "Standard Booth",
        "purpose": "exhibition",
        "includes_booth": "on",
        "price": "1000.00",
        "active": "on",
        "addons-TOTAL_FORMS": "0",
        "addons-INITIAL_FORMS": "0",
        "addons-MIN_NUM_FORMS": "0",
        "addons-MAX_NUM_FORMS": "1000",
        "variations-TOTAL_FORMS": "2",
        "variations-INITIAL_FORMS": "0",
        "variations-MIN_NUM_FORMS": "0",
        "variations-MAX_NUM_FORMS": "1000",
        "variations-0-value_0": "Large",
        "variations-0-price": "1500.00",
        "variations-0-active": "on",
        "variations-0-ORDER": "0",
        "variations-1-value_0": "Small",
        "variations-1-active": "on",
        "variations-1-ORDER": "1",
    }
    with CaptureQueriesContext(connection) as queries:
        response = client.post(target, data)
    assert response.status_code == 302
    statements = [q["sql"].upper() for q in queries.captured_queries]
    lock_index = next(
        i for i, sql in enumerate(statements) if "EXHIBITION_EXHIBITIONCURRENCY" in sql and "FOR UPDATE" in sql
    )
    writes = [
        i
        for i, sql in enumerate(statements)
        if "EXHIBITION_EXHIBITIONPRODUCT" in sql and sql.startswith(("UPDATE ", "INSERT "))
    ]
    assert writes and lock_index < min(writes)
    with scopes_disabled():
        if creating:
            product = ExhibitionProduct.objects.get(event=event)
        variations = list(product.variations.order_by("position"))
        assert [v.localized_name for v in variations] == ["Large", "Small"]
        assert variations[0].price == Decimal("1500.00")
        assert variations[1].price is None


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_shop_lists_variations_and_checkout_stores_selection(event):
    client = Client()
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        _enable_manual_payment(event)
        product = _product(event, "Booth Package")
        large = _variation(product, "Large", price="1500.00")
        packages = shop_products(event)
        assert packages[0].has_variations
        assert {v.pk for v in packages[0].shop_variations} == {large.pk}

    response = client.post(
        _url(event, "shop"),
        {"currency": get_exhibition_currency(event), "variation": str(large.pk)},
    )
    assert response.status_code == 302
    cart = client.session.get(checkout_session_key(event), {})
    assert cart["products"] == [product.pk]
    assert cart["variations"] == [large.pk]


@pytest.mark.django_db
def test_product_without_variations_still_orders_normally(event):
    with scopes_disabled():
        _enable_manual_payment(event)
        product = _product(event, "Digital", price="500.00", includes_booth=False)
        order = place_exhibition_order(event, [product], payment_provider="manual", **CUSTOMER_DATA)
        assert order.status == ExhibitionOrderStatus.PENDING
        assert order.positions.get().variation_id is None


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_public_call_renders_compact_variation_ui_and_expanded_setting(event):
    client = Client()
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        product = _product(event, "Booth Package", price="1000.00")
        small = _variation(product, "Small", price="900.00")
        large = _variation(product, "Large", price="1500.00")
        sold_out_quota = ExhibitionQuota.objects.create(event=event, name="Large quota", size=0)
        sold_out_quota.variations.add(large)

    html = client.get(_url(event, "public_call")).content.decode()
    assert '<details class="item-with-variations"' in html
    assert f'id="exhibition-product-{product.pk}"' in html
    assert "variation-toggle" in html
    assert "Show variants" in html
    assert "Hide variants" in html
    assert "variation-compact" in html
    assert "variation-active" in html
    assert "variation-sold-out" in html
    assert "availability-box--compact" in html
    assert "900" in html and "1,500" in html

    client.post(_url(event, "shop"), {"currency": get_exhibition_currency(event), "variation": str(small.pk)})
    reopened_html = client.get(_url(event, "public_call")).content.decode()
    assert re.search(rf'id="exhibition-product-{product.pk}"\s+open>', reopened_html)

    event.settings.set("show_variations_expanded", True)
    expanded_html = client.get(_url(event, "public_call")).content.decode()
    assert "item-with-variations--permanent" in expanded_html
    assert "variation-toggle" not in expanded_html


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_deactivating_last_variation_mid_checkout_rejects_checkout(event):
    client = Client()
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        _enable_manual_payment(event)
        product = _product(event, "Booth Package", price="1000.00")
        only_var = _variation(product, "Only Option", price="1500.00")

    response = client.post(
        _url(event, "shop"), {"currency": get_exhibition_currency(event), "variation": str(only_var.pk)}
    )
    assert response.status_code == 302

    with scopes_disabled():
        only_var.active = False
        only_var.save(update_fields=["active"])

    details_response = client.get(_url(event, "shop.checkout.details"))
    assert details_response.status_code == 302
    assert details_response.url == _url(event, "public_call") + "#exhibition-packages"


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_addon_products_cannot_have_active_variations(event):
    client = _organizer_client(event)
    with scopes_disabled():
        addon_cat = ExhibitionProductCategory.objects.create(event=event, name={"en": "Extras"}, is_addon=True)
        regular_cat = ExhibitionProductCategory.objects.create(event=event, name={"en": "Booths"}, is_addon=False)
        addon_prod = _product(event, "Extra Pass", category=addon_cat)
        var_prod = _product(event, "Sized Booth", category=regular_cat)
        _variation(var_prod, "Large")

    add_var_data = {
        "name_0": "Extra Pass",
        "category": str(addon_cat.pk),
        "purpose": "exhibition",
        "includes_booth": "on",
        "price": "100.00",
        "active": "on",
        "variations-TOTAL_FORMS": "1",
        "variations-INITIAL_FORMS": "0",
        "variations-MIN_NUM_FORMS": "0",
        "variations-MAX_NUM_FORMS": "1000",
        "variations-0-value_0": "VIP",
        "variations-0-active": "on",
        "variations-0-ORDER": "0",
    }
    response = client.post(_url(event, "products.edit", pk=addon_prod.pk), add_var_data)
    assert response.status_code == 200
    assert "Add-on products cannot have active variations." in response.content.decode()
    with scopes_disabled():
        assert not addon_prod.variations.exists()

    move_cat_data = {
        "name_0": "Sized Booth",
        "category": str(addon_cat.pk),
        "purpose": "exhibition",
        "includes_booth": "on",
        "price": "1000.00",
        "active": "on",
    }
    move_response = client.post(_url(event, "products.edit", pk=var_prod.pk), move_cat_data)
    assert move_response.status_code == 200
    assert "Add-on products cannot have active variations." in move_response.content.decode()
    with scopes_disabled():
        var_prod.refresh_from_db()
        assert var_prod.category_id == regular_cat.pk

    cat_response = client.post(
        _url(event, "products.categories.edit", pk=regular_cat.pk),
        {"name_0": "Booths", "is_addon": "on"},
    )
    assert cat_response.status_code == 200
    assert "cannot be marked as add-on categories" in cat_response.content.decode()
    with scopes_disabled():
        regular_cat.refresh_from_db()
        assert regular_cat.is_addon is False


def _variation_article(soup, name):
    for article in soup.select("article.variation-compact"):
        heading = article.select_one("h5")
        if heading and heading.get_text(strip=True) == name:
            return article
    return None


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize("expanded", [False, True])
def test_variation_sales_periods_matrix_and_badges(event, expanded):
    tz_name = "Europe/Berlin"
    tz = ZoneInfo(tz_name)
    now_dt = timezone.now()
    past_until = (now_dt.astimezone(tz) - timedelta(days=7)).replace(hour=23, minute=59, second=0, microsecond=0)
    future_until_midnight = (now_dt.astimezone(tz) + timedelta(days=40)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    future_from = (now_dt.astimezone(tz) + timedelta(days=50)).replace(hour=9, minute=30, second=0, microsecond=0)
    future_until_later = future_from + timedelta(days=12)

    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        event.settings.set("timezone", tz_name)
        event.settings.set("show_variations_expanded", expanded)
        event.settings.set("show_quota_left", True)

        product = _product(
            event,
            "Sales period demo",
            price="20.00",
            start_next_variation_on_sellout=True,
        )
        open_quota = ExhibitionQuota.objects.create(event=event, name="Available variations", size=100)
        sold_out_quota = ExhibitionQuota.objects.create(event=event, name="Early bird quota", size=0)

        active_var = _variation(product, "On sale", price="20.00", position=0)
        until_midnight_var = _variation(
            product,
            "On sale until midnight",
            price="22.00",
            original_price=Decimal("30.00"),
            available_until=future_until_midnight,
            position=1,
        )
        ended_var = _variation(
            product,
            "Ended phase",
            price="10.00",
            available_until=past_until,
            position=2,
        )
        upcoming_var = _variation(
            product,
            "Upcoming phase",
            price="26.00",
            original_price=Decimal("35.00"),
            description={"en": "Hidden while upcoming"},
            available_from=future_from,
            available_until=future_until_later,
            position=3,
        )
        early_bird_sold_out = _variation(
            product,
            "Early Bird (sold out)",
            price="15.00",
            description={"en": "Sold out so next opens early."},
            position=4,
        )
        opened_by_sellout = _variation(
            product,
            "Regular (early by sellout)",
            price="30.00",
            original_price=Decimal("40.00"),
            description={"en": "Opened early after sellout."},
            available_from=future_from,
            available_until=future_until_midnight,
            position=5,
        )
        open_quota.variations.add(active_var, until_midnight_var, ended_var, upcoming_var, opened_by_sellout)
        sold_out_quota.variations.add(early_bird_sold_out)

        ended_only_product = _product(event, "Ended package", price="99.00")
        _variation(ended_only_product, "Past", available_until=past_until)

        visible_dates = [future_until_midnight, future_from, future_until_later]
        phase_years = {now_dt.astimezone(tz).year}
        for dt in visible_dates:
            local_dt = dt.astimezone(tz)
            if local_dt.hour == 0 and local_dt.minute == 0 and dt == future_until_midnight:
                phase_years.add((local_dt.date() - timedelta(days=1)).year)
            else:
                phase_years.add(local_dt.year)
        include_year = len(phase_years) > 1
        expected_until = format_variation_sales_date(future_until_midnight, tz, until=True, include_year=include_year)
        expected_from = format_variation_sales_date(future_from, tz, until=False, include_year=include_year)

    html = Client().get(_url(event, "public_call")).content.decode()
    soup = BeautifulSoup(html, "html.parser")

    assert soup.select_one(f"#exhibition-product-{ended_only_product.pk}") is None
    assert _variation_article(soup, "Ended phase") is None

    product_el = soup.select_one(f"#exhibition-product-{product.pk}")
    assert product_el is not None
    assert product_el.name == ("div" if expanded else "details")
    if not expanded:
        headline_price = " ".join(product_el.select_one("summary .price").stripped_strings)
        assert "15.00" in headline_price
        assert "30.00" in headline_price
        assert "26.00" not in headline_price

    until_row = _variation_article(soup, "On sale until midnight")
    assert until_row is not None
    assert "variation-active" in until_row.get("class", [])
    badge = until_row.select_one(".variation-sales-date--active")
    assert badge is not None
    assert f"On sale until {expected_until}" in " ".join(badge.stripped_strings)
    assert "100 currently available" in until_row.get_text()
    assert until_row.select_one(".variation-price-inline del") is not None
    assert "30.00" in until_row.select_one(".variation-price-inline del").get_text()
    assert "22.00" in until_row.select_one(".variation-price-inline ins").get_text()
    assert until_row.select_one(f'input[name="variation_quantity_{until_midnight_var.pk}"]') is not None

    upcoming_row = _variation_article(soup, "Upcoming phase")
    assert upcoming_row is not None
    assert "variation-upcoming" in upcoming_row.get("class", [])
    upcoming_label = " ".join(upcoming_row.select_one(".variation-sales-date").stripped_strings)
    assert upcoming_label == f"From {expected_from}"
    assert "On sale until" not in upcoming_label
    assert "Hidden while upcoming" not in upcoming_row.get_text()
    assert "currently available" not in upcoming_row.get_text()
    assert upcoming_row.select_one(".variation-price-inline del") is None
    assert upcoming_row.select_one(".availability-box") is None

    sold_out_row = _variation_article(soup, "Early Bird (sold out)")
    assert sold_out_row is not None
    assert "variation-sold-out" in sold_out_row.get("class", [])
    assert "SOLD OUT" in sold_out_row.get_text()

    early_open_row = _variation_article(soup, "Regular (early by sellout)")
    assert early_open_row is not None
    assert "variation-active" in early_open_row.get("class", [])
    early_badge = early_open_row.select_one(".variation-sales-date--active")
    assert early_badge is not None
    assert f"On sale until {expected_until}" in " ".join(early_badge.stripped_strings)
    assert early_open_row.select_one(f'input[name="variation_quantity_{opened_by_sellout.pk}"]') is not None


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_variation_sales_period_enforcement_and_sellout_auto_open(event):
    client = Client()
    now_dt = timezone.now()
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        _enable_manual_payment(event)
        product = _product(
            event,
            "Phased Booth",
            price="1000.00",
            start_next_variation_on_sellout=True,
        )
        early = _variation(product, "Early", price="800.00", position=0)
        regular = _variation(
            product,
            "Regular",
            price="1200.00",
            available_from=now_dt + timedelta(days=10),
            position=1,
        )
        ended = _variation(
            product,
            "Ended",
            price="700.00",
            available_until=now_dt - timedelta(days=1),
            position=2,
        )
        q_early = ExhibitionQuota.objects.create(event=event, name="Early quota", size=1)
        q_early.variations.add(early)

    assert (
        client.post(
            _url(event, "shop"), {"currency": get_exhibition_currency(event), "variation": str(ended.pk)}
        ).status_code
        == 302
    )
    assert checkout_session_key(event) not in client.session

    assert (
        client.post(
            _url(event, "shop"), {"currency": get_exhibition_currency(event), "variation": str(regular.pk)}
        ).status_code
        == 302
    )
    assert checkout_session_key(event) not in client.session

    with scopes_disabled():
        with pytest.raises(ExhibitionOrderError):
            place_exhibition_order(event, [product], variations=[regular], payment_provider="manual", **CUSTOMER_DATA)
        with pytest.raises(ExhibitionOrderError):
            place_exhibition_order(event, [product], variations=[ended], payment_provider="manual", **CUSTOMER_DATA)
        org_order = place_exhibition_order(
            event,
            [product],
            variations=[regular],
            check_availability=False,
            paid=True,
            **CUSTOMER_DATA,
        )
        assert org_order.positions.get().variation_id == regular.pk

        # Selling out Early automatically opens Regular early via start_next_variation_on_sellout.
        place_exhibition_order(
            event,
            [product],
            variations=[early],
            payment_provider="manual",
            email="early@example.com",
            name="Early Buyer",
            organization_name="Early Org",
        )
        assert early.remaining_capacity() == 0
        assert regular.is_available() is True

    resp = client.post(_url(event, "shop"), {"currency": get_exhibition_currency(event), "variation": str(regular.pk)})
    assert resp.status_code == 302
    assert client.session[checkout_session_key(event)]["variations"] == [regular.pk]

    # Moving Regular's until date into the past mid-checkout blocks progression.
    with scopes_disabled():
        regular.available_until = timezone.now() - timedelta(minutes=5)
        regular.save(update_fields=["available_until"])

    details_resp = client.get(_url(event, "shop.checkout.details"))
    assert details_resp.status_code == 302
    assert details_resp.url == _url(event, "public_call") + "#exhibition-packages"


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_organizer_can_configure_variation_sales_periods_and_original_price(event):
    client = _organizer_client(event)
    with scopes_disabled():
        product = _product(event, "Phased Booth")

    base_data = {
        "name_0": "Phased Booth",
        "purpose": "exhibition",
        "includes_booth": "on",
        "price": "1000.00",
        "active": "on",
        "start_next_variation_on_sellout": "on",
        "addons-TOTAL_FORMS": "0",
        "addons-INITIAL_FORMS": "0",
        "addons-MIN_NUM_FORMS": "0",
        "addons-MAX_NUM_FORMS": "1000",
        "variations-TOTAL_FORMS": "1",
        "variations-INITIAL_FORMS": "0",
        "variations-MIN_NUM_FORMS": "0",
        "variations-MAX_NUM_FORMS": "1000",
        "variations-0-value_0": "Early Bird",
        "variations-0-price": "850.00",
        "variations-0-original_price": "1000.00",
        "variations-0-available_from_0": "2027-02-01",
        "variations-0-available_from_1": "09:00",
        "variations-0-available_until_0": "2027-02-15",
        "variations-0-available_until_1": "00:00",
        "variations-0-active": "on",
        "variations-0-ORDER": "0",
    }

    bad_dates = {**base_data, "variations-0-available_until_0": "2027-01-15"}
    bad_dates_resp = client.post(_url(event, "products.edit", pk=product.pk), bad_dates)
    assert bad_dates_resp.status_code == 200
    assert "The end of the sales period must be after its start." in bad_dates_resp.content.decode()

    bad_orig = {**base_data, "variations-0-original_price": "-10.00"}
    bad_orig_resp = client.post(_url(event, "products.edit", pk=product.pk), bad_orig)
    assert bad_orig_resp.status_code == 200
    assert "The price must not be negative." in bad_orig_resp.content.decode()

    ok_resp = client.post(_url(event, "products.edit", pk=product.pk), base_data)
    assert ok_resp.status_code == 302
    with scopes_disabled():
        product.refresh_from_db()
        assert product.start_next_variation_on_sellout is True
        variation = product.variations.get()
        assert variation.original_price == Decimal("1000.00")
        assert variation.available_from is not None
        assert variation.available_until is not None


@pytest.mark.django_db
def test_product_quota_limits_new_variations_without_double_counting(event):
    with scopes_disabled():
        _enable_manual_payment(event)
        product = _product(event, "Booth", price="1000.00")
        quota = ExhibitionQuota.objects.create(event=event, name="Hall booths", size=2)
        quota.products.add(product)

        place_exhibition_order(event, [product], payment_provider="manual", **CUSTOMER_DATA)
        assert quota.count_used() == 1

        large = _variation(product, "Large", price="1500.00")
        # Also link variation directly on the same quota to confirm one booking is never counted twice.
        quota.variations.add(large)
        assert large.remaining_capacity() == 1

        place_exhibition_order(
            event,
            [product],
            variations=[large],
            payment_provider="manual",
            email="second@example.com",
            name="Second",
            organization_name="Second Org",
        )
        assert quota.count_used() == 2
        assert large.remaining_capacity() == 0

        with pytest.raises(ExhibitionQuotaExceeded):
            place_exhibition_order(
                event,
                [product],
                variations=[large],
                payment_provider="manual",
                email="third@example.com",
                name="Third",
                organization_name="Third Org",
            )


def _add_phased_product(event, name):
    product = _product(event, name, start_next_variation_on_sellout=True)
    early = _variation(product, "Early", position=0)
    _variation(product, "Regular", position=1, available_from=timezone.now() + timedelta(days=7))
    quota = ExhibitionQuota.objects.create(event=event, name=f"{name} early", size=1)
    quota.variations.add(early)
    plain = _product(event, f"{name} plain")
    quota.products.add(plain)
    return early


@pytest.mark.django_db
def test_shop_products_query_count_does_not_grow_with_products(event):
    with scopes_disabled():
        _enable_manual_payment(event)
        first_early = _add_phased_product(event, "Booth 1")
        place_exhibition_order(
            event, [first_early.product], variations=[first_early], payment_provider="manual", **CUSTOMER_DATA
        )
        shop_products(event)  # warm the event settings cache so both runs below start equal

        with CaptureQueriesContext(connection) as one_product:
            products = shop_products(event)
        regular = products[0].shop_variations[1]
        assert regular.sales_state == "active"

        for number in range(2, 5):
            _add_phased_product(event, f"Booth {number}")
        with CaptureQueriesContext(connection) as four_products:
            products = shop_products(event)

    assert len(products) == 8
    assert len(four_products.captured_queries) == len(one_product.captured_queries)


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_organizer_lists_show_variations(event):
    client = _organizer_client(event)
    with scopes_disabled():
        product = _product(event, "Booth", price="1234.00")
        large = _variation(product, "Large")
        _product(event, "Plain Booth", price="555.00")
        quota = ExhibitionQuota.objects.create(event=event, name="Large booths", size=3)
        quota.variations.add(large)

    quota_page = client.get(_url(event, "products.quotas")).content.decode()
    assert "Booth – Large" in quota_page
    assert "No products" not in quota_page

    product_rows = {
        row.find("a").get_text(strip=True): row.get_text(" ", strip=True)
        for row in BeautifulSoup(client.get(_url(event, "products")).content, "html.parser").select("tbody tr")
        if row.find("a")
    }
    assert "Product with variations" in product_rows["Booth"]
    assert not re.search(r"1,?234", product_rows["Booth"])
    assert "555.00" in product_rows["Plain Booth"]


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_product_list_warnings_account_for_variations(event):
    client = _organizer_client(event)
    with scopes_disabled():
        free_base = _product(event, "Free Base", price="0.00", includes_booth=True)
        paid_var = _variation(free_base, "Paid Option", price="50.00")
        covered = _variation(free_base, "Free Covered", price="0.00")
        booth_quota = ExhibitionQuota.objects.create(event=event, name="Booths", size=5, booth_capacity=True)
        booth_quota.variations.add(covered)

        assert paid_products_lack_payment_method(event) is True
        paid_var.price = Decimal("0.00")
        paid_var.save(update_fields=["price"])
        assert paid_products_lack_payment_method(event) is False

        free_base.price = Decimal("100.00")
        free_base.save(update_fields=["price"])
        # Only $0 overrides are selectable, so no paid package is offered.
        assert paid_products_lack_payment_method(event) is False

    resp = client.get(_url(event, "products"))
    assert resp.status_code == 200
    assert resp.context["booth_products_without_quota"] == 1

    with scopes_disabled():
        booth_quota.variations.add(paid_var)

    resp_covered = client.get(_url(event, "products"))
    assert resp_covered.status_code == 200
    assert resp_covered.context["booth_products_without_quota"] == 0


@pytest.mark.django_db
def test_organizer_order_products_form_filters_products_with_active_variations(event):
    with scopes_disabled():
        simple = _product(event, "Simple")
        inactive_only = _product(event, "Inactive Variations")
        _variation(inactive_only, "Paused", active=False)
        active_only = _product(event, "Active Variations")
        active_var = _variation(active_only, "Active Option", active=True)

        form = ExhibitionOrderProductsForm(event=event)
        product_pks = {product.pk for product in form.products}
        variation_pks = {variation.pk for variation in form.variations}
        assert product_pks == {simple.pk, inactive_only.pk}
        assert variation_pks == {active_var.pk}


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_stale_addon_edit_and_ordered_variation_delete_are_handled(event, monkeypatch, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    client = _organizer_client(event)
    with scopes_disabled():
        _enable_manual_payment(event)
        addon_cat = ExhibitionProductCategory.objects.create(event=event, name={"en": "Extras"}, is_addon=True)
        product = _product(event, "Modular Booth")
        active_var = _variation(product, "Standard", active=True)
        image = BytesIO()
        Image.new("RGB", (32, 32), "red").save(image, format="PNG")
        product.picture.save("existing.png", SimpleUploadedFile("existing.png", image.getvalue()))
        original_picture = product.picture.name

    stale_move = {
        "name_0": "Modular Booth",
        "category": str(addon_cat.pk),
        "purpose": "exhibition",
        "includes_booth": "on",
        "price": "1000.00",
        "active": "on",
        "variations-TOTAL_FORMS": "0",
        "variations-INITIAL_FORMS": "0",
        "variations-MIN_NUM_FORMS": "0",
        "variations-MAX_NUM_FORMS": "1000",
    }
    stale_resp = client.post(_url(event, "products.edit", pk=product.pk), stale_move)
    assert stale_resp.status_code == 200
    assert "Add-on products cannot have active variations." in stale_resp.content.decode()
    with scopes_disabled():
        product.refresh_from_db()
        assert product.category_id is None

        place_exhibition_order(event, [product], variations=[active_var], payment_provider="manual", **CUSTOMER_DATA)

    monkeypatch.setattr(ExhibitionProductVariationsFormSet, "_should_delete_form", lambda self, form: True)
    original_files = {path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()}
    delete_payload = {
        "name_0": "Renamed Booth",
        "purpose": "exhibition",
        "includes_booth": "on",
        "price": "1000.00",
        "active": "on",
        "addons-TOTAL_FORMS": "0",
        "addons-INITIAL_FORMS": "0",
        "addons-MIN_NUM_FORMS": "0",
        "addons-MAX_NUM_FORMS": "1000",
        "variations-TOTAL_FORMS": "1",
        "variations-INITIAL_FORMS": "1",
        "variations-MIN_NUM_FORMS": "0",
        "variations-MAX_NUM_FORMS": "1000",
        "variations-0-id": str(active_var.pk),
        "variations-0-value_0": "Standard",
        "variations-0-active": "on",
        "variations-0-ORDER": "0",
        "variations-0-DELETE": "on",
        "picture": SimpleUploadedFile("replacement.png", image.getvalue(), content_type="image/png"),
    }
    delete_resp = client.post(_url(event, "products.edit", pk=product.pk), delete_payload)
    assert delete_resp.status_code == 200
    assert "cannot be deleted because it has already been ordered" in delete_resp.content.decode()
    with scopes_disabled():
        product.refresh_from_db()
        assert product.localized_name == "Modular Booth"
        assert product.picture.name == original_picture
        assert ExhibitionProductVariation.objects.filter(pk=active_var.pk).exists()
    assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()} == original_files


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_product_form_uses_single_form_wide_language_switcher(event):
    client = _organizer_client(event)
    with scopes_disabled():
        event.settings.set("locales", ["en", "de"])
        product = _product(event, "Multilang Booth")
        _variation(product, "Small")
        _variation(product, "Large")

    html = client.get(_url(event, "products.edit", pk=product.pk)).content.decode()
    assert html.count("data-i18n-switcher") == 1


@pytest.mark.django_db
def test_addon_category_with_a_variation_is_rejected_so_the_variation_price_and_quota_cannot_be_bypassed(event):
    """A variation product listed as an add-on would be sold at its base price with no quota check."""
    client = _organizer_client(event)
    with scopes_disabled():
        booth_cat = ExhibitionProductCategory.objects.create(event=event, name={"en": "Booths"}, is_addon=False)
        booth = _product(event, "Booth", category=booth_cat, price="500.00")
        _variation(booth, "Large", price="3000.00")
        package_cat = ExhibitionProductCategory.objects.create(event=event, name={"en": "Packages"}, is_addon=False)
        package = _product(event, "Gold Sponsor", category=package_cat, price="1000.00")

    data = {
        "name_0": "Gold Sponsor",
        "category": str(package_cat.pk),
        "purpose": "exhibition",
        "price": "1000.00",
        "active": "on",
        "addons-TOTAL_FORMS": "1",
        "addons-INITIAL_FORMS": "0",
        "addons-MIN_NUM_FORMS": "0",
        "addons-MAX_NUM_FORMS": "1000",
        "addons-0-addon_category": str(booth_cat.pk),
        "addons-0-min_count": "0",
        "addons-0-max_count": "1",
        "addons-0-ORDER": "0",
    }
    response = client.post(_url(event, "products.edit", pk=package.pk), data)

    assert response.status_code == 200
    assert "Add-on products cannot have active variations." in response.content.decode()
    with scopes_disabled():
        assert not package.addons.exists()


@pytest.mark.django_db
def test_product_cannot_gain_a_variation_once_its_category_is_offered_as_an_addon(event):
    """The same bypass could be opened from the other side, by adding a variation afterwards."""
    client = _organizer_client(event)
    with scopes_disabled():
        booth_cat = ExhibitionProductCategory.objects.create(event=event, name={"en": "Booths"}, is_addon=False)
        booth = _product(event, "Booth", category=booth_cat, price="500.00")
        package = _product(event, "Gold Sponsor", price="1000.00")
        ExhibitionProductAddOn.objects.create(base_product=package, addon_category=booth_cat, max_count=1)

    data = {
        "name_0": "Booth",
        "category": str(booth_cat.pk),
        "purpose": "exhibition",
        "price": "500.00",
        "active": "on",
        "variations-TOTAL_FORMS": "1",
        "variations-INITIAL_FORMS": "0",
        "variations-MIN_NUM_FORMS": "0",
        "variations-MAX_NUM_FORMS": "1000",
        "variations-0-value_0": "Large",
        "variations-0-price": "3000.00",
        "variations-0-active": "on",
        "variations-0-ORDER": "0",
    }
    response = client.post(_url(event, "products.edit", pk=booth.pk), data)

    assert response.status_code == 200
    assert "Add-on products cannot have active variations." in response.content.decode()
    with scopes_disabled():
        assert not booth.variations.exists()
