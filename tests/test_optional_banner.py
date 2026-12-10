"""The exhibition banner is optional on both application forms; the public pages stand the logo in without one."""

from importlib import import_module

import pytest
from django.apps import apps
from django_scopes import scopes_disabled
from eventyay.base.models import Event

from exhibition.forms import ExhibitionRequestForm, ExhibitorInfoForm
from exhibition.models import ExhibitorSettings

FALLBACK_SENTENCE = "the logo stands in"


def _request_data(**extra):
    data = {
        "name": "Acme Corp",
        "social_links-TOTAL_FORMS": "0",
        "social_links-INITIAL_FORMS": "0",
        "extra_links-TOTAL_FORMS": "0",
        "extra_links-INITIAL_FORMS": "0",
    }
    data.update(extra)
    return data


@pytest.mark.django_db
def test_the_application_form_accepts_a_submission_without_a_banner(event, logo_upload):
    with scopes_disabled():
        form = ExhibitionRequestForm(event=event, data=_request_data(action="submit"), files=logo_upload())

        assert form.is_valid(), form.errors
        exhibition_request = form.save(commit=False)
        assert not exhibition_request.banner


@pytest.mark.django_db
def test_the_organizer_profile_form_accepts_an_exhibitor_without_a_banner(event, logo_upload):
    form = ExhibitorInfoForm(
        data={"name_0": "Acme", "exhibitor_group": "paid"},
        files=logo_upload(),
        event=event,
        organization_type="exhibitor",
    )

    assert "banner" not in form.errors


@pytest.mark.django_db
def test_both_forms_say_the_logo_stands_in_for_a_missing_banner(event):
    with scopes_disabled():
        request_form = ExhibitionRequestForm(event=event)
    profile_form = ExhibitorInfoForm(event=event, organization_type="exhibitor")

    for form in (request_form, profile_form):
        help_text = str(form.fields["banner"].help_text)
        assert FALLBACK_SENTENCE in help_text
        assert "1200 × 400" in help_text, "the organizer's size guidance should still follow the display note"


@pytest.mark.django_db
def test_the_banner_field_is_optional_but_still_offered_by_default(event):
    settings = ExhibitorSettings.objects.create(event=event)

    banner = settings.normalized_request_field_settings["banner"]

    assert banner["active"] is True
    assert banner["required"] is False


@pytest.mark.django_db
def test_an_organizer_may_ask_for_a_banner_again(event, logo_upload):
    """Optional is now the default, not a lock: an organizer who wants banners gets them enforced on both forms."""
    ExhibitorSettings.objects.create(
        event=event,
        request_field_settings={"banner": {"active": True, "required": True}},
    )

    with scopes_disabled():
        request_form = ExhibitionRequestForm(event=event, data=_request_data(action="submit"), files=logo_upload())
        assert not request_form.is_valid()
        assert "banner" in request_form.errors

    profile_form = ExhibitorInfoForm(
        data={"name_0": "Acme", "exhibitor_group": "paid"},
        files=logo_upload(),
        event=event,
        organization_type="exhibitor",
    )
    assert not profile_form.is_valid()
    assert "banner" in profile_form.errors


@pytest.mark.django_db
def test_a_draft_may_still_leave_a_required_banner_for_later(event):
    """Drafts skip required files, so asking for a banner never blocks an applicant from saving progress."""
    ExhibitorSettings.objects.create(
        event=event,
        request_field_settings={"banner": {"active": True, "required": True}},
    )

    with scopes_disabled():
        form = ExhibitionRequestForm(event=event, data=_request_data(action="draft"), draft_save=True)

        assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_the_migration_clears_only_the_stored_banner_requirement(event):
    """The lock wrote ``required: true`` back on every save; clearing it must leave the other fields alone."""
    flagged = ExhibitorSettings.objects.create(
        event=event,
        request_field_settings={
            "banner": {"active": True, "required": True, "position": 7, "label": "Hero image"},
            "logo": {"active": True, "required": True},
            "description": {"active": False, "required": False},
        },
    )
    other_event = Event.objects.create(organizer=event.organizer, name="Other", slug="other", date_from=event.date_from)
    untouched = ExhibitorSettings.objects.create(
        event=other_event, request_field_settings={"logo": {"active": True, "required": True}}
    )

    migration = import_module("exhibition.migrations.0041_banner_field_optional")
    migration.relax_stored_banner_requirement(apps, None)

    flagged.refresh_from_db()
    untouched.refresh_from_db()
    assert flagged.request_field_settings == {
        "banner": {"active": True, "required": False, "position": 7, "label": "Hero image"},
        "logo": {"active": True, "required": True},
        "description": {"active": False, "required": False},
    }
    assert untouched.request_field_settings == {"logo": {"active": True, "required": True}}
