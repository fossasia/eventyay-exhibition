import json
import re
from types import SimpleNamespace

import pytest
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import QuerySet
from django.test import RequestFactory
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models import LogEntry, Question, Team
from eventyay.base.models.auth import User
from eventyay.common.forms.widgets import I18nRichTextWidget, RichTextWidget
from eventyay.consts import SizeKey
from rest_framework import serializers

from exhibition.api import ExhibitorInfoSerializer, LeadCreateView
from exhibition.forms import (
    CallSettingsForm,
    ExhibitionRequestForm,
    ExhibitorDeviceDefaultsForm,
    ExhibitorInfoForm,
    SponsorGroupForm,
)
from exhibition.models import (
    LOG_GROUP_DELETED,
    REQUEST_DEFAULT_FIELD_KEYS,
    ExhibitionRequest,
    ExhibitorInfo,
    ExhibitorSettings,
    SponsorGroup,
    get_next_sponsor_group_level,
    organization_folder_name,
)
from exhibition.views import (
    ExhibitionDefaultFieldEditView,
    ExhibitionDefaultFieldResetView,
    ExhibitionQuestionListView,
    ExhibitorListView,
    SettingsView,
    SponsorGroupReorderView,
)


def make_exhibitor_settings(event):
    return ExhibitorSettings.objects.create(
        event=event,
        exhibitors_access_mail_subject="",
        exhibitors_access_mail_body="",
    )


def login_settings_user(client, event, settings):
    settings.DEBUG = True
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()
    event.plugins = "exhibition"
    event.save(update_fields=["plugins"])
    make_exhibitor_settings(event)
    user = User.objects.create_superuser("admin@dummy.dummy", "dummy")
    team = Team.objects.create(
        organizer=event.organizer,
        all_events=True,
        can_change_event_settings=True,
    )
    team.members.add(user)
    client.force_login(user)


def sponsor_group_delete_url(event, group):
    return reverse(
        "plugins:exhibition:settings.sponsors.delete_group",
        kwargs={
            "organizer": event.organizer.slug,
            "event": event.slug,
            "pk": group.pk,
        },
    )


@pytest.mark.django_db
def test_create_exhibitor_info(event):
    # CREATE: Simulate an image upload and create an exhibitor
    logo = SimpleUploadedFile("test_logo.jpg", b"file_content", content_type="image/jpeg")

    exhibitor = ExhibitorInfo.objects.create(
        event=event,
        name="Test Exhibitor",
        description="This is a test exhibitor",
        url="http://testexhibitor.com",
        email="test@example.com",
        logo=logo,
        lead_scanning_enabled=True,
    )

    # Verify the exhibitor was created and the fields are correct
    assert exhibitor.name == "Test Exhibitor"
    assert exhibitor.description == "This is a test exhibitor"
    assert exhibitor.url == "http://testexhibitor.com"
    assert exhibitor.email == "test@example.com"
    assert re.fullmatch(
        r"exhibitors/logos/test-exhibitor/test_logo(?:_[A-Za-z0-9]{7})?\.jpg",
        exhibitor.logo.name,
    )
    assert exhibitor.lead_scanning_enabled is True


@pytest.mark.django_db
def test_read_exhibitor_info(event):
    # CREATE an exhibitor first to test reading
    logo = SimpleUploadedFile("test_logo.jpg", b"file_content", content_type="image/jpeg")
    exhibitor = ExhibitorInfo.objects.create(
        event=event,
        name="Test Exhibitor",
        description="This is a test exhibitor",
        url="http://testexhibitor.com",
        email="test@example.com",
        logo=logo,
        lead_scanning_enabled=True,
    )

    # READ: Fetch the exhibitor from the database and verify fields
    exhibitor_from_db = ExhibitorInfo.objects.get(id=exhibitor.id)
    assert exhibitor_from_db.name == "Test Exhibitor"
    assert exhibitor_from_db.description == "This is a test exhibitor"
    assert exhibitor_from_db.url == "http://testexhibitor.com"
    assert exhibitor_from_db.email == "test@example.com"
    assert exhibitor_from_db.lead_scanning_enabled is True


@pytest.mark.django_db
def test_update_exhibitor_info(event):
    # CREATE an exhibitor first to test updating
    logo = SimpleUploadedFile("test_logo.jpg", b"file_content", content_type="image/jpeg")
    exhibitor = ExhibitorInfo.objects.create(
        event=event,
        name="Test Exhibitor",
        description="This is a test exhibitor",
        url="http://testexhibitor.com",
        email="test@example.com",
        logo=logo,
        lead_scanning_enabled=True,
    )

    # UPDATE: Modify some fields and save the changes
    exhibitor.name = "Updated Exhibitor"
    exhibitor.description = "This is an updated description"
    exhibitor.lead_scanning_enabled = False
    exhibitor.save()

    # Verify the updated fields
    updated_exhibitor = ExhibitorInfo.objects.get(id=exhibitor.id)
    assert updated_exhibitor.name == "Updated Exhibitor"
    assert updated_exhibitor.description == "This is an updated description"
    assert updated_exhibitor.lead_scanning_enabled is False


