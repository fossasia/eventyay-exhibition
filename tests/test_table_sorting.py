import html
from datetime import timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from django.test import Client
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scopes_disabled
from eventyay.base.models import User

from exhibition.models import (
    ExhibitionEmailQueue,
    ExhibitionOrder,
    ExhibitionOrderStatus,
    ExhibitionRequest,
    ExhibitionRequestState,
    ExhibitorInfo,
    SponsorGroup,
)


def _kwargs(event):
    return {"organizer": event.organizer.slug, "event": event.slug}


def _organizer_client(event, **team_perms):
    perms = {"can_change_event_settings": True, "can_view_orders": True}
    perms.update(team_perms)
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        user = User.objects.create_user(email=f"user-{User.objects.count()}@example.com", password="pw")
        team = event.organizer.teams.create(name=f"Team-{event.organizer.teams.count()}", all_events=True, **perms)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


def _get_page(client, url, settings, **headers):
    settings.SITE_URL = "https://testserver"
    settings.DEBUG_TOOLBAR_CONFIG = {"SHOW_TOOLBAR_CALLBACK": lambda request: False}
    response = client.get(url, **headers)
    assert response.status_code == 200
    return response.content.decode()


def _parse(markup):
    return BeautifulSoup(markup, "html.parser")


def _sort_links(soup):
    return soup.select(".list-sort a.sort-link")


def _active_sort_links(soup):
    return [link for link in _sort_links(soup) if link.get("aria-current") == "true"]


def _query_params(href):
    return parse_qs(urlsplit(html.unescape(href)).query, keep_blank_values=True)


def _hidden_ordering_value(soup):
    field = soup.select_one('form input[type="hidden"][name="ordering"]')
    assert field is not None
    return field.get("value", "")


def _seed_tables(event):
    base_time = now()
    with scopes_disabled():
        user_a = User.objects.create_user(email="alice@example.com", fullname="Alice", password="pw")
        user_b = User.objects.create_user(email="bob@example.com", fullname="Bob", password="pw")

        ExhibitionOrder.objects.create(
            event=event,
            code="ORD-B",
            organization_name="Beta Org",
            name="Bob",
            email="bob@example.com",
            status=ExhibitionOrderStatus.PENDING,
            total=Decimal("200.00"),
            created=base_time - timedelta(days=2),
        )
        ExhibitionOrder.objects.create(
            event=event,
            code="ORD-A",
            organization_name="Alpha Org",
            name="Alice",
            email="alice@example.com",
            status=ExhibitionOrderStatus.PAID,
            total=Decimal("50.00"),
            created=base_time - timedelta(days=1),
        )

        ExhibitionRequest.objects.create(
            event=event,
            name="Beta Request",
            user=user_b,
            state=ExhibitionRequestState.SUBMITTED,
            is_exhibitor=True,
        )
        req_a = ExhibitionRequest.objects.create(
            event=event,
            name="Alpha Request",
            user=user_a,
            state=ExhibitionRequestState.ACCEPTED,
            is_exhibitor=True,
        )
        ExhibitionRequest.objects.filter(pk=req_a.pk).update(updated=base_time - timedelta(days=3))

        ExhibitorInfo.objects.create(
            event=event,
            name="Beta Exhibitor",
            booth_number="B2",
            is_exhibitor=True,
            exhibitor_position=0,
        )
        ExhibitorInfo.objects.create(
            event=event,
            name="Alpha Exhibitor",
            booth_number="A1",
            is_exhibitor=True,
            exhibitor_position=1,
        )

        gold = SponsorGroup.objects.create(event=event, name={"en": "Gold"}, level=0)
        silver = SponsorGroup.objects.create(event=event, name={"en": "Silver"}, level=1)
        ExhibitorInfo.objects.create(
            event=event,
            name="Zebra Sponsor",
            is_sponsor=True,
            sponsor_group=gold,
            sponsor_position=0,
        )
        ExhibitorInfo.objects.create(
            event=event,
            name="Alpha Sponsor",
            is_sponsor=True,
            sponsor_group=silver,
            sponsor_position=0,
        )

        ExhibitionEmailQueue.objects.create(
            event=event,
            to_email="bob@example.com",
            subject="Beta Outbox",
            body="<p>Hi</p>",
        )
        email_a = ExhibitionEmailQueue.objects.create(
            event=event,
            to_email="alice@example.com",
            subject="Alpha Outbox",
            body="<p>Hi</p>",
        )
        ExhibitionEmailQueue.objects.filter(pk=email_a.pk).update(created=base_time - timedelta(days=2))

        ExhibitionEmailQueue.objects.create(
            event=event,
            to_email="bob@example.com",
            subject="Beta Sent",
            body="<p>Hi</p>",
            sent_at=base_time - timedelta(days=1),
        )
        ExhibitionEmailQueue.objects.create(
            event=event,
            to_email="alice@example.com",
            subject="Alpha Sent",
            body="<p>Hi</p>",
            sent_at=base_time - timedelta(days=3),
        )


