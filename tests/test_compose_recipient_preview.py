import json

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import Client, RequestFactory
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models import Team
from eventyay.base.models.auth import User

from exhibition.forms import REQUEST_CHOICE_PREFIX
from exhibition.models import ExhibitionEmailDraft, ExhibitionRequest, ExhibitionRequestState
from exhibition.views import EmailComposeRecipientsView


def _preview(event, params):
    request = RequestFactory().get("/", params)
    request.event = event
    request.user = AnonymousUser()
    request.session = {}
    request._messages = FallbackStorage(request)
    view = EmailComposeRecipientsView()
    view.request = request
    view.kwargs = {}
    return json.loads(view.get(request).content)


def _application(event, name, state):
    user = User.objects.create_user(email=f"{name.lower().replace(' ', '')}@example.com", password="pw")
    return ExhibitionRequest.objects.create(event=event, user=user, name=name, state=state)


def _organizer_client(event, settings, *, can_view_emails=True):
    settings.DEBUG = True
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()
    settings.DEBUG_TOOLBAR_CONFIG = {"SHOW_TOOLBAR_CALLBACK": lambda request: False}
    user = User.objects.create_user(email="organizer@example.com", password="pw")
    with scopes_disabled():
        team = Team.objects.create(
            organizer=event.organizer,
            all_events=True,
            can_change_event_settings=can_view_emails,
            is_exhibition_reviewer=not can_view_emails,
            hide_exhibition_applicant_emails=not can_view_emails,
        )
        team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


@pytest.mark.django_db
def test_recipient_preview_lists_the_applications_in_the_chosen_states(event):
    with scopes_disabled():
        _application(event, "Accepted", ExhibitionRequestState.ACCEPTED)
        _application(event, "Confirmed", ExhibitionRequestState.CONFIRMED)
        _application(event, "Rejected", ExhibitionRequestState.REJECTED)

        data = _preview(event, {"states": [ExhibitionRequestState.ACCEPTED, ExhibitionRequestState.CONFIRMED]})

    assert data == {
        "count": 2,
        "recipients": [
            {"name": "Accepted", "email": "accepted@example.com"},
            {"name": "Confirmed", "email": "confirmed@example.com"},
        ],
    }


@pytest.mark.django_db
def test_recipient_preview_returns_empty_when_no_applications_match(event):
    with scopes_disabled():
        _application(event, "Accepted", ExhibitionRequestState.ACCEPTED)

        data = _preview(event, {"states": [ExhibitionRequestState.REJECTED]})

    assert data == {"count": 0, "recipients": []}


@pytest.mark.django_db
def test_recipient_preview_deduplicates_shared_emails_and_supports_count_only(event):
    with scopes_disabled():
        first = _application(event, "Alpha", ExhibitionRequestState.ACCEPTED)
        second = _application(event, "Beta", ExhibitionRequestState.ACCEPTED)
        second.email = first.user.email.upper()
        second.save(update_fields=["email"])

        full = _preview(event, {"states": [ExhibitionRequestState.ACCEPTED]})
        count_only_false = _preview(event, {"states": [ExhibitionRequestState.ACCEPTED], "count_only": "0"})
        count_only = _preview(event, {"states": [ExhibitionRequestState.ACCEPTED], "count_only": "1"})

    expected_full = {
        "count": 1,
        "recipients": [{"name": "Alpha", "email": first.user.email}],
    }
    assert full == expected_full
    assert count_only_false == expected_full
    assert count_only == {"count": 1}


@pytest.mark.django_db
def test_recipient_preview_prefers_explicit_organizations_over_filters(event):
    with scopes_disabled():
        accepted = _application(event, "Accepted", ExhibitionRequestState.ACCEPTED)
        _application(event, "Rejected", ExhibitionRequestState.REJECTED)

        data = _preview(
            event,
            {
                "states": [ExhibitionRequestState.REJECTED],
                "organizations": [f"{REQUEST_CHOICE_PREFIX}{accepted.pk}"],
            },
        )

    assert data == {
        "count": 1,
        "recipients": [{"name": "Accepted", "email": "accepted@example.com"}],
    }


@pytest.mark.django_db
def test_recipient_preview_hides_emails_when_restricted(event, settings):
    event.plugins = "exhibition"
    event.save(update_fields=["plugins"])
    with scopes_disabled():
        _application(event, "Accepted", ExhibitionRequestState.ACCEPTED)

    url = reverse(
        "plugins:exhibition:email.compose.recipients",
        kwargs={"organizer": event.organizer.slug, "event": event.slug},
    )
    response = _organizer_client(event, settings, can_view_emails=False).get(url)

    assert response.status_code == 200
    assert json.loads(response.content) == {
        "count": 1,
        "recipients": [{"name": "Accepted", "email": ""}],
    }


@pytest.mark.django_db
@pytest.mark.parametrize("with_draft", [False, True])
def test_compose_and_edit_draft_render_audience_header_and_recipients_dialog(event, settings, with_draft):
    event.plugins = "exhibition"
    event.save(update_fields=["plugins"])
    kwargs = {}
    if with_draft:
        with scopes_disabled():
            draft = ExhibitionEmailDraft.objects.create(event=event, subject="Draft subject", states=["accepted"])
        kwargs["draft"] = draft.pk
    url = reverse(
        "plugins:exhibition:email.compose",
        kwargs={"organizer": event.organizer.slug, "event": event.slug},
    )
    response = _organizer_client(event, settings).get(url, kwargs)

    assert response.status_code == 200
    html = response.content.decode()
    assert 'id="recipient-count"' in html
    assert 'id="show-recipient-list"' in html
    assert 'id="clear-filters"' in html
    assert 'id="recipient-list-dialog"' in html
    assert "data-compose-recipient-preview-button" not in html
    assert "Preview recipients" not in html


@pytest.mark.django_db
@pytest.mark.parametrize("via_draft", [False, True])
def test_single_applicant_compose_omits_audience_controls_and_dialog(event, settings, via_draft):
    event.plugins = "exhibition"
    event.save(update_fields=["plugins"])
    with scopes_disabled():
        application = _application(event, "Accepted", ExhibitionRequestState.ACCEPTED)
        if via_draft:
            draft = ExhibitionEmailDraft.objects.create(event=event, exhibition_request=application, subject="Hi")
            params = {"draft": draft.pk}
        else:
            params = {"request": application.code}
    url = reverse(
        "plugins:exhibition:email.compose",
        kwargs={"organizer": event.organizer.slug, "event": event.slug},
    )
    response = _organizer_client(event, settings).get(url, params)

    assert response.status_code == 200
    html = response.content.decode()
    assert 'id="id_single_recipient"' in html
    assert 'id="recipient-count"' not in html
    assert 'id="show-recipient-list"' not in html
    assert 'id="clear-filters"' not in html
    assert 'id="recipient-list-dialog"' not in html