@pytest.mark.django_db
def test_delete_exhibitor_info(event):
    # CREATE an exhibitor first to test deleting
    logo = SimpleUploadedFile("test_logo.jpg", b"file_content", content_type="image/jpeg")
    exhibitor = ExhibitorInfo.objects.create(
        event=event,
        name="Test Exhibitor",
        description="This is a test exhibitor",
        url="http://testexhibitor.com",
        email="test@example.com",
        logo=logo,
        lead_scanning_enabled=True,
    )

    # DELETE: Delete the exhibitor and verify it no longer exists
    exhibitor_id = exhibitor.id
    exhibitor.delete()

    with pytest.raises(ExhibitorInfo.DoesNotExist):
        ExhibitorInfo.objects.get(id=exhibitor_id)


@pytest.mark.django_db
def test_sponsor_group_form_accepts_event_kwarg_and_preserves_existing_level(event):
    with scopes_disabled():
        form = SponsorGroupForm(event=event)
        assert form.event == event

        group = SponsorGroup.objects.create(event=event, name="Legacy Group", level=0)
        form = SponsorGroupForm(instance=group, event=event)
        form.cleaned_data = {"level": None}
        assert form.clean_level() == 0


@pytest.mark.django_db
def test_next_sponsor_group_level_uses_shared_helper(event):
    SponsorGroup.objects.create(event=event, name="Gold", level=2)
    SponsorGroup.objects.create(event=event, name="Silver", level=5)

    assert get_next_sponsor_group_level(event) == 6
    assert SponsorGroup._meta.get_field("level").default == 1


@pytest.mark.django_db
def test_exhibitor_serializer_exposes_sponsor_group_level_in_output(event):
    group = SponsorGroup.objects.create(event=event, name="Gold", level=3)
    exhibitor = ExhibitorInfo.objects.create(
        event=event,
        name="Test Exhibitor",
        is_sponsor=True,
        sponsor_group=group,
    )

    data = ExhibitorInfoSerializer(instance=exhibitor, context={"event": event}).data

    assert data["sponsor_group_name"] == group.localized_name
    assert data["sponsor_group_level"] == 3


@pytest.mark.django_db
def test_exhibitor_serializer_rejects_level_mismatch_without_mutating_group(event):
    group = SponsorGroup.objects.create(event=event, name="Gold", level=1)
    serializer = ExhibitorInfoSerializer(context={"event": event})

    with pytest.raises(serializers.ValidationError) as excinfo:
        serializer._resolve_sponsor_group("Gold", sponsor_group_level=2)

    group.refresh_from_db()
    assert str(excinfo.value.detail["sponsor_group_level"]) == "Level does not match existing sponsor group."
    assert group.level == 1


@pytest.mark.django_db
def test_sponsor_group_reorder_requires_complete_unique_group_ids(event):
    group_one = SponsorGroup.objects.create(event=event, name="Gold", level=1)
    group_two = SponsorGroup.objects.create(event=event, name="Silver", level=2)
    factory = RequestFactory()
    view = SponsorGroupReorderView()

    duplicate_request = factory.post(
        "/reorder",
        data=json.dumps({"group_ids": [group_one.pk, group_one.pk]}),
        content_type="application/json",
    )
    duplicate_request.event = event
    duplicate_response = view.post(duplicate_request)
    assert duplicate_response.status_code == 400

    subset_request = factory.post(
        "/reorder",
        data=json.dumps({"group_ids": [group_two.pk]}),
        content_type="application/json",
    )
    subset_request.event = event
    subset_response = view.post(subset_request)
    assert subset_response.status_code == 400

    valid_request = factory.post(
        "/reorder",
        data=json.dumps({"group_ids": [group_two.pk, group_one.pk]}),
        content_type="application/json",
    )
    valid_request.event = event
    valid_response = view.post(valid_request)
    assert valid_response.status_code == 200

    group_one.refresh_from_db()
    group_two.refresh_from_db()
    assert group_two.level == 1
    assert group_one.level == 2


@pytest.mark.django_db
def test_sponsor_group_delete_requires_confirmation(client, event, settings):
    login_settings_user(client, event, settings)
    group = SponsorGroup.objects.create(event=event, name="Gold", level=1)

    response = client.get(sponsor_group_delete_url(event, group))
    delete_response = client.delete(sponsor_group_delete_url(event, group))

    assert response.status_code == 200
    assert delete_response.status_code == 405
    assert SponsorGroup.objects.filter(pk=group.pk).exists()
    assert not LogEntry.objects.filter(event=event, action_type=LOG_GROUP_DELETED).exists()
    assert 'Are you sure you want to delete the sponsor group "Gold"?' in response.content.decode()


@pytest.mark.django_db
def test_sponsor_group_delete_removes_empty_group(client, event, settings):
    login_settings_user(client, event, settings)
    group = SponsorGroup.objects.create(event=event, name="Gold", level=1)

    response = client.post(sponsor_group_delete_url(event, group))

    assert response.status_code == 302
    assert response.url == reverse(
        "plugins:exhibition:settings.sponsors",
        kwargs={"organizer": event.organizer.slug, "event": event.slug},
    )
    assert not SponsorGroup.objects.filter(pk=group.pk).exists()
    assert LogEntry.objects.filter(event=event, action_type=LOG_GROUP_DELETED).exists()