TABLE_CASES = [
    ("orders", "organization", "Alpha Org", "Beta Org", False),
    ("request.list", "name", "Alpha Request", "Beta Request", False),
    ("exhibitors", "name", "Alpha Exhibitor", "Beta Exhibitor", False),
    ("sponsors", "name", "Alpha Sponsor", "Zebra Sponsor", False),
    ("email.outbox", "subject", "Alpha Outbox", "Beta Outbox", True),
    ("email.sent", "subject", "Alpha Sent", "Beta Sent", True),
]


@pytest.mark.django_db
@pytest.mark.parametrize(("route", "field", "first_text", "second_text", "is_ajax"), TABLE_CASES)
def test_default_state_has_no_active_arrow_or_clear_bar(
    event, settings, route, field, first_text, second_text, is_ajax
):
    _seed_tables(event)
    client = _organizer_client(event)
    url = reverse(f"plugins:exhibition:{route}", kwargs=_kwargs(event))
    soup = _parse(_get_page(client, url, settings))

    assert _sort_links(soup)
    assert _active_sort_links(soup) == []
    assert soup.select(".list-sort a.sort-active") == []
    assert soup.select_one("[data-sort-clear-bar]") is None
    assert _hidden_ordering_value(soup) == ""
    if not is_ajax:
        region = soup.select_one("[data-ajax-results-region]")
        assert region is not None
        assert region.get("data-current-ordering") == ""
    for link in _sort_links(soup):
        assert link.get("title")
        assert link.get("aria-label")
        assert link.get("title") == link.get("aria-label")
        assert "text-primary" not in link.get("class", [])
        assert "text-muted" not in link.get("class", [])
        assert link.has_attr("data-ajax") == is_ajax


