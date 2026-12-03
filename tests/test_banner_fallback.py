"""An exhibitor who uploaded a logo but no banner still reaches the public pages, with the logo standing in."""

import pytest
from conftest import STORED_IMAGES
from django.test import Client
from django.urls import reverse
from django_scopes import scopes_disabled

from exhibition.models import ExhibitorInfo
from exhibition.utils import public_exhibitors_queryset

DETAIL_FALLBACK = 'class="exhibition-detail-hero-fallback"'
CARD_FALLBACK = 'class="exhibition-public-card-image-fallback"'


@pytest.fixture
def public_event(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save(update_fields=["plugins"])
    return event


def _exhibitor(event, name="Acme", **kwargs):
    with scopes_disabled():
        return ExhibitorInfo.objects.create(event=event, name=name, published=True, **{**STORED_IMAGES, **kwargs})


def _url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}", kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs}
    )


def _html(event, name, **kwargs):
    response = Client().get(_url(event, name, **kwargs))
    assert response.status_code == 200
    return response.content.decode()


def _inside_fallback(html, marker):
    """The markup within the fallback wrapper.

    Both pages render the logo elsewhere too, so an assertion against the whole page would still pass if the
    stand-in lost its image. The wrapper holds one <img> and nothing nested, so its own </div> closes it.
    """
    assert marker in html, f"no {marker} on the page"
    inner_start = html.index(">", html.index(marker)) + 1
    return html[inner_start : html.index("</div>", inner_start)]


@pytest.mark.django_db
def test_an_exhibitor_without_a_banner_is_listed_publicly(public_event):
    """The queryset used to require a banner, which hid the exhibitor outright."""
    no_banner = _exhibitor(public_event, name="No banner", banner="")

    with scopes_disabled():
        assert no_banner in public_exhibitors_queryset(public_event)
    assert "No banner" in _html(public_event, "public_list")


@pytest.mark.django_db
def test_the_detail_page_stands_the_logo_in_for_a_missing_banner(public_event):
    no_banner = _exhibitor(public_event, name="No banner", banner="")

    html = _html(public_event, "public_detail", pk=no_banner.pk)

    assert f'src="{no_banner.logo.url}"' in _inside_fallback(html, DETAIL_FALLBACK)
    # A bannerless exhibitor used to render <img src="">, which browsers resolve to the page itself.
    assert 'src=""' not in html


@pytest.mark.django_db
def test_the_list_card_stands_the_logo_in_for_a_missing_banner(public_event):
    no_banner = _exhibitor(public_event, name="No banner", banner="")

    html = _html(public_event, "public_list")

    assert f'src="{no_banner.logo.url}"' in _inside_fallback(html, CARD_FALLBACK)
    assert 'src=""' not in html


@pytest.mark.django_db
def test_an_uploaded_banner_is_shown_unchanged(public_event):
    with_banner = _exhibitor(public_event, name="With banner")

    detail_html = _html(public_event, "public_detail", pk=with_banner.pk)
    list_html = _html(public_event, "public_list")

    assert with_banner.banner.url in detail_html
    assert with_banner.banner.url in list_html
    assert DETAIL_FALLBACK not in detail_html
    assert CARD_FALLBACK not in list_html


@pytest.mark.django_db
def test_an_exhibitor_without_a_logo_stays_hidden(public_event):
    """The logo is the one image the public pages cannot do without, so it still gates visibility."""
    no_logo = _exhibitor(public_event, name="No logo", logo="")

    with scopes_disabled():
        assert no_logo not in public_exhibitors_queryset(public_event)
    assert "No logo" not in _html(public_event, "public_list")
