from decimal import Decimal

import pytest
from bs4 import BeautifulSoup
from django.test import Client, override_settings
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models.auth import User

from exhibition.models import ExhibitionProduct
from exhibition.orders import place_exhibition_order


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_shared_organizer_style_and_disclosure_preserve_order_access(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save(update_fields=["plugins"])
        event.settings.set("payment_manual__enabled", True)
        user = User.objects.create_user(email="organizer@example.invalid", password="secret", fullname="Organizer")
        team = event.organizer.teams.create(
            name="Organizers", all_events=True, can_view_orders=True, can_change_orders=True
        )
        team.members.add(user)
        p1 = ExhibitionProduct.objects.create(event=event, name={"en": "Premium Booth"}, price=Decimal("15"))
        p2 = ExhibitionProduct.objects.create(event=event, name={"en": "Display"}, price=Decimal("20"))
        order = place_exhibition_order(
            event, [p1, p2], name="Buyer", email="buyer@example.invalid", payment_provider="manual"
        )
    kwargs = {"organizer": event.organizer.slug, "event": event.slug}
    client = Client()
    client.force_login(user)
    response = client.get(reverse("plugins:exhibition:orders", kwargs=kwargs))
    assert response.status_code == 200
    soup = BeautifulSoup(response.content, "html.parser")
    assert len(soup.select('link[href$="exhibition/css/organizer-ui.css"]')) == 1
    wrapper = soup.select_one(".exhibition-admin")
    assert wrapper.select_one(".advanced-filter-search form[method=get]")
    detail = wrapper.select_one("details.exhibition-order-products")
    assert "2 items" in detail.summary.get_text(" ", strip=True)
    assert "Premium Booth" in detail.get_text(" ", strip=True)
    assert "Display" in detail.get_text(" ", strip=True)
    assert wrapper.select_one(
        f'a[href$="{reverse("plugins:exhibition:orders.detail", kwargs={**kwargs, "code": order.code})}"]'
    )
    public = client.get(reverse("plugins:exhibition:public_list", kwargs=kwargs))
    assert public.status_code == 200
    assert b"organizer-ui.css" not in public.content