@pytest.mark.django_db
@pytest.mark.parametrize(("route", "field", "first_text", "second_text", "is_ajax"), TABLE_CASES)
def test_sort_direction_toggle_off_and_clear_button_preserve_filters(
    event, settings, route, field, first_text, second_text, is_ajax
):
    _seed_tables(event)
    client = _organizer_client(event)
    base_url = reverse(f"plugins:exhibition:{route}", kwargs=_kwargs(event))

    req_headers = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"} if is_ajax else {}

    asc_html = _get_page(client, f"{base_url}?ordering={field}&query=a&page=2", settings, **req_headers)
    if is_ajax:
        assert "<html" not in asc_html.lower()
    asc_soup = _parse(asc_html)
    assert asc_html.index(first_text) < asc_html.index(second_text)
    assert _hidden_ordering_value(asc_soup) == field

    active_asc = _active_sort_links(asc_soup)
    assert len(active_asc) == 1
    assert "sort-active" in active_asc[0].get("class", [])
    assert "(a-z)" in active_asc[0]["aria-label"].lower()
    assert "click to remove sorting" in active_asc[0]["aria-label"].lower()
    assert active_asc[0]["title"] == active_asc[0]["aria-label"]
    assert active_asc[0].has_attr("data-ajax") == is_ajax
    assert _query_params(active_asc[0]["href"]) == {"query": ["a"]}

    clear_bar = asc_soup.select_one("[data-sort-clear-bar]")
    assert clear_bar is not None
    if not is_ajax:
        # Must live inside the AJAX results region so ajax-filter.js updates it on sort clicks.
        region = asc_soup.select_one("[data-ajax-results-region]")
        assert region is not None
        assert region.get("data-current-ordering") == field
        assert region.select_one("[data-sort-clear-bar]") is not None
    clear_link = clear_bar.select_one("a.list-clear-sort-btn")
    assert clear_link is not None
    assert "btn-primary" in clear_link.get("class", [])
    assert clear_link.has_attr("data-ajax") == is_ajax
    assert clear_link.has_attr("data-ajax-sort-link") == (not is_ajax)
    assert _query_params(clear_link["href"]) == {"query": ["a"]}

    desc_html = _get_page(client, f"{base_url}?ordering=-{field}&query=a&page=2", settings, **req_headers)
    if is_ajax:
        assert "<html" not in desc_html.lower()
    desc_soup = _parse(desc_html)
    assert desc_html.index(second_text) < desc_html.index(first_text)
    active_desc = _active_sort_links(desc_soup)
    assert len(active_desc) == 1
    assert "(z-a)" in active_desc[0]["aria-label"].lower()
    assert "click to remove sorting" in active_desc[0]["aria-label"].lower()
    assert _query_params(active_desc[0]["href"]) == {"query": ["a"]}

    cleared_html = _get_page(client, f"{base_url}{clear_link['href']}", settings, **req_headers)
    if is_ajax:
        assert "<html" not in cleared_html.lower()
    cleared_soup = _parse(cleared_html)
    assert _active_sort_links(cleared_soup) == []
    assert cleared_soup.select_one("[data-sort-clear-bar]") is None
    assert _hidden_ordering_value(cleared_soup) == ""


@pytest.mark.django_db
@pytest.mark.parametrize(("route", "field", "first_text", "second_text", "is_ajax"), TABLE_CASES)
def test_invalid_ordering_shows_no_active_arrow_or_clear_bar(
    event, settings, route, field, first_text, second_text, is_ajax
):
    _seed_tables(event)
    client = _organizer_client(event)
    base_url = reverse(f"plugins:exhibition:{route}", kwargs=_kwargs(event))
    soup = _parse(_get_page(client, f"{base_url}?ordering=nonexistent", settings))

    assert _active_sort_links(soup) == []
    assert soup.select_one("[data-sort-clear-bar]") is None
    assert _hidden_ordering_value(soup) == ""