@pytest.mark.django_db
def test_sponsor_group_delete_locks_group_before_checking_assignments(client, event, settings, monkeypatch):
    login_settings_user(client, event, settings)
    group = SponsorGroup.objects.create(event=event, name="Gold", level=1)
    connection = transaction.get_connection()
    base_atomic_depth = len(connection.atomic_blocks)
    lock_states = []
    delete_states = []
    select_for_update = QuerySet.select_for_update
    delete = SponsorGroup.delete

    def track_sponsor_group_lock(queryset, *args, **kwargs):
        if queryset.model is SponsorGroup:
            lock_states.append((connection.in_atomic_block, len(connection.atomic_blocks)))
        return select_for_update(queryset, *args, **kwargs)

    def track_sponsor_group_delete(group, *args, **kwargs):
        delete_states.append((connection.in_atomic_block, len(connection.atomic_blocks)))
        return delete(group, *args, **kwargs)

    monkeypatch.setattr(QuerySet, "select_for_update", track_sponsor_group_lock)
    monkeypatch.setattr(SponsorGroup, "delete", track_sponsor_group_delete)

    response = client.post(sponsor_group_delete_url(event, group))

    assert response.status_code == 302
    assert lock_states == [(True, base_atomic_depth + 1)]
    assert delete_states == [(True, base_atomic_depth + 1)]


@pytest.mark.django_db
def test_sponsor_group_delete_is_unavailable_when_assigned(client, event, settings):
    login_settings_user(client, event, settings)
    group = SponsorGroup.objects.create(event=event, name="Gold", level=1)
    ExhibitorInfo.objects.create(
        event=event,
        name="Assigned sponsor",
        is_sponsor=True,
        sponsor_group=group,
    )
    delete_url = sponsor_group_delete_url(event, group)

    settings_response = client.get(
        reverse(
            "plugins:exhibition:settings.sponsors",
            kwargs={"organizer": event.organizer.slug, "event": event.slug},
        )
    )
    delete_response = client.post(delete_url)

    assert delete_url not in settings_response.content.decode()
    assert delete_response.status_code == 302
    response_messages = [str(message) for message in get_messages(delete_response.wsgi_request)]
    assert "This sponsor group cannot be deleted while it is assigned to organizations." in response_messages
    assert SponsorGroup.objects.filter(pk=group.pk).exists()
    assert not LogEntry.objects.filter(event=event, action_type=LOG_GROUP_DELETED).exists()


@pytest.mark.django_db
def test_call_settings_form_renders_call_text_without_preview(client, event, settings):
    settings.DEBUG = True
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save(update_fields=["plugins"])
        make_exhibitor_settings(event)

        user = User.objects.create_superuser("admin@dummy.dummy", "dummy")
        team = Team.objects.create(
            organizer=event.organizer,
            all_events=True,
            can_create_events=True,
            can_change_teams=True,
            can_change_organizer_settings=True,
            can_change_event_settings=True,
            can_change_items=True,
            can_view_orders=True,
            can_change_orders=True,
            can_view_vouchers=True,
            can_change_vouchers=True,
        )
        team.members.add(user)
    client.force_login(user)

    url = reverse(
        "plugins:exhibition:settings.call",
        kwargs={
            "organizer": event.organizer.slug,
            "event": event.slug,
        },
    )
    response = client.get(url)
    assert response.status_code == 200
    content = response.content.decode()
    call_form = CallSettingsForm(event=event)
    assert isinstance(call_form.fields["call_text"].widget, I18nRichTextWidget)
    assert 'name="call_text_0"' in content
    assert 'data-tiptap-profile="richtext"' in content
    assert "call_text_preview" not in content
    assert "data-email-preview-wrapper" not in content
    assert "call-text-preview-note" not in content


@pytest.mark.django_db
def test_save_field_order_persists_new_order(event):
    settings = make_exhibitor_settings(event)
    view = ExhibitionQuestionListView()
    view.save_field_order(settings, "social_links,logo,banner,name")

    settings.refresh_from_db()
    assert settings.ordered_request_field_keys[:4] == ["social_links", "logo", "banner", "name"]
    assert set(settings.ordered_request_field_keys) == set(REQUEST_DEFAULT_FIELD_KEYS)


@pytest.mark.django_db
def test_request_form_reflects_saved_field_order(event):
    settings = make_exhibitor_settings(event)
    view = ExhibitionQuestionListView()
    view.save_field_order(settings, "description,name")

    form = ExhibitionRequestForm(event=event)
    field_names = list(form.fields.keys())
    assert field_names.index("description") < field_names.index("name")


@pytest.mark.django_db
def test_request_items_interleaves_reordered_formset_field(event):
    settings = make_exhibitor_settings(event)
    stored = settings.request_field_settings
    stored["social_links"]["active"] = True
    settings.save(update_fields=["request_field_settings"])

    view = ExhibitionQuestionListView()
    view.save_field_order(settings, "social_links,name")

    form = ExhibitionRequestForm(event=event)
    items = form.request_items
    assert items[0]["kind"] == "social_links"
    assert items[1]["kind"] == "field"
    assert items[1]["key"] == "name"
    assert items[1]["field"].name == "name"


