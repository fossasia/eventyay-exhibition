import pytest
from django.test import Client
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models import Team
from eventyay.base.models.auth import User

from exhibition.models import (
    ExhibitionCustomEmailTemplate,
    ExhibitionEmailDraft,
    ExhibitionProduct,
    ExhibitionWaitingListEntry,
    ExhibitorInfo,
)
from exhibition.utils import parse_id

# The last one is a number, but too large to be an id.
BAD_IDS = ["abc", "1,", "\u00b2", "9" * 30]


@pytest.fixture(autouse=True)
def _organizer_pages(settings):
    settings.DEBUG = True
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()


@pytest.fixture
def organizer_client(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save(update_fields=["plugins"])
        user = User.objects.create_user(email="team@example.com", password="pw")
        team = Team.objects.create(
            organizer=event.organizer,
            all_events=True,
            can_change_event_settings=True,
            can_change_items=True,
            can_view_orders=True,
            can_change_orders=True,
        )
        team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


def _get(client, event, name, query):
    url = reverse(f"plugins:exhibition:{name}", kwargs={"organizer": event.organizer.slug, "event": event.slug})
    return client.get(url, query)


@pytest.mark.parametrize(
    ("value", "expected"), [("7", 7), ("abc", None), ("", None), ("1,", None), ("\u00b2", None), (None, None)]
)
def test_parse_id(value, expected):
    assert parse_id(value) == expected


@pytest.mark.django_db
def test_waiting_list_filters_by_product(organizer_client, event):
    with scopes_disabled():
        product = ExhibitionProduct.objects.create(event=event, name="Booth", price=10)
        entry = ExhibitionWaitingListEntry.objects.create(event=event, product=product, email="a@example.com")

    response = _get(organizer_client, event, "products.waitinglist", {"product": product.pk})
    assert response.status_code == 200
    assert list(response.context["object_list"]) == [entry]

    for value in BAD_IDS:
        response = _get(organizer_client, event, "products.waitinglist", {"product": value})
        assert response.status_code == 200
        assert list(response.context["object_list"]) == []


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["exhibitors", "sponsors"])
def test_export_skips_ids_that_are_not_numbers(organizer_client, event, name):
    with scopes_disabled():
        chosen, _other = (
            ExhibitorInfo.objects.create(event=event, name=title, is_exhibitor=True, is_sponsor=True)
            for title in ("Chosen", "Other")
        )
    export = {"download": "yes", "_format": "default"}

    response = _get(organizer_client, event, name, {**export, "pk": BAD_IDS})
    assert response.status_code == 200
    assert "Chosen" not in response.content.decode()
    assert "Other" not in response.content.decode()

    response = _get(organizer_client, event, name, {**export, "pk": [chosen.pk, "abc"]})
    assert response.status_code == 200
    assert "Chosen" in response.content.decode()
    assert "Other" not in response.content.decode()


@pytest.mark.django_db
def test_compose_opens_a_draft_or_returns_404(organizer_client, event):
    with scopes_disabled():
        draft = ExhibitionEmailDraft.objects.create(event=event, subject="Saved subject", body="Saved body")

    response = _get(organizer_client, event, "email.compose", {"draft": draft.pk})
    assert response.status_code == 200
    assert str(response.context["form"].initial["subject"]) == "Saved subject"

    for value in BAD_IDS:
        assert _get(organizer_client, event, "email.compose", {"draft": value}).status_code == 404


@pytest.mark.django_db
def test_compose_ignores_a_template_id_that_is_not_a_number(organizer_client, event):
    with scopes_disabled():
        template = ExhibitionCustomEmailTemplate.objects.create(
            event=event, name="Welcome", subject="Template subject", body="Template body"
        )

    response = _get(organizer_client, event, "email.compose", {"template": template.pk})
    assert str(response.context["form"].initial["subject"]) == "Template subject"

    for value in BAD_IDS:
        response = _get(organizer_client, event, "email.compose", {"template": value})
        assert response.status_code == 200
        assert "subject" not in response.context["form"].initial