@pytest.mark.django_db
def test_valid_ordering_with_invalid_filter_shows_no_active_arrow_or_clear_bar(event, settings):
    _seed_tables(event)
    client = _organizer_client(event)
    base_url = reverse("plugins:exhibition:request.list", kwargs=_kwargs(event))
    soup = _parse(_get_page(client, f"{base_url}?ordering=name&state=not-a-state", settings))

    assert _active_sort_links(soup) == []
    assert soup.select_one("[data-sort-clear-bar]") is None
    assert _hidden_ordering_value(soup) == ""


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("route", "first_text", "second_text", "sorted_first", "sorted_second"),
    [
        ("exhibitors", "Beta Exhibitor", "Alpha Exhibitor", "Alpha Exhibitor", "Beta Exhibitor"),
        ("sponsors", "Zebra Sponsor", "Alpha Sponsor", "Alpha Sponsor", "Zebra Sponsor"),
    ],
)
def test_clearing_sort_restores_drag_and_drop_and_default_order(
    event, settings, route, first_text, second_text, sorted_first, sorted_second
):
    _seed_tables(event)
    client = _organizer_client(event)
    base_url = reverse(f"plugins:exhibition:{route}", kwargs=_kwargs(event))

    default_html = _get_page(client, base_url, settings)
    assert "dragsort-url=" in default_html
    assert default_html.index(first_text) < default_html.index(second_text)

    sorted_html = _get_page(client, f"{base_url}?ordering=name", settings)
    sorted_soup = _parse(sorted_html)
    assert "dragsort-url=" not in sorted_html
    assert sorted_html.index(sorted_first) < sorted_html.index(sorted_second)
    assert "custom order" in sorted_soup.select_one("[data-sort-clear-bar]").get_text().lower()

    clear_href = sorted_soup.select_one("a.list-clear-sort-btn")["href"]
    restored_html = _get_page(client, f"{base_url}{clear_href}", settings)
    assert "dragsort-url=" in restored_html
    assert restored_html.index(first_text) < restored_html.index(second_text)


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["email.outbox", "email.sent"])
def test_disallowed_recipient_sort_hides_active_arrow_and_clear_bar_for_reviewer(event, settings, route):
    _seed_tables(event)
    reviewer_client = _organizer_client(
        event,
        can_change_event_settings=False,
        can_view_orders=False,
        is_exhibition_reviewer=True,
        hide_exhibition_applicant_emails=True,
    )
    base_url = reverse(f"plugins:exhibition:{route}", kwargs=_kwargs(event))
    soup = _parse(
        _get_page(reviewer_client, f"{base_url}?ordering=to_email", settings, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    )

    assert _active_sort_links(soup) == []
    assert soup.select_one("[data-sort-clear-bar]") is None
    assert _hidden_ordering_value(soup) == ""


@pytest.mark.django_db
def test_orders_numeric_and_date_sort_directions_and_tooltips(event, settings):
    _seed_tables(event)
    client = _organizer_client(event)
    base_url = reverse("plugins:exhibition:orders", kwargs=_kwargs(event))

    total_asc = _get_page(client, f"{base_url}?ordering=total", settings)
    assert total_asc.index("ORD-A") < total_asc.index("ORD-B")
    total_asc_active = _active_sort_links(_parse(total_asc))[0]
    assert "(low to high)" in total_asc_active["title"].lower()

    total_desc = _get_page(client, f"{base_url}?ordering=-total", settings)
    assert total_desc.index("ORD-B") < total_desc.index("ORD-A")
    total_desc_active = _active_sort_links(_parse(total_desc))[0]
    assert "(high to low)" in total_desc_active["title"].lower()

    created_asc = _get_page(client, f"{base_url}?ordering=created", settings)
    assert created_asc.index("ORD-B") < created_asc.index("ORD-A")
    created_asc_active = _active_sort_links(_parse(created_asc))[0]
    assert "(oldest first)" in created_asc_active["title"].lower()

    created_desc = _get_page(client, f"{base_url}?ordering=-created", settings)
    assert created_desc.index("ORD-A") < created_desc.index("ORD-B")
    created_desc_active = _active_sort_links(_parse(created_desc))[0]
    assert "(latest first)" in created_desc_active["title"].lower()


@pytest.mark.django_db
def test_exhibitor_and_sponsor_custom_tooltips(event, settings):
    _seed_tables(event)
    client = _organizer_client(event)
    url = reverse("plugins:exhibition:exhibitors", kwargs=_kwargs(event))
    exhibitors_soup = _parse(_get_page(client, url, settings))
    titles = [link["title"].lower() for link in _sort_links(exhibitors_soup)]
    assert "sort by group (sponsors first)" in titles
    assert "sort by group (ungrouped first)" in titles
    assert "sort by vouchers (not sent first)" in titles
    assert "sort by vouchers (claimed first)" in titles


@pytest.mark.django_db
def test_orders_status_sorts_by_displayed_label_including_approval_pending(event, settings):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        for code, status, require_approval in [
            ("ORD-PEND", ExhibitionOrderStatus.PENDING, False),
            ("ORD-PAID", ExhibitionOrderStatus.PAID, False),
            ("ORD-EXPR", ExhibitionOrderStatus.EXPIRED, False),
            ("ORD-CANC", ExhibitionOrderStatus.CANCELLED, False),
            ("ORD-APPR", ExhibitionOrderStatus.PENDING, True),
        ]:
            ExhibitionOrder.objects.create(
                event=event,
                code=code,
                organization_name=f"Org {code}",
                name="Tester",
                email="tester@example.com",
                status=status,
                require_approval=require_approval,
                total=Decimal("10.00"),
            )

    client = _organizer_client(event)
    base_url = reverse("plugins:exhibition:orders", kwargs=_kwargs(event))
    expected_asc = ["ORD-APPR", "ORD-CANC", "ORD-EXPR", "ORD-PAID", "ORD-PEND"]

    asc_html = _get_page(client, f"{base_url}?ordering=status", settings)
    asc_positions = [asc_html.index(code) for code in expected_asc]
    assert asc_positions == sorted(asc_positions)

    desc_html = _get_page(client, f"{base_url}?ordering=-status", settings)
    desc_positions = [desc_html.index(code) for code in reversed(expected_asc)]
    assert desc_positions == sorted(desc_positions)


@pytest.mark.django_db
def test_request_submitter_sort_uses_display_name_and_preserves_email_privacy(event, settings):
    with scopes_disabled():
        unnamed = User.objects.create_user(email="alice-review@example.invalid", fullname=None, password="pw")
        zoe = User.objects.create_user(email="zoe@example.invalid", fullname="Zoe Review", password="pw")
        beta = User.objects.create_user(email="beta@example.invalid", fullname="Beta Review", password="pw")

        ExhibitionRequest.objects.create(
            event=event, name="Zoe Req", user=zoe, state=ExhibitionRequestState.SUBMITTED, is_exhibitor=True
        )
        ExhibitionRequest.objects.create(
            event=event, name="Alice Req", user=unnamed, state=ExhibitionRequestState.SUBMITTED, is_exhibitor=True
        )
        ExhibitionRequest.objects.create(
            event=event, name="Beta Req", user=beta, state=ExhibitionRequestState.SUBMITTED, is_exhibitor=True
        )

    base_url = reverse("plugins:exhibition:request.list", kwargs=_kwargs(event))

    # Visible-email users sort by displayed name (email fallback for unnamed users).
    manager_client = _organizer_client(event)
    asc_html = _get_page(manager_client, f"{base_url}?ordering=submitter", settings)
    assert asc_html.index("Alice Req") < asc_html.index("Beta Req") < asc_html.index("Zoe Req")

    desc_html = _get_page(manager_client, f"{base_url}?ordering=-submitter", settings)
    assert desc_html.index("Zoe Req") < desc_html.index("Beta Req") < desc_html.index("Alice Req")

    # Hidden-email reviewers sort by fullname only with unnamed users kept last in both directions.
    reviewer_client = _organizer_client(
        event,
        can_change_event_settings=False,
        can_view_orders=False,
        is_exhibition_reviewer=True,
        hide_exhibition_applicant_emails=True,
    )
    hidden_asc = _get_page(reviewer_client, f"{base_url}?ordering=submitter", settings)
    assert hidden_asc.index("Beta Req") < hidden_asc.index("Zoe Req") < hidden_asc.index("Alice Req")

    hidden_desc = _get_page(reviewer_client, f"{base_url}?ordering=-submitter", settings)
    assert hidden_desc.index("Zoe Req") < hidden_desc.index("Beta Req") < hidden_desc.index("Alice Req")