@pytest.mark.django_db
def test_required_dropdown_value_persists_as_boolean(event):
    settings = make_exhibitor_settings(event)
    view = ExhibitionQuestionListView()
    request = RequestFactory().post("/", data={"url_active": "on", "url_required": "required"})
    request.event = event
    request.session = {}
    setattr(request, "_messages", FallbackStorage(request))
    view.request = request
    view.post(request)

    settings.refresh_from_db()
    assert settings.normalized_request_field_settings["url"]["required"] is True


def _default_field_request(event, method="post", data=None):
    factory = RequestFactory()
    request = getattr(factory, method)("/", data=data or {})
    request.event = event
    request.session = {}
    setattr(request, "_messages", FallbackStorage(request))
    return request


@pytest.mark.django_db
def test_default_field_edit_overrides_label_and_help_text(event):
    settings = make_exhibitor_settings(event)
    view = ExhibitionDefaultFieldEditView()
    view.request = _default_field_request(event)
    view.kwargs = {"key": "name"}
    form = view.get_form_class()(
        data={"label": "University name", "help_text": "Use the official name."},
        field_setting=view.get_field_setting(),
    )
    assert form.is_valid(), form.errors
    view.form_valid(form)

    settings.refresh_from_db()
    normalized = settings.normalized_request_field_settings
    assert normalized["name"]["label"] == "University name"
    assert normalized["name"]["help_text"] == "Use the official name."

    request_form = ExhibitionRequestForm(event=event)
    assert str(request_form.fields["name"].label) == "University name"
    assert str(request_form.fields["name"].help_text) == "Use the official name."


@pytest.mark.django_db
def test_default_field_edit_prefills_saved_custom_values(event):
    settings = make_exhibitor_settings(event)
    stored = settings.request_field_settings
    stored["name"]["label"] = "University name"
    stored["name"]["help_text"] = "Use the official name."
    settings.save(update_fields=["request_field_settings"])

    view = ExhibitionDefaultFieldEditView()
    view.request = _default_field_request(event, method="get")
    view.kwargs = {"key": "name"}

    form = view.get_form()

    assert form.initial["label"] == "University name"
    assert form.initial["help_text"] == "Use the official name."

    view.request = _default_field_request(
        event,
        data={"label": form.initial["label"], "help_text": form.initial["help_text"]},
    )
    response = view.post(view.request, key="name")
    assert response.status_code == 302

    settings.refresh_from_db()
    normalized = settings.normalized_request_field_settings
    assert normalized["name"]["custom_label"] == "University name"
    assert normalized["name"]["custom_help_text"] == "Use the official name."


@pytest.mark.django_db
def test_default_field_reset_restores_builtin_label(event):
    settings = make_exhibitor_settings(event)
    stored = settings.request_field_settings
    stored["name"]["label"] = "University name"
    settings.save(update_fields=["request_field_settings"])

    view = ExhibitionDefaultFieldResetView()
    view.request = _default_field_request(event)
    view.kwargs = {"key": "name"}
    view.post(view.request, key="name")

    settings.refresh_from_db()
    normalized = settings.normalized_request_field_settings
    assert normalized["name"]["custom_label"] is None
    assert str(normalized["name"]["label"]) == "Organization name"


@pytest.mark.django_db
def test_saving_settings_does_not_freeze_default_labels_as_overrides(event):
    settings = make_exhibitor_settings(event)
    view = ExhibitionQuestionListView()
    view.request = _default_field_request(event, data={"url_active": "on"})
    view.post(view.request)

    settings.refresh_from_db()
    assert settings.request_field_settings["url"]["label"] is None
    assert settings.normalized_request_field_settings["url"]["custom_label"] is None


@pytest.mark.django_db
def test_sponsor_form_hides_exhibitor_fields(event):
    form = ExhibitorInfoForm(event=event, organization_type="sponsor")
    assert "sponsor_group" in form.fields
    assert "is_exhibitor" in form.fields
    for name in ("booth_number", "booth_name", "lead_scanning_enabled", "is_sponsor"):
        assert name not in form.fields


@pytest.mark.django_db
def test_new_sponsor_form_does_not_preselect_exhibitor(event):
    form = ExhibitorInfoForm(event=event, organization_type="sponsor")

    assert form["is_exhibitor"].value() is False


@pytest.mark.django_db
def test_exhibitor_form_hides_sponsor_fields(event):
    form = ExhibitorInfoForm(event=event, organization_type="exhibitor")
    assert "booth_number" in form.fields
    assert "is_sponsor" in form.fields
    for name in ("sponsor_group", "is_exhibitor"):
        assert name not in form.fields


