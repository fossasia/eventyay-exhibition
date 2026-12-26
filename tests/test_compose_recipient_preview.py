import json

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django_scopes import scopes_disabled
from eventyay.base.models.auth import User

from exhibition.models import ExhibitionRequest, ExhibitionRequestState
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
    user = User.objects.create_user(email=f"{name.lower()}@example.com", password="pw")
    return ExhibitionRequest.objects.create(event=event, user=user, name=name, state=state)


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
