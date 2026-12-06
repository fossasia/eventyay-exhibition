import json

import pytest
from bs4 import BeautifulSoup
from django.template.loader import render_to_string
from django.test import Client, override_settings
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models import User

from exhibition.models import (
    ExhibitionOrderQuestion,
    ExhibitionProduct,
    ExhibitionProductCategory,
    ExhibitionQuestion,
    ExhibitorInfo,
    ExhibitorSettings,
    SponsorGroup,
)

SIX_DOT_DRAG_HANDLE_PATH = "M9 7h2v2H9zm4 0h2v2h-2zM9 11h2v2H9zm4 0h2v2h-2zM9 15h2v2H9zm4 0h2v2h-2z"


def _url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


def _organizer_client(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        user = User.objects.create_user(email="organizer@example.com", password="secret", fullname="Organizer")
        team = event.organizer.teams.create(
            name="Organizers",
            all_events=True,
            can_change_event_settings=True,
        )
        team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


def _assert_rooms_and_stages_handle(handle, *, is_sortable=False):
    classes = handle.get("class", [])
    assert "dragsort-handle" in classes
    assert "btn-primary" not in classes
    assert handle.get("aria-label")
    assert handle.get("title")
    svg = handle.find("svg")
    assert svg is not None
    assert svg.get("aria-hidden") == "true"
    path = svg.find("path")
    assert path is not None
    assert path.get("d") == SIX_DOT_DRAG_HANDLE_PATH
    assert path.get("d").lower().count("z") == 6
    if is_sortable:
        assert "sponsor-group-drag-handle" in classes
        assert "dragsort-button" not in classes
        assert handle.has_attr("data-group-drag-handle")
    else:
        assert "dragsort-button" in classes
        assert handle.get("draggable") == "true"


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_all_seven_lists_render_rooms_and_stages_drag_handles(event):
    client = _organizer_client(event)
    with scopes_disabled():
        category = ExhibitionProductCategory.objects.create(event=event, name={"en": "Packages"})
        ExhibitionProduct.objects.create(event=event, name={"en": "Booth A"}, category=category)
        group = SponsorGroup.objects.create(event=event, name={"en": "Gold"}, level=1)
        ExhibitorInfo.objects.create(event=event, name="Acme Exhibitor", is_exhibitor=True, active=True)
        ExhibitorInfo.objects.create(
            event=event,
            name="Acme Sponsor",
            is_exhibitor=False,
            is_sponsor=True,
            sponsor_group=group,
            active=True,
        )
        ExhibitionQuestion.objects.create(event=event, question={"en": "Custom Call Q"}, variant="text", position=0)
        ExhibitionOrderQuestion.objects.create(
            event=event, question={"en": "Custom Order Q"}, variant="text", position=0
        )

    dragsort_pages = [
        ("products", {}),
        ("products.categories", {}),
        ("exhibitors", {}),
        ("sponsors", {}),
        ("call.questions", {}),
        ("products.order_form", {}),
    ]

    for route_name, kwargs in dragsort_pages:
        response = client.get(_url(event, route_name, **kwargs))
        assert response.status_code == 200, route_name
        html = response.content.decode()
        assert "fa-arrows" not in html, route_name

        soup = BeautifulSoup(html, "html.parser")
        tbodies = soup.select("tbody[dragsort-url]")
        assert tbodies, route_name
        rows = soup.select("tr[dragsort-id]")
        assert rows, route_name
        for row in rows:
            assert row.get("draggable") == "false", route_name
            handles = row.select("button.dragsort-handle.dragsort-button")
            assert len(handles) == 1, route_name
            _assert_rooms_and_stages_handle(handles[0], is_sortable=False)

    settings_response = client.get(_url(event, "settings.sponsors"))
    assert settings_response.status_code == 200
    settings_html = settings_response.content.decode()
    assert "fa-arrows" not in settings_html
    settings_soup = BeautifulSoup(settings_html, "html.parser")
    group_table = settings_soup.select_one("table.sponsor-groups-table[data-group-reorder-url]")
    assert group_table is not None
    group_rows = group_table.select("tr.sponsor-group-row[data-group-id]")
    assert len(group_rows) == 1
    assert group_rows[0].get("draggable") == "false"
    group_handles = group_rows[0].select("button.dragsort-handle[data-group-drag-handle]")
    assert len(group_handles) == 1
    _assert_rooms_and_stages_handle(group_handles[0], is_sortable=True)


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
@pytest.mark.parametrize(
    ("route_name", "factory"),
    [
        (
            "exhibitors",
            lambda event: [
                ExhibitorInfo.objects.create(event=event, name="Alpha Co", is_exhibitor=True, active=True),
                ExhibitorInfo.objects.create(event=event, name="Beta Co", is_exhibitor=True, active=True),
            ],
        ),
        (
            "sponsors",
            lambda event: [
                ExhibitorInfo.objects.create(
                    event=event, name="Alpha Co", is_exhibitor=False, is_sponsor=True, active=True
                ),
                ExhibitorInfo.objects.create(
                    event=event, name="Beta Co", is_exhibitor=False, is_sponsor=True, active=True
                ),
            ],
        ),
    ],
)
def test_exhibitors_and_sponsors_disable_drag_handles_when_filtered_or_paginated(event, route_name, factory):
    client = _organizer_client(event)
    with scopes_disabled():
        factory(event)

    unfiltered = client.get(_url(event, route_name))
    assert unfiltered.context["reorder_enabled"] is True
    assert "dragsort-button" in unfiltered.content.decode()

    filtered = client.get(_url(event, route_name) + "?query=Alpha")
    assert filtered.context["reorder_enabled"] is False
    filtered_soup = BeautifulSoup(filtered.content.decode(), "html.parser")
    assert not filtered_soup.select(".dragsort-button")
    assert not filtered_soup.select("tbody[dragsort-url]")
    assert not filtered_soup.select("tr[dragsort-id]")

    paginated = client.get(_url(event, route_name) + "?page_size=1")
    assert paginated.context["reorder_enabled"] is False
    paginated_soup = BeautifulSoup(paginated.content.decode(), "html.parser")
    assert not paginated_soup.select(".dragsort-button")
    assert not paginated_soup.select("tbody[dragsort-url]")
    assert not paginated_soup.select("tr[dragsort-id]")


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_all_seven_reorder_endpoints_preserve_positions_and_levels(event):
    client = _organizer_client(event)
    with scopes_disabled():
        cat1 = ExhibitionProductCategory.objects.create(event=event, name={"en": "Cat 1"}, position=0)
        cat2 = ExhibitionProductCategory.objects.create(event=event, name={"en": "Cat 2"}, position=1)
        prod1 = ExhibitionProduct.objects.create(event=event, name={"en": "Prod 1"}, category=cat1, position=0)
        prod2 = ExhibitionProduct.objects.create(event=event, name={"en": "Prod 2"}, category=cat1, position=1)

        group1 = SponsorGroup.objects.create(event=event, name={"en": "Gold"}, level=1)
        group2 = SponsorGroup.objects.create(event=event, name={"en": "Silver"}, level=2)

        ex1 = ExhibitorInfo.objects.create(event=event, name="Ex 1", is_exhibitor=True, exhibitor_position=0)
        ex2 = ExhibitorInfo.objects.create(event=event, name="Ex 2", is_exhibitor=True, exhibitor_position=1)
        sp1 = ExhibitorInfo.objects.create(
            event=event, name="Sp 1", is_exhibitor=False, is_sponsor=True, sponsor_group=group1, sponsor_position=0
        )
        sp2 = ExhibitorInfo.objects.create(
            event=event, name="Sp 2", is_exhibitor=False, is_sponsor=True, sponsor_group=group1, sponsor_position=1
        )

        cq1 = ExhibitionQuestion.objects.create(event=event, question={"en": "CQ1"}, variant="text", position=10)
        cq2 = ExhibitionQuestion.objects.create(event=event, question={"en": "CQ2"}, variant="text", position=11)
        oq1 = ExhibitionOrderQuestion.objects.create(event=event, question={"en": "OQ1"}, variant="text", position=10)
        oq2 = ExhibitionOrderQuestion.objects.create(event=event, question={"en": "OQ2"}, variant="text", position=11)

    # 1. Products
    assert (
        client.post(
            _url(event, "products.reorder") + f"?category_id={cat1.pk}",
            {"order": f"{prod2.pk},{prod1.pk}"},
        ).status_code
        == 204
    )
    # 2. Product categories
    assert (
        client.post(
            _url(event, "products.categories.reorder"),
            {"order": f"{cat2.pk},{cat1.pk}"},
        ).status_code
        == 204
    )
    # 3. Exhibitors
    assert (
        client.post(
            _url(event, "exhibitors.reorder"),
            {"order": f"{ex2.pk},{ex1.pk}"},
        ).status_code
        == 204
    )
    # 4. Sponsors
    assert (
        client.post(
            _url(event, "sponsors.reorder") + f"?group_id={group1.pk}",
            {"order": f"{sp2.pk},{sp1.pk}"},
        ).status_code
        == 204
    )
    # 5. Call questions
    assert (
        client.post(
            _url(event, "call.questions"),
            {"order": f"{cq2.pk},{cq1.pk}"},
        ).status_code
        == 204
    )
    # 6. Order-form fields
    assert (
        client.post(
            _url(event, "products.order_form"),
            {"order": f"{oq2.pk},{oq1.pk}"},
        ).status_code
        == 204
    )
    # 7. Sponsor groups
    group_res = client.post(
        _url(event, "reorder_groups"),
        data=json.dumps({"group_ids": [group2.pk, group1.pk]}),
        content_type="application/json",
    )
    assert group_res.status_code == 200
    assert group_res.json() == {
        "levels": [
            {"id": group2.pk, "level": 1},
            {"id": group1.pk, "level": 2},
        ]
    }

    with scopes_disabled():
        prod1.refresh_from_db()
        prod2.refresh_from_db()
        assert (prod2.position, prod1.position) == (0, 1)

        cat1.refresh_from_db()
        cat2.refresh_from_db()
        assert (cat2.position, cat1.position) == (0, 1)

        ex1.refresh_from_db()
        ex2.refresh_from_db()
        assert (ex2.exhibitor_position, ex1.exhibitor_position) == (0, 1)

        sp1.refresh_from_db()
        sp2.refresh_from_db()
        assert (sp2.sponsor_position, sp1.sponsor_position) == (0, 1)

        cq1.refresh_from_db()
        cq2.refresh_from_db()
        assert cq2.position < cq1.position

        oq1.refresh_from_db()
        oq2.refresh_from_db()
        assert oq2.position < oq1.position

        group1.refresh_from_db()
        group2.refresh_from_db()
        assert (group2.level, group1.level) == (1, 2)
        assert ExhibitorSettings.objects.filter(event=event).exists()


@pytest.mark.parametrize(
    ("context", "expected_tag", "expected_label"),
    [
        ({}, "button", "Move"),
        ({"mode": "sortable"}, "button", "Move"),
        ({"disabled": True}, "span", "Move"),
        ({"disabled": True, "label": "Reordering disabled"}, "span", "Reordering disabled"),
    ],
)
def test_drag_handle_template_modes_and_labels(context, expected_tag, expected_label):
    html = render_to_string("exhibitors/_drag_handle.html", context)
    soup = BeautifulSoup(html, "html.parser")
    handle = soup.find(expected_tag)
    assert handle is not None
    assert "dragsort-handle" in handle.get("class", [])
    assert handle.get("title") == expected_label
    assert handle.get("aria-label") == expected_label
    if context.get("disabled"):
        assert "disabled" in handle.get("class", [])
        assert handle.get("aria-disabled") == "true"
    else:
        _assert_rooms_and_stages_handle(handle, is_sortable=context.get("mode") == "sortable")

    svg = handle.find("svg")
    assert svg is not None
    assert svg.get("aria-hidden") == "true"
    path = svg.find("path")
    assert path is not None
    assert path.get("d") == SIX_DOT_DRAG_HANDLE_PATH
    assert path.get("d").lower().count("z") == 6