@pytest.mark.django_db
def test_scoped_forms_set_type_flags(event, image_uploads):
    sponsor_form = ExhibitorInfoForm(
        data={"name_0": "Acme Sponsor"}, files=image_uploads(), event=event, organization_type="sponsor"
    )
    assert sponsor_form.is_valid(), sponsor_form.errors
    sponsor = sponsor_form.save(commit=False)
    sponsor.event = event
    sponsor.save()
    assert sponsor.is_sponsor is True
    assert sponsor.is_exhibitor is False

    exhibitor_form = ExhibitorInfoForm(
        data={"name_0": "Acme Exhibitor", "exhibitor_group": "paid"},
        files=image_uploads(),
        event=event,
        organization_type="exhibitor",
    )
    assert exhibitor_form.is_valid(), exhibitor_form.errors
    exhibitor = exhibitor_form.save(commit=False)
    exhibitor.event = event
    exhibitor.save()
    assert exhibitor.is_sponsor is False
    assert exhibitor.is_exhibitor is True


LONG_ORGANIZATION_NAME = "Indic Mediawiki Developers User Group(IMDUG) - affiliated with Wikimedia Foundation."


@pytest.mark.django_db
@pytest.mark.parametrize("organization_type", ["exhibitor", "sponsor"])
def test_long_organization_name_can_be_created_with_images(event, image_uploads, organization_type):
    form = ExhibitorInfoForm(
        data={"name_0": LONG_ORGANIZATION_NAME, "exhibitor_group": "paid"},
        files=image_uploads(),
        event=event,
        organization_type=organization_type,
    )
    assert form.is_valid(), form.errors
    organization = form.save(commit=False)
    organization.event = event
    organization.save()

    for image in (organization.logo, organization.banner):
        assert len(image.name) <= ExhibitorInfo._meta.get_field("logo").max_length
        assert "/indic-mediawiki-developers-user-groupimd/" in image.name


@pytest.mark.parametrize(
    ("name", "folder"),
    [
        ("Acme Corp", "acme-corp"),
        ("../../etc", "etc"),
        ("Café Zürich", "café-zürich"),
        ("???", "organization"),
    ],
)
def test_organization_folder_name_is_short_and_path_safe(name, folder):
    assert organization_folder_name(ExhibitorInfo(name=name)) == folder
    assert len(organization_folder_name(ExhibitorInfo(name=LONG_ORGANIZATION_NAME))) <= 40


@pytest.mark.django_db
def test_organization_lists_filter_by_type_and_show_both(event):
    sponsor = ExhibitorInfo.objects.create(event=event, name="S", is_sponsor=True, is_exhibitor=False)
    exhibitor = ExhibitorInfo.objects.create(event=event, name="E", is_sponsor=False, is_exhibitor=True)
    both = ExhibitorInfo.objects.create(event=event, name="B", is_sponsor=True, is_exhibitor=True)

    factory = RequestFactory()

    def ids_for(organization_type):
        view = ExhibitorListView(organization_type=organization_type)
        request = factory.get("/")
        request.event = event
        view.request = request
        return set(view.get_queryset().values_list("id", flat=True))

    assert ids_for("sponsor") == {sponsor.id, both.id}
    assert ids_for("exhibitor") == {exhibitor.id, both.id}


@pytest.mark.django_db
def test_new_settings_share_attendee_name_and_email_by_default(event):
    settings = make_exhibitor_settings(event)

    assert settings.is_field_allowed("attendee_name")
    assert settings.is_field_allowed("attendee_email")
    assert not settings.is_field_allowed("system_company")


@pytest.mark.django_db
def test_data_access_fields_reflect_required_ticket_configuration(event):
    settings = make_exhibitor_settings(event)
    event.settings.set("attendee_company_asked", True)
    event.settings.set("attendee_company_required", True)
    event.settings.set("attendee_job_title_asked", True)
    event.settings.set("attendee_job_title_required", False)

    with scopes_disabled():
        required_question = Question.objects.create(
            event=event, question="Job role", type="S", required=True, active=True, position=0
        )
        Question.objects.create(
            event=event, question="Dietary needs", type="S", required=False, active=True, position=1
        )

        view = SettingsView()
        view.request = RequestFactory().get("/")
        view.request.event = event
        values = [field["value"] for field in view.get_data_access_fields(settings)]

    assert values[:2] == ["attendee_name", "attendee_email"]
    assert "system_company" in values
    assert "system_job_title" not in values
    assert f"question_{required_question.pk}" in values
    assert len(values) == 4


@pytest.mark.django_db
def test_lead_data_only_includes_allowed_fields(event):
    settings = make_exhibitor_settings(event)
    settings.allowed_fields = ["attendee_name", "system_company"]
    settings.save()

    order_position = SimpleNamespace(
        attendee_name="Alice",
        attendee_email="alice@example.com",
        company="Acme",
        job_title="Engineer",
        street="Main St",
        zipcode="12345",
        city="Springfield",
        country="US",
        answers=SimpleNamespace(all=lambda: []),
        order=SimpleNamespace(event=event),
    )

    with scopes_disabled():
        data = LeadCreateView().get_allowed_attendee_data(order_position, settings, None)

    assert data["name"] == "Alice"
    assert data["company"] == "Acme"
    assert "email" not in data
    assert "job_title" not in data
    assert "address" not in data


@pytest.mark.django_db
def test_device_defaults_form_saves_the_count(event):
    settings = make_exhibitor_settings(event)
    form = ExhibitorDeviceDefaultsForm(data={"device_default_count": 3}, instance=settings)

    assert form.is_valid(), form.errors
    form.save()
    settings.refresh_from_db()
    assert settings.device_default_count == 3


@pytest.mark.django_db
def test_device_defaults_form_caps_the_count_like_manual_provisioning(event):
    settings = make_exhibitor_settings(event)
    form = ExhibitorDeviceDefaultsForm(data={"device_default_count": 51}, instance=settings)

    assert not form.is_valid()
    assert "device_default_count" in form.errors
    assert ExhibitorDeviceDefaultsForm(data={"device_default_count": 50}, instance=settings).is_valid()


@pytest.mark.django_db
def test_device_defaults_form_rejects_a_negative_count(event):
    settings = make_exhibitor_settings(event)
    form = ExhibitorDeviceDefaultsForm(data={"device_default_count": -1}, instance=settings)

    assert not form.is_valid()
    assert "device_default_count" in form.errors


def _settings_post(event, data):
    request = RequestFactory().post("/", data=data)
    request.event = event
    request.user = None
    request.session = {}
    request._messages = FallbackStorage(request)
    view = SettingsView()
    view.request = request
    view.kwargs = {}
    return view.post(request)


@pytest.mark.django_db
def test_lead_settings_save_on_their_own_tab(event):
    settings = make_exhibitor_settings(event)

    with scopes_disabled():
        response = _settings_post(event, {"action": "save_lead_settings", "device_default_count": "4"})
        settings.refresh_from_db()

    assert response.status_code == 302
    assert response.url.endswith("/settings/leads")
    assert settings.device_default_count == 4


@pytest.mark.django_db
def test_invalid_lead_settings_render_the_form_instead_of_crashing(event):
    make_exhibitor_settings(event)

    with scopes_disabled():
        response = _settings_post(event, {"action": "save_lead_settings", "device_default_count": "-1"})

    assert response.status_code == 200
    assert "device_default_count" in response.context_data["device_defaults_form"].errors


@pytest.mark.django_db
def test_invalid_voucher_settings_render_the_form_instead_of_crashing(event):
    settings = make_exhibitor_settings(event)

    with scopes_disabled():
        response = _settings_post(
            event, {"action": "save_voucher_settings", "paid_voucher_default_count": "3000000000"}
        )
        settings.refresh_from_db()

    assert response.status_code == 200
    assert "paid_voucher_default_count" in response.context_data["voucher_defaults_form"].errors
    assert settings.paid_voucher_default_count != 3000000000


@pytest.mark.django_db
def test_invalid_call_settings_render_the_form_instead_of_crashing(event):
    settings = make_exhibitor_settings(event)

    with scopes_disabled():
        response = _settings_post(event, {"action": "save_call_settings", "call_deadline": "2026-99-99T10:00"})
        settings.refresh_from_db()

    assert response.status_code == 200
    assert "call_deadline" in response.context_data["call_settings_form"].errors
    assert settings.call_deadline is None


@pytest.mark.django_db
def test_saving_exhibitor_settings_does_not_touch_the_device_count(event):
    settings = make_exhibitor_settings(event)
    settings.device_default_count = 7
    settings.save()

    with scopes_disabled():
        _settings_post(
            event,
            {"action": "save_exhibitor_settings", "exhibitors_access_voucher": ["attendee_name"]},
        )
        settings.refresh_from_db()

    assert settings.allowed_fields == ["attendee_name"]
    assert settings.device_default_count == 7


@pytest.mark.django_db
def test_sponsor_only_organizations_cannot_open_the_devices_page(event):
    from django.http import Http404

    from exhibition.views import ExhibitorDeviceManageView

    with scopes_disabled():
        sponsor = ExhibitorInfo.objects.create(event=event, name="Gold", is_exhibitor=False, is_sponsor=True)
        request = RequestFactory().get("/")
        request.event = event
        view = ExhibitorDeviceManageView()
        view.request = request
        view.kwargs = {"pk": sponsor.pk}

        with pytest.raises(Http404):
            view.get_object()


@pytest.mark.django_db
def test_locked_images_stay_on_the_form_even_when_stored_as_inactive(event):
    exhibitor_settings = ExhibitorSettings.objects.create(
        event=event,
        request_field_settings={
            "logo": {"active": False, "required": False},
            "banner": {"active": False, "required": False},
        },
    )

    normalized = exhibitor_settings.normalized_request_field_settings

    for key in ("logo", "banner"):
        assert normalized[key]["active"] is True
    assert normalized["logo"]["required"] is True
    assert normalized["banner"]["required"] is False


@pytest.mark.django_db
def test_exhibitor_form_requires_a_logo_but_not_a_banner(event):
    form = ExhibitorInfoForm(data={"name_0": "Acme"}, files={}, event=event, organization_type="exhibitor")

    assert not form.is_valid()
    assert "logo" in form.errors
    assert "banner" not in form.errors


@pytest.mark.django_db
def test_exhibitor_form_rejects_images_over_the_upload_limit(event, image_uploads, settings):
    settings.MAX_SIZE_CONFIG = {**settings.MAX_SIZE_CONFIG, SizeKey.UPLOAD_SIZE_IMAGE: 10}
    form = ExhibitorInfoForm(data={"name_0": "Acme"}, files=image_uploads(), event=event, organization_type="exhibitor")

    assert not form.is_valid()
    assert "The upload limit is" in str(form.errors["logo"])
    assert "The upload limit is" in str(form.errors["banner"])


@pytest.mark.django_db
def test_exhibitor_and_sponsor_forms_render_description_tiptap(event):
    for org_type in ("exhibitor", "sponsor"):
        form = ExhibitorInfoForm(event=event, organization_type=org_type)
        assert isinstance(form.fields["description"].widget, I18nRichTextWidget)
        rendered = str(form["description"])
        assert 'data-tiptap-profile="richtext"' in rendered
        assert "tiptap-wrapper" in rendered


@pytest.mark.django_db
def test_exhibitor_and_sponsor_forms_save_rich_text_description(event, image_uploads):
    for org_type in ("exhibitor", "sponsor"):
        form = ExhibitorInfoForm(
            data={
                "name_0": f"Acme {org_type.title()}",
                "description_0": "<p>Formatted <strong>rich description</strong></p>",
                "exhibitor_group": "non_paid",
            },
            files=image_uploads(),
            event=event,
            organization_type=org_type,
        )
        assert form.is_valid(), form.errors
        org = form.save(commit=False)
        org.event = event
        org.save()
        assert str(org.description) == "<p>Formatted <strong>rich description</strong></p>"


@pytest.mark.django_db
def test_public_request_form_renders_description_tiptap(client, event, settings):
    settings.DEBUG = True
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save(update_fields=["plugins"])
        ex_settings = make_exhibitor_settings(event)
        ex_settings.call_enabled = True
        ex_settings.call_private = False
        ex_settings.save()

        user = User.objects.create_user("attendee@dummy.dummy", "dummy")
    client.force_login(user)

    form = ExhibitionRequestForm(event=event)
    assert isinstance(form.fields["description"].widget, RichTextWidget)

    url = reverse(
        "plugins:exhibition:request.add",
        kwargs={
            "organizer": event.organizer.slug,
            "event": event.slug,
        },
    )
    response = client.get(url)
    assert response.status_code == 200
    content = response.content.decode()
    assert 'name="description"' in content
    assert 'data-tiptap-profile="richtext"' in content
    assert "common/js/tiptapLoader.js" in content


@pytest.mark.django_db
def test_public_request_form_saves_rich_text_description(event, image_uploads):
    with scopes_disabled():
        make_exhibitor_settings(event)
        user = User.objects.create_user("req_author@dummy.dummy", "dummy")
        req = ExhibitionRequest.objects.create(event=event, user=user, name="Initial Name")

    form = ExhibitionRequestForm(
        data={
            "name": "Alpha Corp",
            "description": "<p>Custom <em>rich</em> description</p>",
            "content_locale": "en",
        },
        files=image_uploads(),
        instance=req,
        event=event,
    )
    assert form.is_valid(), form.errors
    form.save()
    req.refresh_from_db()
    assert str(req.description) == "<p>Custom <em>rich</em> description</p>"


@pytest.mark.django_db
def test_request_detail_renders_description_rich_text(client, event, settings):
    from i18nfield.strings import LazyI18nString

    settings.DEBUG = True
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save(update_fields=["plugins"])
        make_exhibitor_settings(event)

        user = User.objects.create_superuser("admin_review@dummy.dummy", "dummy")
        team = Team.objects.create(
            organizer=event.organizer,
            all_events=True,
            can_change_event_settings=True,
            can_change_exhibition_proposals=True,
        )
        team.members.add(user)
        req = ExhibitionRequest.objects.create(
            event=event,
            user=user,
            name="Alpha Corp",
            description=LazyI18nString({"en": "<p>Formatted <strong>description</strong></p>"}),
        )
    client.force_login(user)

    url = reverse(
        "plugins:exhibition:request.detail",
        kwargs={
            "organizer": event.organizer.slug,
            "event": event.slug,
            "code": req.code,
        },
    )
    response = client.get(url)
    assert response.status_code == 200
    content = response.content.decode()
    assert "<strong>description</strong>" in content
    assert "&lt;strong&gt;" not in content


@pytest.mark.django_db
def test_request_detail_preserves_plain_text_newlines(client, event, settings):
    from i18nfield.strings import LazyI18nString

    settings.DEBUG = True
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save(update_fields=["plugins"])
        make_exhibitor_settings(event)

        user = User.objects.create_superuser("admin_review_plain@dummy.dummy", "dummy")
        team = Team.objects.create(
            organizer=event.organizer,
            all_events=True,
            can_change_event_settings=True,
            can_change_exhibition_proposals=True,
        )
        team.members.add(user)
        # Legacy plain-text description saved before rich text editor introduction
        req = ExhibitionRequest.objects.create(
            event=event,
            user=user,
            name="Legacy Corp",
            description=LazyI18nString(
                {
                    "en": "First line of plain description\nSecond line of plain description\n\nThird paragraph",
                }
            ),
        )
    client.force_login(user)

    url = reverse(
        "plugins:exhibition:request.detail",
        kwargs={
            "organizer": event.organizer.slug,
            "event": event.slug,
            "code": req.code,
        },
    )
    response = client.get(url)
    assert response.status_code == 200
    content = response.content.decode()
    assert "First line of plain description<br>" in content
    assert "Second line of plain description" in content
    assert "<p>Third paragraph</p>" in content


@pytest.mark.django_db
def test_sidebar_highlights_exhibition_requests_on_the_request_pages(client, event, settings):
    login_settings_user(client, event, settings)
    with scopes_disabled():
        exhibition_request = ExhibitionRequest.objects.create(
            event=event, user=User.objects.get(email="admin@dummy.dummy"), name="Alpha Corp"
        )
    kwargs = {"organizer": event.organizer.slug, "event": event.slug}
    list_url = reverse("plugins:exhibition:request.list", kwargs=kwargs)
    detail_url = reverse("plugins:exhibition:request.detail", kwargs={**kwargs, "code": exhibition_request.code})

    for url in (list_url, detail_url):
        response = client.get(url)
        assert response.status_code == 200
        assert f'href="{list_url}" class="active"' in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("url_name", ["call.fields.edit", "call.fields.reset"])
def test_sidebar_highlights_exhibitor_form_on_the_built_in_field_pages(client, event, settings, url_name):
    login_settings_user(client, event, settings)
    kwargs = {"organizer": event.organizer.slug, "event": event.slug}

    response = client.get(reverse(f"plugins:exhibition:{url_name}", kwargs={**kwargs, "key": "description"}))

    assert response.status_code == 200
    questions_url = reverse("plugins:exhibition:call.questions", kwargs=kwargs)
    assert f'href="{questions_url}" class="active"' in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("page", "flags", "query", "highlighted"),
    [
        ("vouchers", {"is_exhibitor": True}, "", "exhibitors"),
        ("vouchers", {"is_exhibitor": False, "is_sponsor": True}, "", "sponsors"),
        ("vouchers", {"is_exhibitor": True, "is_sponsor": True}, "?type=sponsor", "sponsors"),
        ("devices", {"is_exhibitor": True}, "", "exhibitors"),
        ("devices", {"is_exhibitor": True, "is_sponsor": True}, "?type=sponsor", "sponsors"),
    ],
)
def test_sidebar_highlights_the_list_on_the_organization_pages(
    client, event, settings, page, flags, query, highlighted
):
    login_settings_user(client, event, settings)
    with scopes_disabled():
        organization = ExhibitorInfo.objects.create(event=event, name="Acme", **flags)
    kwargs = {"organizer": event.organizer.slug, "event": event.slug}

    response = client.get(reverse(f"plugins:exhibition:{page}", kwargs={**kwargs, "pk": organization.pk}) + query)

    assert response.status_code == 200
    content = response.content.decode()
    for name in ("exhibitors", "sponsors"):
        list_url = reverse(f"plugins:exhibition:{name}", kwargs=kwargs)
        assert (f'href="{list_url}" class="active"' in content) == (name == highlighted)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("action_url", "data", "highlighted"),
    [
        ("exhibitors.publish", {"action": "publish_all"}, "exhibitors"),
        ("sponsors.publish", {"action": "publish_all"}, "sponsors"),
        ("exhibitors.send_vouchers", {"selected": "{pk}"}, "exhibitors"),
        ("sponsors.send_vouchers", {"selected": "{pk}"}, "sponsors"),
    ],
)
def test_sidebar_highlights_the_list_on_its_confirmation_pages(client, event, settings, action_url, data, highlighted):
    login_settings_user(client, event, settings)
    with scopes_disabled():
        organization = ExhibitorInfo.objects.create(event=event, name="Acme", is_exhibitor=True, is_sponsor=True)
    kwargs = {"organizer": event.organizer.slug, "event": event.slug}

    response = client.post(
        reverse(f"plugins:exhibition:{action_url}", kwargs=kwargs),
        {key: value.format(pk=organization.pk) for key, value in data.items()},
    )

    assert response.status_code == 200
    content = response.content.decode()
    for name in ("exhibitors", "sponsors"):
        list_url = reverse(f"plugins:exhibition:{name}", kwargs=kwargs)
        assert (f'href="{list_url}" class="active"' in content) == (name == highlighted)


@pytest.mark.django_db
def test_sidebar_highlights_orders_on_the_new_order_page(client, event, settings):
    login_settings_user(client, event, settings)
    kwargs = {"organizer": event.organizer.slug, "event": event.slug}

    response = client.get(reverse("plugins:exhibition:orders.add", kwargs=kwargs))

    assert response.status_code == 200
    content = response.content.decode()
    for name in ("orders", "exhibitors", "sponsors"):
        url = reverse(f"plugins:exhibition:{name}", kwargs=kwargs)
        assert (f'href="{url}" class="active"' in content) == (name == "orders")
