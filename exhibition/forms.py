import json
import logging
from collections import Counter
from html import unescape
from io import BytesIO
from pathlib import Path

import dateutil.parser
from django import forms
from django.conf import settings as django_settings
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile, UploadedFile
from django.core.validators import FileExtensionValidator
from django.db import transaction
from django.db.models import Exists, Max, OuterRef
from django.forms import inlineformset_factory
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import strip_tags
from django.utils.translation import gettext_lazy as _
from django_countries.fields import CountryField
from django_scopes import scope
from eventyay.base.forms import I18nFormSet, I18nModelForm, SettingsForm
from eventyay.base.forms.questions import WrappedPhoneNumberPrefixWidget
from eventyay.base.forms.widgets import (
    DatePickerWidget,
    SplitDateTimePickerWidget,
    TimePickerWidget,
)
from eventyay.base.models import Submission, SubmissionStates
from eventyay.base.templatetags.money import money_filter
from eventyay.base.templatetags.rich_text import compile_email_body
from eventyay.cfp.forms.auth import RecoverForm
from eventyay.common.forms.fields import I18nEmailBodyFormField
from eventyay.common.forms.mixins import (
    EventLocalizedModelChoiceField,
    EventLocalizedModelMultipleChoiceField,
)
from eventyay.common.forms.widgets import (
    EmailEditorWidget,
    HtmlDateTimeInput,
    I18nEmailEditorWidget,
    I18nRichTextWidget,
    RichTextWidget,
)
from eventyay.common.image import validate_image
from eventyay.common.templatetags.filesize import filesize
from eventyay.common.urls import normalize_url_scheme
from eventyay.common.utils.language import localize_event_text
from eventyay.consts import SizeKey
from eventyay.control.forms import CachedFileField, ExtFileField, SplitDateTimeField
from eventyay.helpers.countries import CachedCountries
from eventyay.helpers.i18n import get_format_without_seconds, is_rtl
from eventyay.helpers.image_optimize import optimize_question_image, optimize_uploaded_image
from eventyay.helpers.money import change_decimal_field
from i18nfield.forms import I18nFormField, I18nTextInput
from i18nfield.strings import LazyI18nString
from phonenumber_field.formfields import PhoneNumberField
from PIL import Image, ImageOps

from . import mail as mail_helpers
from .models import (
    DEPENDENCY_PARENT_VARIANTS,
    EXHIBITION_SALES_CHANNELS,
    LAYOUT_IMAGE_EXTENSIONS,
    ORDER_DEFAULT_FIELD_KEYS,
    QUESTION_OPTION_VARIANTS,
    REQUEST_DEFAULT_FIELD_KEYS,
    REQUEST_FORMSET_FIELD_KEYS,
    ExhibitionAnswer,
    ExhibitionCustomEmailTemplate,
    ExhibitionEmailQueue,
    ExhibitionOrderAnswer,
    ExhibitionOrderQuestion,
    ExhibitionOrderQuestionOption,
    ExhibitionProduct,
    ExhibitionProductAddOn,
    ExhibitionProductCategory,
    ExhibitionProductPurpose,
    ExhibitionProductVariation,
    ExhibitionQuestion,
    ExhibitionQuestionOption,
    ExhibitionQuestionVariant,
    ExhibitionQuota,
    ExhibitionRequest,
    ExhibitionRequestExtraLink,
    ExhibitionRequestSocialLink,
    ExhibitionRequestState,
    ExhibitionWaitingListEntry,
    ExhibitorExtraLink,
    ExhibitorGroup,
    ExhibitorInfo,
    ExhibitorSettings,
    ExhibitorSocialLink,
    SponsorGroup,
    get_exhibition_currency,
    get_next_sponsor_group_level,
    order_questions_for,
    order_size_error,
)
from .orders import usable_payment_providers
from .social_links import (
    SOCIAL_LINK_CHOICES,
    SOCIAL_LINK_SPECS,
    build_social_link_url,
    get_social_link_value,
)
from .utils import delete_product_picture, localized_value_for, merge_localized_value, pool_tag_choices

logger = logging.getLogger(__name__)


def flag_oversized_upload(form, field_name, submitted):
    """Reject an upload past the limit the field advertises, which ImageField itself does not check."""
    if not isinstance(submitted, UploadedFile):
        return False
    key = SizeKey.UPLOAD_SIZE_PDF if field_name == "slides" else SizeKey.UPLOAD_SIZE_IMAGE
    max_size = django_settings.MAX_SIZE_CONFIG[key]
    if submitted.size <= max_size:
        return False
    form.add_error(field_name, _("The upload limit is {size}.").format(size=filesize(max_size)))
    return True


EXHIBITION_IMAGE_CONTENT_TYPES = ("image/png", "image/jpeg", "image/webp")

BANNER_DISPLAY_HELP_TEXT = _(
    "Shown as the banner on the public exhibitor page. Without one, the logo stands in. "
    "A banner is shown in full on a plain background if it is not 3:1. List cards crop it to fill."
)

EXHIBITION_IMAGE_SETTING_KEYS = {
    "logo": "organizer_logo_image",
    "banner": "organizer_header_image",
    "layout_image": "organizer_header_image",
}


def mpo_primary_image(upload):
    """Return the first picture of an MPO upload as a still PNG upload, so core encodes it like any photo."""
    upload.seek(0)
    with Image.open(upload) as mpo:
        mpo.seek(0)
        if Image.MAX_IMAGE_PIXELS is not None and mpo.width * mpo.height > Image.MAX_IMAGE_PIXELS:
            raise ValueError("MPO frame exceeds the maximum pixel count")
        photo = ImageOps.exif_transpose(mpo)
    buffer = BytesIO()
    photo.save(buffer, format="PNG", compress_level=1)
    return SimpleUploadedFile(f"{Path(upload.name).stem}.png", buffer.getvalue(), content_type="image/png")


class ExhibitionImageUploadMixin:
    """Store new image uploads as WebP, through the same pipeline core uses for event images."""

    def set_image_accept_attrs(self):
        for field_name in EXHIBITION_IMAGE_SETTING_KEYS:
            if field_name in self.fields:
                self.fields[field_name].widget.attrs["accept"] = ",".join(EXHIBITION_IMAGE_CONTENT_TYPES)

    def clean_logo(self):
        return self.convert_image_upload("logo")

    def clean_banner(self):
        return self.convert_image_upload("banner")

    def convert_image_upload(self, field_name):
        upload = self.cleaned_data.get(field_name)
        if not isinstance(upload, UploadedFile):
            return upload
        if upload.size > django_settings.MAX_SIZE_CONFIG[SizeKey.UPLOAD_SIZE_IMAGE]:
            return upload
        image = upload.image
        is_mpo = image.format == "MPO"
        if not is_mpo and Image.MIME.get(image.format) not in EXHIBITION_IMAGE_CONTENT_TYPES:
            raise ValidationError(_("Upload a PNG, JPG or WebP image."))
        if not is_mpo and getattr(image, "is_animated", False):
            raise ValidationError(_("Animated images are not supported. Please upload a still image."))
        try:
            if is_mpo:
                upload = mpo_primary_image(upload)
            result = optimize_uploaded_image(upload, EXHIBITION_IMAGE_SETTING_KEYS[field_name])
        except (OSError, ValueError) as exc:
            logger.exception("Failed to convert %s upload %s to WebP", field_name, upload.name)
            raise ValidationError(_("This image could not be processed. Please upload a different file.")) from exc
        return SimpleUploadedFile(
            f"{Path(upload.name).stem}.{result.optimized_ext}",
            result.optimized.read(),
            content_type=f"image/{result.optimized_ext}",
        )


def profile_help_text(field, setting):
    """An organizer's own help text replaces the field's; the default one follows it."""
    if setting.get("custom_help_text"):
        return setting["custom_help_text"]
    return " ".join(str(text) for text in (field.help_text, setting.get("help_text")) if text)


def get_tz_help(event):
    return _("Times are in the event timezone: %(tz)s.") % {"tz": event.timezone}


def delete_exhibition_answer(answer):
    """Delete an answer and the file it holds; Django leaves the file behind on its own."""
    if answer.file:
        answer.file.delete(save=False)
    answer.delete()


class ExhibitionQuestionDependencyMixin:
    """Conditional visibility for custom fields that depend on another field's answer.

    The rendered widgets carry the same ``data-question-dependency`` attributes the
    presale bundle already understands, so the show/hide behaviour is handled by
    eventyay's own ``questions.js``. This mixin owns the server side of it: a hidden
    field never blocks the form and its answer is never stored.
    """

    def apply_question_dependency(self, field, question):
        """Tag the widget so the presale bundle can show and hide it as the parent changes."""
        if not question.dependency_question_id:
            return
        field.widget.attrs["data-question-dependency"] = question.dependency_question_id
        field.widget.attrs["data-question-dependency-values"] = json.dumps(question.dependency_values)

    def question_fields(self):
        for name, field in self.fields.items():
            if name.startswith("question_") and getattr(field, "question", None) is not None:
                yield name, field

    def question_is_visible(self, question, cleaned_data, seen=None):
        """True when every dependency up the chain is satisfied by the submitted answers."""
        if not question.dependency_question_id:
            return True
        seen = seen or set()
        if question.pk in seen:
            return False
        seen.add(question.pk)

        parent_name = f"question_{question.dependency_question_id}"
        parent_field = self.fields.get(parent_name)
        if parent_field is None or getattr(parent_field, "question", None) is None:
            # The parent was deleted or deactivated, so the condition can never be met.
            return False
        if not self.question_is_visible(parent_field.question, cleaned_data, seen):
            return False
        return self.dependency_matches(cleaned_data.get(parent_name), question.dependency_values)

    @staticmethod
    def dependency_matches(parent_value, dependency_values):
        if parent_value is None or parent_value == "":
            return False
        if isinstance(parent_value, bool):
            return ("True" in dependency_values) if parent_value else ("False" in dependency_values)
        if hasattr(parent_value, "pk"):
            return str(parent_value.pk) in dependency_values
        if not isinstance(parent_value, str) and hasattr(parent_value, "__iter__"):
            return any(str(getattr(item, "pk", item)) in dependency_values for item in parent_value)
        return str(parent_value) in dependency_values

    def dependency_is_resolvable(self, question, seen=None):
        """True when every field up the dependency chain is on this form to answer."""
        if not question.dependency_question_id:
            return True
        seen = seen or set()
        if question.pk in seen:
            return False
        seen.add(question.pk)
        parent_field = self.fields.get(f"question_{question.dependency_question_id}")
        parent = getattr(parent_field, "question", None)
        if parent is None:
            return False
        return self.dependency_is_resolvable(parent, seen)

    @property
    def hidden_question_fields(self):
        return getattr(self, "_hidden_question_fields", set())

    @property
    def stale_question_fields(self):
        """Hidden fields whose condition the visitor could act on, so their answers no longer apply."""
        return getattr(self, "_stale_question_fields", set())

    def clean(self):
        """Drop whatever a hidden field contributed: its value and any error it raised."""
        cleaned_data = super().clean()
        hidden = set()
        stale = set()
        for name, field in self.question_fields():
            if self.question_is_visible(field.question, cleaned_data):
                continue
            hidden.add(name)
            if self.dependency_is_resolvable(field.question):
                stale.add(name)
            self.errors.pop(name, None)
            cleaned_data[name] = None
        self._hidden_question_fields = hidden
        self._stale_question_fields = stale
        return cleaned_data


class ExhibitionQuestionFieldsMixin(ExhibitionQuestionDependencyMixin):
    def inject_exhibition_questions(self, *, event, exhibition_request=None, readonly=False):
        answers_by_question = {}
        if exhibition_request and exhibition_request.pk:
            for answer in exhibition_request.answers.prefetch_related("options"):
                answers_by_question[answer.question_id] = answer

        questions = (
            ExhibitionQuestion.objects.filter(event=event, active=True)
            .prefetch_related("options")
            .order_by("position", "pk")
        )
        for question in questions:
            answer = answers_by_question.get(question.pk)
            field = self.get_exhibition_question_field(
                question=question,
                answer=answer,
                readonly=readonly,
            )
            field.question = question
            field.answer = answer
            self.apply_question_dependency(field, question)
            self.fields[f"question_{question.pk}"] = field

    def get_exhibition_question_field(self, *, question, answer, readonly):
        label = localize_event_text(question.question)
        help_text = localize_event_text(question.help_text) or ""
        initial = answer.answer if answer else ""

        if question.variant == ExhibitionQuestionVariant.BOOLEAN:
            return forms.BooleanField(
                disabled=readonly,
                help_text=help_text,
                initial=initial == "True",
                label=label,
                required=question.required,
            )
        if question.variant == ExhibitionQuestionVariant.TEXT:
            return forms.CharField(
                disabled=readonly,
                help_text=help_text,
                initial=initial,
                label=label,
                required=question.required,
                widget=forms.Textarea(attrs={"rows": 4}),
            )
        if question.variant == ExhibitionQuestionVariant.URL:
            return forms.URLField(
                disabled=readonly,
                help_text=help_text,
                initial=initial,
                label=label,
                required=question.required,
            )

        choices = question.options.all()
        if question.variant == ExhibitionQuestionVariant.CHOICES:
            return EventLocalizedModelChoiceField(
                disabled=readonly,
                empty_label=None if question.required else _("— No selection —"),
                help_text=help_text,
                initial=answer.options.first() if answer else None,
                label=label,
                queryset=choices,
                required=question.required,
                widget=forms.RadioSelect,
            )
        if question.variant == ExhibitionQuestionVariant.SELECT:
            return EventLocalizedModelChoiceField(
                disabled=readonly,
                empty_label=None if question.required else _("— No selection —"),
                help_text=help_text,
                initial=answer.options.first() if answer else None,
                label=label,
                queryset=choices,
                required=question.required,
            )
        if question.variant == ExhibitionQuestionVariant.MULTIPLE:
            return EventLocalizedModelMultipleChoiceField(
                disabled=readonly,
                help_text=help_text,
                initial=list(answer.options.all()) if answer else [],
                label=label,
                queryset=choices,
                required=question.required,
                widget=forms.CheckboxSelectMultiple,
            )

        return forms.CharField(
            disabled=readonly,
            help_text=help_text,
            initial=initial,
            label=label,
            required=question.required,
        )

    def save_exhibition_questions(self, exhibition_request):
        for key, value in self.cleaned_data.items():
            if not key.startswith("question_"):
                continue
            if key in self.hidden_question_fields:
                # The field was not shown. Drop an answer the visitor themselves hid by
                # changing the parent, but keep one whose parent has since been
                # deactivated or deleted: they never got the chance to retract it.
                answer = self.fields[key].answer
                if answer and key in self.stale_question_fields:
                    delete_exhibition_answer(answer)
                continue
            field = self.fields[key]
            question = field.question
            answer = field.answer
            empty = value in ("", None, False) or (
                hasattr(value, "__len__") and not isinstance(value, str) and len(value) == 0
            )

            if empty:
                if answer:
                    delete_exhibition_answer(answer)
                continue

            if not answer:
                answer = ExhibitionAnswer(exhibition_request=exhibition_request, question=question)

            if isinstance(field, forms.ModelMultipleChoiceField):
                selected_options = list(value)
                answer.answer = ", ".join(str(option) for option in selected_options)
                answer.save()
                answer.options.set(selected_options)
            elif isinstance(field, forms.ModelChoiceField):
                answer.answer = str(value.answer) if value else ""
                answer.save()
                answer.options.set([value] if value else [])
            elif isinstance(field, forms.BooleanField):
                answer.answer = "True" if value else "False"
                answer.save()
                answer.options.clear()
            else:
                answer.answer = value
                answer.save()
                answer.options.clear()


class SearchableSelectWidget(forms.CheckboxSelectMultiple):
    """Multi-select shown as chips with a searchable dropdown of the remaining options."""

    template_name = "exhibitors/session_select.html"
    option_template_name = "exhibitors/session_select_option.html"
    placeholder = _("Nothing selected")
    search_placeholder = _("Search…")
    empty_text = _("Nothing matches your search.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.option_details = {}

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["placeholder"] = self.placeholder
        context["widget"]["search_placeholder"] = self.search_placeholder
        context["widget"]["empty_text"] = self.empty_text
        return context

    def create_option(self, *args, **kwargs):
        option = super().create_option(*args, **kwargs)
        option["detail"] = self.option_details.get(str(option["value"]), "")
        return option


class SessionSelectWidget(SearchableSelectWidget):
    placeholder = _("No sessions selected")
    search_placeholder = _("Search sessions…")
    empty_text = _("No sessions match your search.")


class SessionChoiceField(forms.ModelMultipleChoiceField):
    widget = SessionSelectWidget

    def label_from_instance(self, obj: Submission) -> str:
        speakers = obj.display_speaker_names
        if speakers:
            return f"{obj.title} — {speakers}"
        return str(obj.title)


class ExhibitorInfoForm(ExhibitionImageUploadMixin, ExhibitionQuestionFieldsMixin, I18nModelForm):
    sponsor_group = forms.ModelChoiceField(
        queryset=SponsorGroup.objects.none(),
        required=False,
        label=_("Sponsor group"),
        help_text=_(
            "Without a sponsor group, this sponsor will not appear in the sponsor section of the public website."
        ),
    )
    allow_voucher_access = forms.BooleanField(
        required=False,
        label=_("Can view voucher redemptions"),
        help_text=_(
            "Lets this exhibitor or sponsor retrieve the attendees who redeemed vouchers issued to them. "
            "Separate from lead scanning, which covers attendees scanned at the booth."
        ),
    )
    allow_lead_access = forms.BooleanField(
        required=False,
        label=_("Can view and export collected leads"),
        help_text=_(
            "Lets this exhibitor retrieve the full list of leads they have already scanned. "
            "Turn this off to let them keep scanning without seeing the collected attendee data."
        ),
    )
    lead_scanning_scope_by_device = forms.TypedChoiceField(
        label=_("Lead scanning behavior"),
        choices=(
            (
                False,
                _(
                    "Every attendee is one lead, even when scanned from multiple devices. "
                    "Notes and ratings are shared between devices."
                ),
            ),
            (
                True,
                _(
                    "Every attendee is a new lead when scanned from a new device. "
                    "Notes and ratings are specific to the device."
                ),
            ),
        ),
        coerce=lambda value: str(value) == "True",
        initial=False,
        required=False,
        widget=forms.RadioSelect,
    )
    comment = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 6}),
        required=False,
        label=_("Comment"),
        help_text=_(
            "The text entered in this field will not be visible to the user and is available for your convenience."
        ),
    )
    booth_number = forms.CharField(
        required=False,
        empty_value=None,
        label=_("Booth number"),
        help_text=_(
            "Assigned by the organizer when planning the floor, such as B12 or Hall 1-04. Leave empty until then."
        ),
    )
    exhibitor_group = forms.ChoiceField(
        choices=ExhibitorGroup.choices,
        required=False,
        label=_("Exhibitor group"),
        help_text=_(
            "Decides how many vouchers the exhibitor gets. While it is also a sponsor, its sponsor group's "
            "number applies instead."
        ),
        widget=forms.RadioSelect,
    )
    sessions = SessionChoiceField(
        queryset=Submission.objects.none(),
        required=False,
        label=_("Related sessions"),
        help_text=_(
            "Sessions to show on this organization's public page. "
            "Only sessions on the published schedule are shown there."
        ),
    )

    file_fields = ("slides", "logo", "banner")
    file_url_fields = {"slides": "slides_url"}

    class Meta:
        model = ExhibitorInfo
        localized_fields = "__all__"
        fields = [
            "name",
            "description",
            "url",
            "email",
            "contact_url",
            "video_url",
            "slides",
            "logo",
            "banner",
            "is_exhibitor",
            "is_sponsor",
            "sponsor_group",
            "exhibitor_group",
            "booth_number",
            "booth_name",
            "lead_scanning_enabled",
            "allow_voucher_access",
            "allow_lead_access",
            "lead_scanning_scope_by_device",
            "sessions",
            "published",
        ]
        labels = {
            "name": _("Organization name"),
            "description": _("Organization description"),
            "email": _("E-mail"),
            "contact_url": _("Contact page URL"),
            "video_url": _("Promotional video URL"),
            "slides": _("Promotional slides"),
            "logo": _("Logo"),
            "banner": _("Exhibition banner"),
            "url": _("Organization website"),
            "is_exhibitor": _("Mark this organization as an exhibitor"),
            "is_sponsor": _("Mark this organization as an event sponsor"),
            "booth_name": _("Preferred booth name"),
            "lead_scanning_enabled": _("Can scan attendee badges"),
            "published": _("Show on the public event website"),
        }
        help_texts = {
            "lead_scanning_enabled": _(
                "Lets this exhibitor sign in to the lead scanning app and scan attendees at their booth. "
                "Turn this off to block scanning entirely."
            ),
            "banner": BANNER_DISPLAY_HELP_TEXT,
        }

    PROFILE_SETTING_FIELD_MAP = {
        "name": ("name",),
        "description": ("description",),
        "email": ("email",),
        "url": ("url",),
        "contact_url": ("contact_url",),
        "video_url": ("video_url",),
        "slides": ("slides",),
        "logo": ("logo",),
        "banner": ("banner",),
        "booth_name": ("booth_name",),
    }
    PROFILE_FORMSET_KEYS = ("social_links", "extra_links")
    PROFILE_COMPOSITE_KEYS = ("slides", "logo", "banner")

    SPONSOR_ONLY_FIELDS = ("sponsor_group",)
    EXHIBITOR_ONLY_FIELDS = (
        "exhibitor_group",
        "booth_number",
        "booth_name",
        "lead_scanning_enabled",
        "allow_lead_access",
        "lead_scanning_scope_by_device",
    )

    def __init__(self, *args, **kwargs):
        self.organization_type = kwargs.pop("organization_type", None)
        event = kwargs.get("event")
        instance = kwargs.get("instance")
        self.event = event or getattr(instance, "event", None)
        with scope(event=self.event):
            super().__init__(*args, **kwargs)
        if self.organization_type == "sponsor":
            self._drop_fields(self.EXHIBITOR_ONLY_FIELDS + ("is_sponsor",))
            if not (self.instance and self.instance.pk):
                self.initial["is_exhibitor"] = False
        elif self.organization_type == "exhibitor":
            self._drop_fields(self.SPONSOR_ONLY_FIELDS + ("is_exhibitor",))
        if "sponsor_group" in self.fields:
            self.fields["sponsor_group"].queryset = SponsorGroup.objects.filter(event=self.event).order_by("pk")
            self.fields["sponsor_group"].empty_label = _("No sponsor group")
        if "exhibitor_group" in self.fields:
            if self.instance.pk and not self.instance.exhibitor_group:
                self.fields["exhibitor_group"].choices = [("", _("No group")), *ExhibitorGroup.choices]
            else:
                self.fields["exhibitor_group"]._required = True
        if self.event:
            with scope(event=self.event):
                self.fields["sessions"].queryset = (
                    Submission.objects.filter(
                        event=self.event,
                        state__in=SubmissionStates.accepted_states,
                    )
                    .prefetch_related("speakers")
                    .order_by("title")
                )
        else:
            self._drop_fields(("sessions",))
        self.set_image_accept_attrs()
        self.fields["slides"].widget.attrs.setdefault("accept", ".pdf,application/pdf")
        if self.instance and self.instance.pk:
            self.initial["lead_scanning_scope_by_device"] = self.instance.lead_scanning_scope_by_device
        if "description" in self.fields:
            self.fields["description"] = I18nFormField(
                label=self.fields["description"].label,
                required=False,
                widget=I18nRichTextWidget,
                widget_kwargs={"attrs": {"rows": 4}},
            )
            if self.event:
                self.fields["description"].widget.enabled_locales = self.event.settings.get("locales")
        self.profile_field_settings = {}
        self.ordered_profile_keys = []
        if self.event:
            settings = ExhibitorSettings.objects.get_or_create(event=self.event)[0]
            self.profile_field_settings = settings.normalized_request_field_settings
            self._apply_profile_field_settings()
            self.ordered_profile_keys = [
                key for key in settings.ordered_request_field_keys if self.profile_key_is_active(key)
            ]
            self._apply_profile_field_order()
        self._set_voucher_access_help_text()
        self.linked_request = self._resolve_linked_request()
        if self.event and self.linked_request:
            self.inject_exhibition_questions(event=self.event, exhibition_request=self.linked_request)

    def _resolve_linked_request(self):
        """The approved request this profile was created from, if any."""
        if not (self.instance and self.instance.pk):
            return None
        return self.instance.source_requests.order_by("pk").first()

    VOUCHER_ACCESS_HELP_TEXTS = {
        "exhibitor": _(
            "Lets this exhibitor retrieve the attendees who redeemed vouchers issued to them. "
            "Separate from lead scanning, which covers attendees scanned at the booth."
        ),
        "sponsor": _(
            "Lets this sponsor retrieve the attendees who redeemed vouchers issued to them. "
            "Separate from lead scanning, which covers attendees scanned at the booth."
        ),
        "both": _(
            "Lets this exhibitor and sponsor retrieve the attendees who redeemed vouchers issued to them. "
            "Separate from lead scanning, which covers attendees scanned at the booth."
        ),
        "unset": _(
            "Lets this exhibitor or sponsor retrieve the attendees who redeemed vouchers issued to them. "
            "Separate from lead scanning, which covers attendees scanned at the booth."
        ),
    }

    def _voucher_access_audience(self):
        if self.organization_type in ("exhibitor", "sponsor"):
            return self.organization_type
        if self.instance and self.instance.pk:
            if self.instance.is_exhibitor and self.instance.is_sponsor:
                return "both"
            if self.instance.is_exhibitor:
                return "exhibitor"
            if self.instance.is_sponsor:
                return "sponsor"
        return "unset"

    def _set_voucher_access_help_text(self):
        field = self.fields.get("allow_voucher_access")
        if field is not None:
            field.help_text = self.VOUCHER_ACCESS_HELP_TEXTS[self._voucher_access_audience()]

    def _apply_profile_field_settings(self):
        for key, field_names in self.PROFILE_SETTING_FIELD_MAP.items():
            if not self.profile_key_is_active(key):
                self._drop_fields(field_names)
                continue

            setting = self.profile_field_settings[key]
            is_required = bool(setting["required"])
            for index, field_name in enumerate(field_names):
                field = self.fields.get(field_name)
                if field is None:
                    continue
                if index == 0:
                    if setting.get("custom_label"):
                        field.label = setting["custom_label"]
                    field.help_text = profile_help_text(field, setting)
                field._required = is_required
                if key in self.PROFILE_COMPOSITE_KEYS or key == "booth_name":
                    continue
                if isinstance(field, I18nFormField):
                    field.one_required = is_required
                else:
                    field.required = is_required

    def _apply_profile_field_order(self):
        ordered_field_names = []
        for key in self.ordered_profile_keys:
            for field_name in self.PROFILE_SETTING_FIELD_MAP.get(key, ()):
                if field_name in self.fields:
                    ordered_field_names.append(field_name)
        self.order_fields(ordered_field_names)

    def profile_key_is_active(self, key):
        setting = self.profile_field_settings.get(key)
        return bool(setting["active"]) if setting else False

    def profile_key_is_required(self, key):
        setting = self.profile_field_settings.get(key)
        return bool(setting["active"] and setting["required"]) if setting else False

    def _validate_required_file(self, field_name, submitted):
        """Flag a required file field when nothing is uploaded and nothing stored remains."""
        if field_name not in self.fields:
            return
        if flag_oversized_upload(self, field_name, submitted):
            return
        if not self.profile_key_is_required(field_name):
            return
        if isinstance(submitted, UploadedFile):
            return
        has_existing = submitted is not False and bool(getattr(self.instance, f"visible_{field_name}_url", ""))
        if not has_existing:
            self.add_error(field_name, _("This field is required."))

    @property
    def profile_items(self):
        items = []
        for key in self.ordered_profile_keys:
            if key in self.PROFILE_FORMSET_KEYS:
                items.append({"kind": key, "key": key})
                continue
            field_names = [name for name in self.PROFILE_SETTING_FIELD_MAP.get(key, ()) if name in self.fields]
            if not field_names:
                continue
            if key in self.PROFILE_COMPOSITE_KEYS:
                items.append({"kind": key, "key": key})
            else:
                items.append({"kind": "field", "key": key, "field": self[field_names[0]]})
        for name in self.fields:
            if name.startswith("question_"):
                items.append({"kind": "field", "key": name, "field": self[name]})
        return items

    def _drop_fields(self, names):
        for name in names:
            self.fields.pop(name, None)

    def _resolve_organization_kind(self, cleaned_data):
        if self.organization_type == "sponsor":
            is_sponsor = True
            is_exhibitor = bool(cleaned_data.get("is_exhibitor"))
        elif self.organization_type == "exhibitor":
            is_sponsor = bool(cleaned_data.get("is_sponsor"))
            is_exhibitor = True
        else:
            is_sponsor = bool(cleaned_data.get("is_sponsor"))
            is_exhibitor = bool(cleaned_data.get("is_exhibitor"))
            if not is_sponsor and not is_exhibitor:
                self.add_error(None, _("An organization must be marked as an exhibitor, a sponsor, or both."))
        self._resolved_is_sponsor = is_sponsor
        self._resolved_is_exhibitor = is_exhibitor
        cleaned_data["is_exhibitor"] = is_exhibitor

        if not is_sponsor:
            cleaned_data["sponsor_group"] = None

        if is_exhibitor:
            if (
                self.profile_key_is_required("booth_name")
                and "booth_name" in self.fields
                and not cleaned_data.get("booth_name")
            ):
                self.add_error("booth_name", _("This field is required."))
        else:
            cleaned_data["booth_name"] = ""
            cleaned_data["booth_number"] = None
            cleaned_data["lead_scanning_enabled"] = False
            cleaned_data["allow_lead_access"] = False
            cleaned_data["lead_scanning_scope_by_device"] = False

        for name in ("is_exhibitor", "is_sponsor") + self.SPONSOR_ONLY_FIELDS + self.EXHIBITOR_ONLY_FIELDS:
            if name not in self.fields:
                cleaned_data.pop(name, None)

    def clean(self):
        cleaned_data = super().clean()

        video_url = cleaned_data.get("video_url") or ""
        if video_url:
            cleaned_data["video_url"] = normalize_url_scheme(video_url)

        submitted_slides = None
        if "slides" in self.fields:
            submitted_slides = self.fields["slides"].widget.value_from_datadict(
                self.data,
                self.files,
                self.add_prefix("slides"),
            )
        has_new_slides_upload = isinstance(submitted_slides, UploadedFile)
        if has_new_slides_upload:
            slides_file = self.files.get(self.add_prefix("slides"))
            filename = (slides_file.name or "").lower() if slides_file else ""
            content_type = (slides_file.content_type or "").lower() if slides_file else ""
            if not filename.endswith(".pdf"):
                self.add_error("slides", _("Slides upload must be a PDF file."))
            elif content_type and content_type not in {
                "application/pdf",
                "application/x-pdf",
            }:
                self.add_error("slides", _("Slides upload must be a PDF file."))

        self._validate_required_file("slides", submitted_slides)

        for image_field in self.file_fields:
            if image_field == "slides" or image_field not in self.fields:
                continue
            submitted_image = self.fields[image_field].widget.value_from_datadict(
                self.data,
                self.files,
                self.add_prefix(image_field),
            )
            self._validate_required_file(image_field, submitted_image)

        self._resolve_organization_kind(cleaned_data)
        self._validate_exhibitor_group(cleaned_data)
        self._validate_publish_images(cleaned_data)

        return cleaned_data

    def _validate_publish_images(self, cleaned_data):
        """Publishing an exhibitor needs a logo, even where the profile settings leave it optional.

        A banner stays welcome but no longer gates publishing: the public pages fall back to the logo without one.
        """
        if not cleaned_data.get("published") or not self._resolved_is_exhibitor:
            return
        if self.has_error("logo") or self._image_after_save(cleaned_data, "logo"):
            return
        self.add_error(
            "published",
            _("A logo is required to publish this exhibitor on the public site."),
        )

    def _image_after_save(self, cleaned_data, name):
        if name in self.fields:
            return bool(cleaned_data.get(name))
        return bool(getattr(self.instance, name))

    def _validate_exhibitor_group(self, cleaned_data):
        """A new exhibitor needs a group, and one that has a group keeps one, whether or not it also sponsors."""
        if "exhibitor_group" not in self.fields or cleaned_data.get("exhibitor_group"):
            return
        if not getattr(self, "_resolved_is_exhibitor", False):
            return
        if not self.instance.pk or self.instance.exhibitor_group:
            self.add_error("exhibitor_group", _("Please choose whether this is a paid or a non-paid exhibitor."))

    def _apply_organization_kind(self, instance):
        instance.is_exhibitor = self.cleaned_data.get("is_exhibitor", True)
        instance.is_sponsor = getattr(self, "_resolved_is_sponsor", instance.is_sponsor)

    def save(self, commit=True):
        old_instance = None
        if self.instance and self.instance.pk:
            old_instance = ExhibitorInfo.objects.get(pk=self.instance.pk)

        instance = super().save(commit=False)
        self._apply_organization_kind(instance)
        files_to_delete: set[str] = set()

        for image_field in self.file_fields:
            if image_field not in self.fields:
                continue
            url_field = self.file_url_fields.get(image_field)
            previous_file = getattr(old_instance, image_field, None) if old_instance else None
            uploaded_file = self.files.get(self.add_prefix(image_field))
            clear_selected = forms.CheckboxInput().value_from_datadict(
                self.data, self.files, self.add_prefix(f"{image_field}-clear")
            )

            if uploaded_file:
                if previous_file and previous_file.name:
                    files_to_delete.add(previous_file.name)
                if url_field:
                    setattr(instance, url_field, "")
                continue

            if clear_selected:
                if previous_file and previous_file.name:
                    files_to_delete.add(previous_file.name)
                setattr(instance, image_field, None)
                if url_field:
                    setattr(instance, url_field, "")

        if commit:
            instance.save()
            with scope(event=instance.event):
                self.save_m2m()
            if self.linked_request:
                self.save_exhibition_questions(self.linked_request)
            if files_to_delete:

                def delete_replaced_files():
                    for file_name in files_to_delete:
                        default_storage.delete(file_name)

                transaction.on_commit(delete_replaced_files)

        return instance


class ExhibitorSelfEditForm(ExhibitorInfoForm):
    """The profile fields an exhibitor may change on their own, without the organizer-only settings."""

    class Meta(ExhibitorInfoForm.Meta):
        fields = ["name", "description", "url", "contact_url", "video_url", "slides", "logo", "banner", "booth_name"]

    ORGANIZER_ONLY_FIELDS = (
        "sponsor_group",
        "exhibitor_group",
        "allow_voucher_access",
        "allow_lead_access",
        "lead_scanning_scope_by_device",
        "comment",
        "booth_number",
        "sessions",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._drop_fields(self.ORGANIZER_ONLY_FIELDS)
        if not self.instance.is_exhibitor:
            self._drop_fields(("booth_name",))

    def _resolve_organization_kind(self, cleaned_data):
        if (
            self.instance.is_exhibitor
            and "booth_name" in self.fields
            and self.profile_key_is_required("booth_name")
            and not cleaned_data.get("booth_name")
        ):
            self.add_error("booth_name", _("This field is required."))

    def _apply_organization_kind(self, instance):
        return None


class ExhibitorDeviceProvisionForm(forms.Form):
    count = forms.IntegerField(
        min_value=1,
        max_value=50,
        initial=1,
        label=_("Devices to add"),
        help_text=_(
            "How many new devices to provision now, in addition to any already listed above. "
            "Each device gets its own single-use setup token and QR code."
        ),
    )


class ExhibitorVoucherBatchForm(forms.Form):
    """How many more pool vouchers to hand this organization now."""

    count = forms.IntegerField(
        min_value=0,
        max_value=1000,
        initial=1,
        label=_("Vouchers to take from the pool"),
        help_text=_("Set to 0 to email the codes this organization already has without taking any more."),
    )


class VoucherDefaultsFormMixin:
    """Shared wiring for the forms that set how many pool vouchers an organization receives."""

    voucher_default_fields = ["voucher_default_count"]


class SponsorGroupForm(VoucherDefaultsFormMixin, I18nModelForm):
    level = forms.IntegerField(min_value=1, required=False, label=_("Level"))

    class Meta:
        model = SponsorGroup
        localized_fields = "__all__"
        fields = ["name", "level", *VoucherDefaultsFormMixin.voucher_default_fields]
        labels = {
            "name": _("Group name"),
        }

    def __init__(self, *args, **kwargs):
        event = kwargs.get("event")
        super().__init__(*args, **kwargs)
        self.event = event or getattr(self.instance, "event", None)

    def clean_level(self):
        level = self.cleaned_data.get("level")
        if level is not None:
            return level
        if self.instance and self.instance.pk:
            return self.instance.level
        return self._default_level()

    def _default_level(self):
        return get_next_sponsor_group_level(self.event)


class ExhibitorDeviceDefaultsForm(forms.ModelForm):
    """How many lead-scanning devices a profile gets automatically when scanning is enabled."""

    class Meta:
        model = ExhibitorSettings
        fields = ["device_default_count"]


class ExhibitorVoucherDefaultsForm(forms.ModelForm):
    """Which pools organizations draw from, and how many codes each one gets by default."""

    voucher_pool_tag = forms.ChoiceField(required=False, label=_("Exhibitor voucher pool"))
    sponsor_voucher_pool_tag = forms.ChoiceField(required=False, label=_("Sponsor voucher pool"))

    class Meta:
        model = ExhibitorSettings
        fields = [
            "voucher_pool_tag",
            "sponsor_voucher_pool_tag",
            "paid_voucher_default_count",
            "non_paid_voucher_default_count",
            "voucher_default_count",
            "voucher_attach_csv",
        ]
        labels = {"voucher_default_count": _("Vouchers per organization without a group")}
        help_texts = {
            "voucher_default_count": _(
                "For exhibitors not yet placed in a group, and sponsors without a sponsor group."
            ),
        }

    def __init__(self, *args, **kwargs):
        self.event = kwargs.pop("event", None)
        super().__init__(*args, **kwargs)
        self._wire_pool_fields()

    def _wire_pool_fields(self):
        """Offer the tags that already exist on the event, keeping any pool that has since been emptied."""
        tags = pool_tag_choices(self.event) if self.event else []
        for name, empty_label in (
            ("voucher_pool_tag", _("— No pool selected —")),
            ("sponsor_voucher_pool_tag", _("— Use the exhibitor pool —")),
        ):
            current = self.get_initial_for_field(self.fields[name], name)
            known = tags if not current or current in tags else [*tags, current]
            self.fields[name].choices = [("", empty_label), *((tag, tag) for tag in known)]


class ExhibitionLayoutForm(ExhibitionImageUploadMixin, I18nModelForm):
    """The floor plan shown to visitors of the public Exhibition page."""

    class Meta:
        model = ExhibitorSettings
        localized_fields = "__all__"
        fields = ["layout_image", "layout_caption"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.previous_layout_name = self.instance.layout_image.name if self.instance.layout_image else ""
        self.fields["layout_image"].widget.attrs["accept"] = ",".join(
            f".{extension}" for extension in LAYOUT_IMAGE_EXTENSIONS
        )

    def clean_layout_image(self):
        layout_image = self.cleaned_data.get("layout_image")
        if flag_oversized_upload(self, "layout_image", layout_image):
            return layout_image
        if isinstance(layout_image, UploadedFile):
            # The model checks the extension too, but only sees the converted .webp name.
            FileExtensionValidator(LAYOUT_IMAGE_EXTENSIONS)(layout_image)
        return self.convert_image_upload("layout_image")

    def save(self, commit=True):
        instance = super().save(commit=commit)
        current_name = instance.layout_image.name if instance.layout_image else ""
        if commit and self.previous_layout_name and self.previous_layout_name != current_name:
            previous_name = self.previous_layout_name
            transaction.on_commit(lambda: default_storage.delete(previous_name))
        return instance


class ExhibitionGeneralSettingsForm(forms.ModelForm):
    sales_channels = forms.MultipleChoiceField(
        label=_("Restrict to specific sales channels"),
        help_text=_("Only sell exhibition products on the following sales channels."),
        choices=EXHIBITION_SALES_CHANNELS,
        widget=forms.CheckboxSelectMultiple,
    )
    presale_start = SplitDateTimeField(
        label=_("Start of presale"),
        help_text=_("Optional. No products will be sold before this date."),
        required=False,
        widget=SplitDateTimePickerWidget(),
    )
    presale_end = SplitDateTimeField(
        label=_("End of presale"),
        help_text=_(
            "Optional. No products will be sold after this date. If you do not set this value, the presale "
            "will end after the end date of your event."
        ),
        required=False,
        widget=SplitDateTimePickerWidget(attrs={"data-date-after": "#id_presale_start_0"}),
    )

    class Meta:
        model = ExhibitorSettings
        fields = [
            "sales_channels",
            "redirect_to_checkout_directly",
            "presale_start",
            "presale_start_show_date",
            "presale_end",
            "show_products_outside_presale_period",
        ]
        labels = {
            "redirect_to_checkout_directly": _(
                "Directly redirect to check-out after a product has been added to the cart."
            ),
            "presale_start_show_date": _("Show start date"),
            "show_products_outside_presale_period": _("Show products outside presale period"),
        }
        help_texts = {
            "presale_start_show_date": _("Show the presale start date before presale has started."),
            "show_products_outside_presale_period": _(
                "Show product details before presale has started and after presale has ended"
            ),
        }

    def __init__(self, *args, event, can_change_protected_metadata=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.metadata_properties = list(event.organizer.meta_properties.all())
        for prop in self.metadata_properties:
            name = f"meta_{prop.pk}"
            initial = self.instance.general_metadata.get(str(prop.pk), "")
            disabled = prop.protected and not can_change_protected_metadata
            if prop.allowed_values:
                # Preserve a protected previously saved value even if organizer choices have since changed.
                choices = [
                    ("", _("Default ({value})").format(value=prop.default) if prop.default else ""),
                    *((value.strip(), value.strip()) for value in prop.allowed_values.splitlines() if value.strip()),
                ]
                if disabled and initial and initial not in {value for value, _label in choices}:
                    choices.append((initial, initial))
                field = forms.ChoiceField(choices=choices)
            else:
                field = forms.CharField(widget=forms.TextInput(attrs={"placeholder": prop.default}))
            field.label = prop.name
            field.initial = initial
            field.disabled = disabled
            field.required = False
            self.fields[name] = field

    @property
    def metadata_fields(self):
        return [self[f"meta_{prop.pk}"] for prop in self.metadata_properties]

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("presale_start"), cleaned.get("presale_end")
        if start and end and start > end:
            self.add_error("presale_end", _("The end of the presale period has to be later than its start."))
        return cleaned

    def save(self, commit=True):
        settings = super().save(commit=False)
        metadata = dict(settings.general_metadata)
        for prop in self.metadata_properties:
            field_name = f"meta_{prop.pk}"
            if self.fields[field_name].disabled:
                continue
            if value := self.cleaned_data.get(field_name):
                metadata[str(prop.pk)] = value
            else:
                metadata.pop(str(prop.pk), None)
        settings.general_metadata = metadata
        settings.general_settings_configured = True
        if commit:
            settings.save(update_fields=[*self.Meta.fields, "general_metadata", "general_settings_configured"])
        return settings


class CallSettingsForm(I18nModelForm):
    class Meta:
        model = ExhibitorSettings
        localized_fields = "__all__"
        fields = [
            "call_enabled",
            "call_headline",
            "call_text",
            "call_deadline",
            "call_hide_after_deadline",
            "call_private",
        ]
        labels = {
            "call_enabled": _("Enable call"),
            "call_hide_after_deadline": _("Hide call page after the deadline"),
            "call_private": _("Make this call private (accessible only via a secret link)"),
        }
        help_texts = {
            "call_enabled": _(
                "Turn the call on. Keep it enabled for private calls too, otherwise the secret link stops working."
            ),
            "call_private": _(
                "The call page is not linked anywhere public and can only be opened with the secret link shown below."
            ),
        }
        widgets = {
            "call_deadline": HtmlDateTimeInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["call_text"] = I18nFormField(
            label=self.fields["call_text"].label,
            required=False,
            widget=I18nRichTextWidget,
            widget_kwargs={"attrs": {"rows": 8}},
        )
        if self.event:
            self.fields["call_text"].widget.enabled_locales = self.event.settings.get("locales")
            self.fields["call_deadline"].help_text = get_tz_help(self.event)
            self.fields["call_deadline"].widget.attrs.update(
                {
                    "data-schedule-datetime": "1",
                    "data-event-timezone": self.event.timezone,
                }
            )


ANSWER_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".jfif", ".webp")

ANSWER_FILE_EXTENSIONS = (
    *ANSWER_IMAGE_EXTENSIONS,
    ".svg",
    ".pdf",
    ".txt",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".pages",
)


class ExhibitionAnswerFileField(ExtFileField):
    """A file answer: images must be PNG, JPG or WebP; documents and SVG pass by extension, as before."""

    def clean(self, data, initial=None):
        if not isinstance(data, UploadedFile):
            # No new upload: keep a stored answer even in a format that is no longer offered.
            return super(ExtFileField, self).clean(data, initial)
        upload = super().clean(data, initial)
        if Path(upload.name).suffix.lower() in ANSWER_IMAGE_EXTENSIONS:
            try:
                upload.seek(0)
                with Image.open(upload) as image:
                    image_format = image.format
            except (OSError, ValueError, Image.DecompressionBombError):
                image_format = None
            finally:
                upload.seek(0)
            if image_format != "MPO" and Image.MIME.get(image_format) not in EXHIBITION_IMAGE_CONTENT_TYPES:
                raise ValidationError(_("Upload a PNG, JPG or WebP image."))
        return upload


def parse_answer_datetime(value):
    if not value:
        return None
    try:
        return dateutil.parser.parse(value).astimezone(timezone.get_current_timezone())
    except (ValueError, OverflowError):
        return None


def parse_answer_date(value):
    parsed = parse_answer_datetime(value)
    return parsed.date() if parsed else None


def parse_answer_time(value):
    if not value:
        return None
    try:
        return dateutil.parser.parse(value).time()
    except (ValueError, OverflowError):
        return None


class ExhibitionQuestionFieldsMixin(ExhibitionQuestionDependencyMixin):
    def inject_exhibition_questions(self, *, event, exhibition_request=None, readonly=False):
        answers_by_question = {}
        if exhibition_request and exhibition_request.pk:
            for answer in exhibition_request.answers.prefetch_related("options"):
                answers_by_question[answer.question_id] = answer

        questions = (
            ExhibitionQuestion.objects.filter(event=event, active=True)
            .prefetch_related("options")
            .order_by("position", "pk")
        )
        for question in questions:
            answer = answers_by_question.get(question.pk)
            field = self.get_exhibition_question_field(
                question=question,
                answer=answer,
                readonly=readonly,
            )
            field.question = question
            field.answer = answer
            self.apply_question_dependency(field, question)
            self.fields[f"question_{question.pk}"] = field

    def get_exhibition_question_field(self, *, question, answer, readonly):
        label = localize_event_text(question.question)
        help_text = localize_event_text(question.help_text) or ""
        initial = answer.answer if answer else ""

        if question.variant == ExhibitionQuestionVariant.BOOLEAN:
            return forms.BooleanField(
                disabled=readonly,
                help_text=help_text,
                initial=initial == "True",
                label=label,
                required=question.required,
            )
        if question.variant == ExhibitionQuestionVariant.TEXT:
            return forms.CharField(
                disabled=readonly,
                help_text=help_text,
                initial=initial,
                label=label,
                required=question.required,
                widget=forms.Textarea(attrs={"rows": 4}),
            )
        if question.variant == ExhibitionQuestionVariant.URL:
            return forms.URLField(
                disabled=readonly,
                help_text=help_text,
                initial=initial,
                label=label,
                required=question.required,
            )
        if question.variant == ExhibitionQuestionVariant.EMAIL:
            return forms.EmailField(
                disabled=readonly,
                help_text=help_text,
                initial=initial,
                label=label,
                required=question.required,
            )
        if question.variant == ExhibitionQuestionVariant.NUMBER:
            return forms.DecimalField(
                disabled=readonly,
                help_text=help_text,
                initial=initial or None,
                label=label,
                required=question.required,
                widget=forms.NumberInput(attrs={"placeholder": _("Your answer")}),
            )
        if question.variant == ExhibitionQuestionVariant.PHONE:
            return PhoneNumberField(
                disabled=readonly,
                help_text=help_text,
                initial=initial or None,
                label=label,
                required=question.required,
                widget=WrappedPhoneNumberPrefixWidget(),
            )
        if question.variant == ExhibitionQuestionVariant.COUNTRY:
            return CountryField(countries=CachedCountries, blank=True, blank_label=" ").formfield(
                disabled=readonly,
                empty_label=" ",
                help_text=help_text,
                initial=initial or None,
                label=label,
                required=question.required,
                widget=forms.Select,
            )
        if question.variant == ExhibitionQuestionVariant.DATE:
            return forms.DateField(
                disabled=readonly,
                help_text=help_text,
                initial=parse_answer_date(initial),
                label=label,
                required=question.required,
                widget=DatePickerWidget(),
            )
        if question.variant == ExhibitionQuestionVariant.TIME:
            return forms.TimeField(
                disabled=readonly,
                help_text=help_text,
                initial=parse_answer_time(initial),
                label=label,
                required=question.required,
                widget=TimePickerWidget(time_format=get_format_without_seconds("TIME_INPUT_FORMATS")),
            )
        if question.variant == ExhibitionQuestionVariant.DATETIME:
            return SplitDateTimeField(
                disabled=readonly,
                help_text=help_text,
                initial=parse_answer_datetime(initial),
                label=label,
                required=question.required,
                widget=SplitDateTimePickerWidget(
                    time_format=get_format_without_seconds("TIME_INPUT_FORMATS"),
                ),
            )
        if question.variant == ExhibitionQuestionVariant.FILE:
            return ExhibitionAnswerFileField(
                disabled=readonly,
                ext_whitelist=ANSWER_FILE_EXTENSIONS,
                help_text=help_text,
                initial=answer.file if answer else None,
                label=label,
                max_size=django_settings.MAX_SIZE_CONFIG[SizeKey.UPLOAD_SIZE_QUESTION],
                required=question.required,
            )

        choices = question.options.all()
        if question.variant == ExhibitionQuestionVariant.CHOICES:
            return EventLocalizedModelChoiceField(
                disabled=readonly,
                empty_label=None if question.required else _("— No selection —"),
                help_text=help_text,
                initial=answer.options.first() if answer else None,
                label=label,
                queryset=choices,
                required=question.required,
                widget=forms.RadioSelect,
            )
        if question.variant == ExhibitionQuestionVariant.SELECT:
            return EventLocalizedModelChoiceField(
                disabled=readonly,
                empty_label=None if question.required else _("— No selection —"),
                help_text=help_text,
                initial=answer.options.first() if answer else None,
                label=label,
                queryset=choices,
                required=question.required,
            )
        if question.variant == ExhibitionQuestionVariant.MULTIPLE:
            return EventLocalizedModelMultipleChoiceField(
                disabled=readonly,
                help_text=help_text,
                initial=list(answer.options.all()) if answer else [],
                label=label,
                queryset=choices,
                required=question.required,
                widget=forms.CheckboxSelectMultiple,
            )

        return forms.CharField(
            disabled=readonly,
            help_text=help_text,
            initial=initial,
            label=label,
            required=question.required,
        )

    def new_exhibition_answer(self, owner, question):
        return ExhibitionAnswer(exhibition_request=owner, question=question)

    def save_exhibition_questions(self, exhibition_request):
        for key, value in self.cleaned_data.items():
            if not key.startswith("question_"):
                continue
            if key in self.hidden_question_fields:
                # The field was not shown. Drop an answer the visitor themselves hid by
                # changing the parent, but keep one whose parent has since been
                # deactivated or deleted: they never got the chance to retract it.
                answer = self.fields[key].answer
                if answer and key in self.stale_question_fields:
                    delete_exhibition_answer(answer)
                continue
            field = self.fields[key]
            question = field.question
            answer = field.answer
            empty = value in ("", None) or (
                hasattr(value, "__len__") and not isinstance(value, str) and len(value) == 0
            )
            if isinstance(field, ExtFileField):
                empty = value is None
            elif value is False:
                empty = True

            if empty:
                if answer:
                    delete_exhibition_answer(answer)
                continue

            if not answer:
                answer = self.new_exhibition_answer(exhibition_request, question)

            if isinstance(field, ExtFileField):
                if value is False:
                    answer.file.delete(save=False)
                    answer.file = None
                    answer.answer = ""
                elif isinstance(value, UploadedFile):
                    answer.file = optimize_question_image(value)
                    answer.answer = answer.file.name
                answer.save()
                answer.options.clear()
            elif isinstance(field, forms.ModelMultipleChoiceField):
                selected_options = list(value)
                answer.answer = ", ".join(str(option) for option in selected_options)
                answer.save()
                answer.options.set(selected_options)
            elif isinstance(field, forms.ModelChoiceField):
                answer.answer = str(value.answer) if value else ""
                answer.save()
                answer.options.set([value] if value else [])
            elif isinstance(field, forms.BooleanField):
                answer.answer = "True" if value else "False"
                answer.save()
                answer.options.clear()
            else:
                answer.answer = value.isoformat() if hasattr(value, "isoformat") else str(value)
                answer.save()
                answer.options.clear()


class ExhibitionRequestForm(ExhibitionImageUploadMixin, ExhibitionQuestionFieldsMixin, I18nModelForm):
    content_locale = forms.ChoiceField(
        label=_("Language"),
        help_text=_("The language you are filling in this form with."),
    )
    name = forms.CharField(max_length=190, label=_("Organization name"))
    description = forms.CharField(
        required=False,
        label=_("Organization description"),
        widget=RichTextWidget(attrs={"rows": 4}),
    )
    booth_name = forms.CharField(
        max_length=100,
        required=False,
        label=_("Preferred booth name"),
    )

    file_fields = ("slides", "logo", "banner")
    file_url_fields = {"slides": "slides_url"}
    setting_field_map = {
        "name": ("name",),
        "description": ("description",),
        "email": ("email",),
        "url": ("url",),
        "contact_url": ("contact_url",),
        "video_url": ("video_url",),
        "slides": ("slides",),
        "logo": ("logo",),
        "banner": ("banner",),
        "booth_name": ("booth_name",),
        "notes": ("notes",),
    }
    DRAFT_REQUIRED_KEYS = ("name",)

    class Meta:
        model = ExhibitionRequest
        localized_fields = "__all__"
        fields = [
            "name",
            "description",
            "email",
            "contact_url",
            "video_url",
            "slides",
            "logo",
            "banner",
            "url",
            "booth_name",
            "notes",
        ]
        labels = {
            "name": _("Organization name"),
            "description": _("Organization description"),
            "email": _("E-mail"),
            "contact_url": _("Contact page URL"),
            "video_url": _("Promotional video URL"),
            "slides": _("Promotional slides"),
            "logo": _("Logo"),
            "banner": _("Exhibition banner"),
            "url": _("Organization website"),
            "booth_name": _("Preferred booth name"),
            "notes": _("Message to the organizers"),
        }
        help_texts = {
            "banner": BANNER_DISPLAY_HELP_TEXT,
        }
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 4}),
        }

    SINGLE_LOCALE_FIELDS = ("name", "description", "booth_name")

    def __init__(self, *args, **kwargs):
        event = kwargs.get("event")
        self.read_only = kwargs.pop("read_only", False)
        self.draft_save = kwargs.pop("draft_save", False)
        instance = kwargs.get("instance")
        resolved_event = event or getattr(instance, "event", None)
        self.selected_content_locale = self._resolve_content_locale(resolved_event, instance)
        kwargs["initial"] = self._build_localized_initial(kwargs.pop("initial", None), instance)
        super().__init__(*args, **kwargs)
        self.event = resolved_event
        self._stored_localized_values = {
            field_name: getattr(self.instance, field_name, None) for field_name in self.SINGLE_LOCALE_FIELDS
        }
        self._set_content_locale_choices()
        self.exhibition_settings = None
        self.request_field_settings = {}
        self.active_request_fields = {}
        self.required_request_fields = {}
        if self.event:
            self.exhibition_settings = ExhibitorSettings.objects.get_or_create(event=self.event)[0]
            self.request_field_settings = self.exhibition_settings.normalized_request_field_settings
            self.active_request_fields = {key: value["active"] for key, value in self.request_field_settings.items()}
            self.required_request_fields = {
                key: value["required"] for key, value in self.request_field_settings.items()
            }
        self.set_image_accept_attrs()
        if "slides" in self.fields:
            self.fields["slides"].widget.attrs.setdefault("accept", ".pdf,application/pdf")
        description_field = self.fields.get("description")
        if description_field:
            widget = description_field.widget
            if isinstance(widget, forms.MultiWidget):
                for sub_widget in widget.widgets:
                    sub_widget.attrs.setdefault("rows", 4)
            else:
                widget.attrs.setdefault("rows", 4)
        if self.event:
            self.apply_request_field_settings()
            self.inject_exhibition_questions(
                event=self.event,
                exhibition_request=instance,
                readonly=self.read_only,
            )
            self.apply_request_field_order()
        self._apply_content_text_direction()
        if self.read_only:
            for field in self.fields.values():
                field.disabled = True
        elif instance and instance.pk and instance.is_accepted:
            name_field = self.fields.get("name")
            if name_field is not None:
                name_field.disabled = True
                name_field.help_text = _(
                    "The organization name is locked after acceptance. Contact the organizers to change it."
                )

    @staticmethod
    def _resolve_content_locale(event, instance):
        if instance is not None and getattr(instance, "content_locale", None):
            return instance.content_locale
        if event is None:
            return django_settings.LANGUAGE_CODE
        content_locales = list(getattr(event, "content_locales", None) or [])
        if content_locales:
            return content_locales[0] if len(content_locales) == 1 else event.locale
        return event.locale

    def _build_localized_initial(self, initial, instance):
        initial = dict(initial or {})
        initial.setdefault("content_locale", self.selected_content_locale)
        if instance is None or not instance.pk:
            return initial
        for field_name in self.SINGLE_LOCALE_FIELDS:
            initial.setdefault(
                field_name,
                localized_value_for(getattr(instance, field_name, None), self.selected_content_locale),
            )
        return initial

    def _set_content_locale_choices(self):
        if "content_locale" not in self.fields:
            return
        content_locales = list(getattr(self.event, "content_locales", None) or []) if self.event else []
        if len(content_locales) <= 1:
            self.fields.pop("content_locale")
            return
        choices = list(self.event.named_content_locales)
        if self.selected_content_locale not in {code for code, _label in choices}:
            if self.instance.pk:
                choices.append((self.selected_content_locale, self.selected_content_locale))
            else:
                self.selected_content_locale = content_locales[0]
                self.initial["content_locale"] = self.selected_content_locale
        self.fields["content_locale"].choices = choices
        self.fields["content_locale"].widget.attrs["data-rtl-locales"] = ",".join(
            code for code, _label in choices if is_rtl(code)
        )

    def _content_text_field_names(self):
        names = [name for name in self.SINGLE_LOCALE_FIELDS if name in self.fields]
        if "notes" in self.fields:
            names.append("notes")
        for name, field in self.fields.items():
            if getattr(field, "question", None) is None:
                continue
            if isinstance(field, forms.URLField):
                continue
            if isinstance(field.widget, forms.TextInput | forms.Textarea):
                names.append(name)
        return names

    def _apply_content_text_direction(self):
        direction = "rtl" if is_rtl(self.selected_content_locale) else "ltr"
        for field_name in self._content_text_field_names():
            widget = self.fields[field_name].widget
            widget.attrs["dir"] = direction
            widget.attrs["data-content-text"] = "1"

    def apply_request_field_settings(self):
        file_field_keys = set(self.file_fields)
        for key, form_fields in self.setting_field_map.items():
            is_active = self.active_request_fields.get(key, True)
            is_required = self.required_request_fields.get(key, False)
            if not is_active:
                for field_name in form_fields:
                    self.fields.pop(field_name, None)
                continue

            setting = self.request_field_settings.get(key, {})
            for index, field_name in enumerate(form_fields):
                field = self.fields.get(field_name)
                if field is None:
                    continue
                if index == 0:
                    if setting.get("custom_label"):
                        field.label = setting["custom_label"]
                    field.help_text = profile_help_text(field, setting)
                field._required = is_required
                if key in file_field_keys or key == "booth_name":
                    continue
                if isinstance(field, I18nFormField):
                    field.one_required = is_required
                else:
                    field.required = is_required

    def _ordered_request_entries(self):
        if not self.exhibition_settings:
            return []
        entries = []
        for key in REQUEST_DEFAULT_FIELD_KEYS:
            entries.append((self.request_field_settings[key]["position"], 0, key, self.setting_field_map.get(key, ())))
        for field_name, field in self.fields.items():
            question = getattr(field, "question", None)
            if question is not None:
                entries.append((question.position, 1, f"question_{question.pk}", (field_name,)))
        entries.sort(key=lambda entry: (entry[0], entry[1]))
        return entries

    def apply_request_field_order(self):
        if not self.exhibition_settings:
            return
        ordered_field_names = [
            field_name
            for _position, _kind, _key, field_names in self._ordered_request_entries()
            for field_name in field_names
            if field_name in self.fields
        ]
        self.order_fields(ordered_field_names)

    @property
    def request_items(self):
        if not self.exhibition_settings:
            return [{"kind": "field", "key": field_name, "field": self[field_name]} for field_name in self.fields]
        formset_keys = set(REQUEST_FORMSET_FIELD_KEYS)
        composite_keys = {"slides", "logo", "banner"}
        items = []
        for _position, _kind, key, field_names in self._ordered_request_entries():
            if key in formset_keys:
                if self.field_setting_is_active(key):
                    items.append({"kind": key, "key": key})
                continue
            visible_field_names = [name for name in field_names if name in self.fields]
            if not visible_field_names:
                continue
            if key in composite_keys:
                items.append({"kind": key, "key": key})
            else:
                items.append({"kind": "field", "key": key, "field": self[visible_field_names[0]]})
        return items

    def field_setting_is_active(self, key):
        return self.active_request_fields.get(key, True)

    def field_setting_is_required(self, key):
        return self.required_request_fields.get(key, False)

    def full_clean(self):
        if not self.draft_save:
            return super().full_clean()
        keep_required = set()
        for key in self.DRAFT_REQUIRED_KEYS:
            keep_required.update(self.setting_field_map.get(key, ()))
        original = {}
        for field_name, field in self.fields.items():
            if field_name in keep_required:
                continue
            original[field_name] = (field.required, getattr(field, "one_required", None))
            field.required = False
            if isinstance(field, I18nFormField):
                field.one_required = False
            if hasattr(field.widget, "is_required"):
                field.widget.is_required = False
        try:
            super().full_clean()
        finally:
            for field_name, field in self.fields.items():
                if field_name not in original:
                    continue
                required, one_required = original[field_name]
                field.required = required
                if one_required is not None:
                    field.one_required = one_required
                if hasattr(field.widget, "is_required"):
                    field.widget.is_required = required

    def clean(self):
        cleaned_data = super().clean()
        if self.instance.pk:
            cleaned_data["is_exhibitor"] = self.instance.is_exhibitor
            cleaned_data["is_sponsor"] = self.instance.is_sponsor
        else:
            cleaned_data["is_exhibitor"] = True
            cleaned_data["is_sponsor"] = False

        if "video_url" in self.fields and (video_url := cleaned_data.get("video_url")):
            cleaned_data["video_url"] = normalize_url_scheme(video_url)

        submitted_slides = None
        if "slides" in self.fields:
            submitted_slides = self.fields["slides"].widget.value_from_datadict(
                self.data,
                self.files,
                self.add_prefix("slides"),
            )
        self.validate_required_file("slides", submitted_slides)
        for image_field in ("logo", "banner"):
            if image_field not in self.fields:
                continue
            submitted_image = self.fields[image_field].widget.value_from_datadict(
                self.data,
                self.files,
                self.add_prefix(image_field),
            )
            self.validate_required_file(image_field, submitted_image)

        if not cleaned_data["is_exhibitor"]:
            cleaned_data["booth_name"] = ""
        elif (
            not self.draft_save
            and self.field_setting_is_required("booth_name")
            and "booth_name" in self.fields
            and not cleaned_data.get("booth_name")
        ):
            self.add_error("booth_name", _("This field is required."))

        return cleaned_data

    def validate_required_file(self, field_name, submitted):
        """Flag a required file field when nothing is uploaded and nothing stored remains."""
        if field_name not in self.fields:
            return
        if flag_oversized_upload(self, field_name, submitted):
            return
        if self.draft_save:
            return
        if not self.field_setting_is_active(field_name) or not self.field_setting_is_required(field_name):
            return
        if isinstance(submitted, UploadedFile):
            return
        has_existing = submitted is not False and bool(getattr(self.instance, f"visible_{field_name}_url", ""))
        if not has_existing:
            self.add_error(field_name, _("This field is required."))

    def save(self, commit=True):
        instance = super().save(commit=False)
        locale = self.cleaned_data.get("content_locale") or self.selected_content_locale
        instance.content_locale = locale
        for field_name in self.SINGLE_LOCALE_FIELDS:
            if field_name not in self.fields:
                setattr(instance, field_name, self._stored_localized_values.get(field_name) or "")
                continue
            setattr(
                instance,
                field_name,
                merge_localized_value(
                    self._stored_localized_values.get(field_name),
                    locale,
                    self.cleaned_data.get(field_name),
                ),
            )
        instance.is_exhibitor = self.cleaned_data.get("is_exhibitor", True)
        instance.is_sponsor = self.cleaned_data.get("is_sponsor", False)
        if not instance.is_exhibitor:
            instance.booth_name = ""
            instance.booth_number = None
        if commit:
            instance.save()
            self.save_m2m()
            self.save_exhibition_questions(instance)
        return instance


class ExhibitionRequestReviewForm(I18nModelForm):
    sponsor_group = forms.ModelChoiceField(
        queryset=SponsorGroup.objects.none(),
        required=False,
        label=_("Sponsor group"),
    )

    class Meta:
        model = ExhibitionRequest
        localized_fields = "__all__"
        fields = [
            "is_exhibitor",
            "is_sponsor",
            "sponsor_group",
            "booth_number",
            "booth_name",
            "review_notes",
        ]
        labels = {
            "is_exhibitor": _("Approve as exhibitor"),
            "is_sponsor": _("Approve as sponsor"),
            "booth_number": _("Booth number"),
            "booth_name": _("Booth name"),
            "review_notes": _("Internal review notes"),
        }
        widgets = {
            "review_notes": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        event = kwargs.get("event")
        instance = kwargs.get("instance")
        super().__init__(*args, **kwargs)
        self.event = event or getattr(instance, "event", None)
        self.fields["sponsor_group"].queryset = SponsorGroup.objects.filter(event=self.event).order_by("level", "pk")
        self.fields["sponsor_group"].empty_label = _("No sponsor group")

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get("is_sponsor"):
            cleaned_data["sponsor_group"] = None
        if not cleaned_data.get("is_exhibitor"):
            cleaned_data["booth_number"] = None
            cleaned_data["booth_name"] = ""
        return cleaned_data


class ExhibitionRequestReviewNotesForm(I18nModelForm):
    class Meta:
        model = ExhibitionRequest
        localized_fields = "__all__"
        fields = ["review_notes"]
        labels = {
            "review_notes": _("Internal review notes"),
        }
        widgets = {
            "review_notes": forms.Textarea(attrs={"rows": 4}),
        }


class ExhibitionDefaultFieldForm(forms.Form):
    label = forms.CharField(
        required=False,
        max_length=200,
        label=_("Field label"),
    )
    help_text = forms.CharField(
        required=False,
        max_length=500,
        label=_("Help text"),
        help_text=_("Shown below the field on the exhibitor form."),
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        self.field_setting = kwargs.pop("field_setting")
        super().__init__(*args, **kwargs)
        self.fields["label"].help_text = _("Leave empty to use the default: %(label)s") % {
            "label": self.field_setting["default_label"]
        }
        self.fields["label"].widget.attrs.setdefault("placeholder", self.field_setting["default_label"])


class ExhibitionQuestionOptionForm(I18nModelForm):
    def has_changed(self):
        """Ignore the automatically submitted ordering value on blank extra rows."""
        for name, field in self.fields.items():
            if name in {"ORDER", "id"}:
                continue

            prefixed_name = self.add_prefix(name)
            data_value = field.widget.value_from_datadict(self.data, self.files, prefixed_name)
            initial_value = self.initial.get(name, field.initial)
            if callable(initial_value):
                initial_value = initial_value()
            if field.has_changed(initial_value, data_value):
                return True
        return False

    class Meta:
        model = ExhibitionQuestionOption
        localized_fields = "__all__"
        fields = ["answer"]


class BaseExhibitionQuestionOptionFormSet(I18nFormSet):
    def __init__(self, *args, requires_option=False, **kwargs):
        self.requires_option = requires_option
        super().__init__(*args, **kwargs)

    def clean(self):
        super().clean()
        if any(self.errors) or not self.requires_option:
            return

        if not any(form.cleaned_data.get("answer") and not form.cleaned_data.get("DELETE") for form in self.forms):
            raise ValidationError(_("Please provide at least one option for this question type."))


ExhibitionQuestionOptionFormSet = inlineformset_factory(
    ExhibitionQuestion,
    ExhibitionQuestionOption,
    form=ExhibitionQuestionOptionForm,
    formset=BaseExhibitionQuestionOptionFormSet,
    can_order=True,
    can_delete=True,
    extra=0,
)


class ExhibitionQuestionForm(I18nModelForm):
    """Mirrors the Tickets custom field form: same labels, same order, same dependency options."""

    class Meta:
        model = ExhibitionQuestion
        localized_fields = "__all__"
        fields = [
            "question",
            "variant",
            "required",
            "help_text",
            "dependency_question",
            "dependency_values",
            "active",
        ]
        labels = {
            "question": _("Custom field"),
            "variant": _("Type"),
            "required": _("Required field"),
            "help_text": _("Help text"),
            "dependency_question": _("Custom field dependency"),
            "active": _("Active"),
        }
        widgets = {
            "dependency_values": forms.SelectMultiple,
        }

    choice_variants = QUESTION_OPTION_VARIANTS

    def __init__(self, *args, **kwargs):
        self.event = kwargs.get("event")
        super().__init__(*args, **kwargs)
        self.fields["variant"].widget.attrs["data-question-variant"] = "1"
        self.fields["help_text"].widget.attrs["rows"] = 3
        self.fields["dependency_question"].queryset = self.dependency_candidates
        self.fields["dependency_question"].required = False
        self.fields["dependency_values"].required = False

    @property
    def choice_variant_values(self):
        return " ".join(sorted(str(variant) for variant in self.choice_variants))

    @cached_property
    def dependency_candidates(self):
        """Fields of this event that can be depended on: everything with a fixed answer set, minus itself."""
        event = self.event or getattr(self.instance, "event", None)
        if event is None:
            return ExhibitionQuestion.objects.none()
        queryset = ExhibitionQuestion.objects.filter(
            event=event,
            variant__in=DEPENDENCY_PARENT_VARIANTS,
        ).prefetch_related("options")
        if self.instance.pk:
            queryset = queryset.exclude(pk=self.instance.pk)
        return queryset

    @property
    def dependency_value_map(self):
        """{question id: [{value, label}]} so the form can fill the value picker without a round trip."""
        return {
            str(question.pk): [
                {"value": value, "label": str(label)} for value, label in question.dependency_value_choices()
            ]
            for question in self.dependency_candidates
        }

    def clean_dependency_values(self):
        # The field is a MultiStringField rendered as a multi-select, so read every selected value.
        data = self.data
        if hasattr(data, "getlist"):
            return [value for value in data.getlist("dependency_values") if value]
        value = data.get("dependency_values") or []
        if isinstance(value, str):
            value = [value]
        return [item for item in value if item]

    def clean_dependency_question(self):
        dependency = value = self.cleaned_data.get("dependency_question")
        if not dependency:
            return None
        if dependency.variant not in DEPENDENCY_PARENT_VARIANTS:
            raise ValidationError(_("Only checkbox and choice fields can be used as a dependency."))
        seen = {self.instance.pk} if self.instance.pk else set()
        while dependency is not None:
            if dependency.pk in seen:
                raise ValidationError(_("Circular dependency between custom fields detected."))
            seen.add(dependency.pk)
            dependency = dependency.dependency_question
        return value

    def clean(self):
        cleaned_data = super().clean()
        dependency = cleaned_data.get("dependency_question")
        values = cleaned_data.get("dependency_values") or []
        if not dependency:
            cleaned_data["dependency_values"] = []
            return cleaned_data
        if not values:
            raise ValidationError({"dependency_values": [_("Please select at least one value.")]})
        allowed = {value for value, label in dependency.dependency_value_choices()}
        if not set(values) <= allowed:
            raise ValidationError({"dependency_values": [_("Select a valid value for the selected field.")]})
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        if self.event:
            instance.event = self.event
        if not instance.pk and self.event:
            max_position = ExhibitionQuestion.objects.filter(event=self.event).aggregate(Max("position"))[
                "position__max"
            ]
            instance.position = max((max_position or -1) + 1, len(REQUEST_DEFAULT_FIELD_KEYS))
        if commit:
            instance.save()
        return instance


class ExhibitorSocialLinkForm(forms.ModelForm):
    network = forms.ChoiceField(
        choices=(("", _("Choose social platform")),) + SOCIAL_LINK_CHOICES,
        required=False,
        label=_("Social platform"),
    )
    path = forms.CharField(
        required=False,
        label=_("Profile or path"),
    )

    class Meta:
        model = ExhibitorSocialLink
        fields = ["network", "url"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["url"].required = False
        self.fields["network"].widget.attrs.update({"class": "form-control"})
        self.fields["path"].widget.attrs.update(
            {
                "class": "form-control",
                "placeholder": _("Profile, handle, or full URL"),
            }
        )

        network = self.initial.get("network") or getattr(self.instance, "network", "")
        if network:
            self.initial["path"] = get_social_link_value(self.instance.url, network)

    def clean(self):
        cleaned_data = super().clean()
        network = cleaned_data.get("network", "")
        path = (cleaned_data.get("path") or "").strip()

        if self.cleaned_data.get("DELETE"):
            return cleaned_data

        if not network and not path:
            if self.has_changed():
                self.add_error(
                    "path",
                    _("Please enter a profile, handle, or URL or remove this row."),
                )
            cleaned_data["url"] = ""
            return cleaned_data

        if not network:
            self.add_error("network", _("Please choose a social platform."))
            return cleaned_data

        if not path:
            self.add_error("path", _("Please enter a profile, handle, or URL."))
            return cleaned_data

        cleaned_data["url"] = build_social_link_url(network, path)
        return cleaned_data

    def save(self, commit=True):
        self.instance.url = self.cleaned_data.get("url", "")
        self.instance.network = self.cleaned_data.get("network", "")
        return super().save(commit=commit)


class ExhibitorExtraLinkForm(forms.ModelForm):
    class Meta:
        model = ExhibitorExtraLink
        fields = ["label", "url"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["label"].widget.attrs.update(
            {
                "class": "form-control",
                "placeholder": _("Link label"),
            }
        )
        self.fields["url"].widget.attrs.update(
            {
                "class": "form-control",
                "placeholder": _("https://example.com"),
            }
        )

    def clean_url(self):
        url = self.cleaned_data.get("url") or ""
        return normalize_url_scheme(url)


class ExhibitionRequestSocialLinkForm(forms.ModelForm):
    network = forms.ChoiceField(
        choices=(("", _("Choose social platform")),) + SOCIAL_LINK_CHOICES,
        required=False,
        label=_("Social platform"),
    )
    path = forms.CharField(
        required=False,
        label=_("Profile or path"),
    )

    class Meta:
        model = ExhibitionRequestSocialLink
        fields = ["network", "url"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["url"].required = False
        self.fields["network"].widget.attrs.update({"class": "form-control"})
        self.fields["path"].widget.attrs.update(
            {
                "class": "form-control",
                "placeholder": _("Profile, handle, or full URL"),
            }
        )

        network = self.initial.get("network") or getattr(self.instance, "network", "")
        if network:
            self.initial["path"] = get_social_link_value(self.instance.url, network)

    def clean(self):
        cleaned_data = super().clean()
        network = cleaned_data.get("network", "")
        path = (cleaned_data.get("path") or "").strip()

        if self.cleaned_data.get("DELETE"):
            return cleaned_data

        if not network and not path:
            if self.has_changed():
                self.add_error(
                    "path",
                    _("Please enter a profile, handle, or URL or remove this row."),
                )
            cleaned_data["url"] = ""
            return cleaned_data

        if not network:
            self.add_error("network", _("Please choose a social platform."))
            return cleaned_data

        if not path:
            self.add_error("path", _("Please enter a profile, handle, or URL."))
            return cleaned_data

        cleaned_data["url"] = build_social_link_url(network, path)
        return cleaned_data

    def save(self, commit=True):
        self.instance.url = self.cleaned_data.get("url", "")
        self.instance.network = self.cleaned_data.get("network", "")
        return super().save(commit=commit)


class ExhibitionRequestExtraLinkForm(forms.ModelForm):
    class Meta:
        model = ExhibitionRequestExtraLink
        fields = ["label", "url"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["label"].widget.attrs.update(
            {
                "class": "form-control",
                "placeholder": _("Link label"),
            }
        )
        self.fields["url"].widget.attrs.update(
            {
                "class": "form-control",
                "placeholder": _("https://example.com"),
            }
        )

    def clean_url(self):
        url = self.cleaned_data.get("url") or ""
        return normalize_url_scheme(url)


ExhibitorSocialLinkFormSet = inlineformset_factory(
    ExhibitorInfo,
    ExhibitorSocialLink,
    form=ExhibitorSocialLinkForm,
    can_delete=True,
    extra=0,
)

ExhibitorExtraLinkFormSet = inlineformset_factory(
    ExhibitorInfo,
    ExhibitorExtraLink,
    form=ExhibitorExtraLinkForm,
    can_delete=True,
    extra=0,
)

ExhibitionRequestSocialLinkFormSet = inlineformset_factory(
    ExhibitionRequest,
    ExhibitionRequestSocialLink,
    form=ExhibitionRequestSocialLinkForm,
    can_delete=True,
    extra=0,
)

ExhibitionRequestExtraLinkFormSet = inlineformset_factory(
    ExhibitionRequest,
    ExhibitionRequestExtraLink,
    form=ExhibitionRequestExtraLinkForm,
    can_delete=True,
    extra=0,
)


def social_link_prefixes() -> dict[str, str]:
    return {key: spec.prefix for key, spec in SOCIAL_LINK_SPECS.items()}


class _EmailBodyEditorWidget(I18nEmailEditorWidget):
    """Seed each locale editor with rendered HTML so stored plain text keeps its line breaks."""

    def decompress(self, value):
        return [compile_email_body(item) if item else item for item in super().decompress(value)]


class _EmailBodyEditorTextarea(EmailEditorWidget):
    """Non-i18n counterpart of :class:`_EmailBodyEditorWidget`."""

    def format_value(self, value):
        return compile_email_body(value) if value else value


class ExhibitionEmailBodyFormField(I18nEmailBodyFormField):
    """Email body field whose editor is seeded with rendered HTML."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", _EmailBodyEditorWidget)
        super().__init__(*args, **kwargs)


def _is_html_empty(html: str) -> bool:
    """Check whether an HTML snippet contains no substantive text or media."""
    if not html:
        return True
    text = unescape(strip_tags(html)).replace("\xa0", " ").strip()
    if text:
        return False
    if "<img" in html.lower():
        return False
    return True


EMAIL_ATTACHMENT_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".jfif",
    ".gif",
    ".webp",
    ".svg",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
    ".pdf",
    ".txt",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".pages",
)


def email_attachment_field():
    """Optional file upload for composed emails, matching the Tickets composer's rules."""
    return CachedFileField(
        label=_("Attachment"),
        required=False,
        ext_whitelist=EMAIL_ATTACHMENT_EXTENSIONS,
        help_text=_(
            "Sending an attachment increases the chance of your email not arriving or being sorted into spam "
            "folders. We recommend only using PDFs of no more than 2 MB in size."
        ),
        max_size=django_settings.MAX_SIZE_CONFIG[SizeKey.UPLOAD_SIZE_OTHER],
    )


class ExhibitionEmailQueueForm(forms.ModelForm):
    """Edit a queued email's recipient / subject / body / schedule / attachment before sending."""

    def __init__(self, *args, **kwargs):
        self.event = kwargs.pop("event", None)
        hide_recipient = kwargs.pop("hide_recipient", False)
        super().__init__(*args, **kwargs)
        self.fields["attachment"] = email_attachment_field()
        self.initial.setdefault("attachment", self.instance.attachment)
        if hide_recipient:
            del self.fields["to_email"]
        if self.event:
            self.fields["scheduled_at"].widget.attrs["data-event-timezone"] = self.event.timezone

    class Meta:
        model = ExhibitionEmailQueue
        fields = ("to_email", "subject", "body", "scheduled_at")
        widgets = {
            "body": _EmailBodyEditorTextarea(attrs={"rows": 12}),
            "scheduled_at": HtmlDateTimeInput,
        }
        help_texts = {
            "scheduled_at": _(
                "Leave empty to keep this in the outbox until sent manually. Time is interpreted in the event timezone."
            ),
        }

    def clean_body(self):
        body = self.cleaned_data.get("body")
        if not body or _is_html_empty(body):
            raise forms.ValidationError(_("This field is required."))
        return body

    def clean_scheduled_at(self):
        scheduled_at = self.cleaned_data.get("scheduled_at")
        if scheduled_at and scheduled_at <= timezone.now():
            raise forms.ValidationError(_("The scheduled time must be in the future."))
        return scheduled_at


class OrganizationSelectWidget(SearchableSelectWidget):
    placeholder = _("No organizations selected")
    search_placeholder = _("Search by organization name or email…")
    empty_text = _("No organizations match your search.")


class ApplicationStateSelectWidget(SearchableSelectWidget):
    placeholder = _("Any state")
    search_placeholder = _("Search states…")
    empty_text = _("No states match your search.")


REQUEST_CHOICE_PREFIX = mail_helpers.REQUEST_CHOICE_PREFIX
PROFILE_CHOICE_PREFIX = mail_helpers.PROFILE_CHOICE_PREFIX


class ExhibitionComposeForm(forms.Form):
    """Compose a broadcast email to a filtered group of applicants, or to chosen organizations."""

    ORGANIZATION_TYPE_CHOICES = (
        ("", _("Exhibitors and sponsors")),
        ("exhibitor", _("Exhibitors only")),
        ("sponsor", _("Sponsors only")),
    )

    states = forms.MultipleChoiceField(
        label=_("Application state"),
        choices=[
            *((state.value, state.label) for state in ExhibitionRequestState if state != ExhibitionRequestState.DRAFT),
            (mail_helpers.VOUCHERS_NOT_ALL_USED, _("Vouchers sent – not all used")),
        ],
        widget=ApplicationStateSelectWidget,
        required=False,
        help_text=_("Leave empty to include every state."),
    )
    organization_type = forms.ChoiceField(
        label=_("Organization type"),
        choices=ORGANIZATION_TYPE_CHOICES,
        required=False,
    )
    sponsor_group = forms.ModelChoiceField(
        label=_("Sponsor group"),
        queryset=SponsorGroup.objects.none(),
        required=False,
        empty_label=_("Any sponsor group"),
    )
    organizations = forms.MultipleChoiceField(
        label=_("Send to specific organizations"),
        widget=OrganizationSelectWidget,
        required=False,
        help_text=_("When you select organizations here, the filters above are ignored."),
    )
    subject = I18nFormField(label=_("Subject"), widget=I18nTextInput, max_length=255)
    attachment = email_attachment_field()
    scheduled_at = forms.DateTimeField(
        label=_("Send at"),
        required=False,
        widget=HtmlDateTimeInput,
        help_text=_("Leave empty to send immediately or save to the outbox."),
    )

    def __init__(self, *args, **kwargs):
        self.event = kwargs.pop("event")
        single_recipient = kwargs.pop("single_recipient", False)
        show_emails = kwargs.pop("show_emails", True)
        # A draft may be saved half-written: subject, body and send time are only checked once it is queued.
        self.saving_draft = kwargs.pop("saving_draft", False)
        super().__init__(*args, **kwargs)
        self.fields["sponsor_group"].queryset = SponsorGroup.objects.filter(event=self.event).order_by("level", "pk")
        if single_recipient:
            for name in ("states", "organization_type", "sponsor_group", "organizations"):
                self.fields.pop(name)
        else:
            self.set_organization_choices(show_emails)
            submitted = self.data.getlist(self.add_prefix("states")) if hasattr(self.data, "getlist") else []
            chosen_states = [*(self.initial.get("states") or []), *submitted]
            if mail_helpers.VOUCHERS_NOT_ALL_USED not in chosen_states and not mail_helpers.event_uses_vouchers(
                self.event
            ):
                self.fields["states"].choices = [
                    choice
                    for choice in self.fields["states"].choices
                    if choice[0] != mail_helpers.VOUCHERS_NOT_ALL_USED
                ]
        self.fields["body"] = ExhibitionEmailBodyFormField(
            label=_("Body"),
            placeholders=mail_helpers.placeholder_names(self.event, mail_helpers.REQUEST_PLACEHOLDER_CONTEXT),
        )
        if self.saving_draft:
            for name in ("subject", "body"):
                # I18nFormField checks ``one_required``, captured from ``required`` at construction.
                self.fields[name].required = self.fields[name].one_required = False
        self.order_fields(
            [
                "states",
                "organization_type",
                "sponsor_group",
                "organizations",
                "subject",
                "body",
                "attachment",
                "scheduled_at",
            ]
        )
        locales = self.event.settings.get("locales")
        self.fields["subject"].widget.enabled_locales = locales
        self.fields["body"].widget.enabled_locales = locales
        self.fields["scheduled_at"].help_text = f"{self.fields['scheduled_at'].help_text} {get_tz_help(self.event)}"
        self.fields["scheduled_at"].widget.attrs.update(
            {
                "data-schedule-datetime": "1",
                "data-event-timezone": self.event.timezone,
            }
        )

    def clean_body(self):
        body = self.cleaned_data.get("body")
        if self.saving_draft:
            return body
        if not body:
            raise forms.ValidationError(_("This field is required."))
        if isinstance(body, LazyI18nString):
            data = body.data
            if isinstance(data, dict):
                has_content = any(not _is_html_empty(v) for v in data.values() if v)
                if not has_content:
                    raise forms.ValidationError(_("This field is required."))
            elif isinstance(data, str) and _is_html_empty(data):
                raise forms.ValidationError(_("This field is required."))
        elif isinstance(body, str) and _is_html_empty(body):
            raise forms.ValidationError(_("This field is required."))
        return body

    def clean_scheduled_at(self):
        scheduled_at = self.cleaned_data.get("scheduled_at")
        if scheduled_at and scheduled_at <= timezone.now() and not self.saving_draft:
            raise forms.ValidationError(_("The scheduled time must be in the future."))
        return scheduled_at

    def set_organization_choices(self, show_emails):
        """Offer every application plus the profiles organizers created without one."""
        entries = []
        for exhibition_request in mail_helpers.compose_recipients(self.event):
            email = (exhibition_request.email or "").strip() or exhibition_request.user.email
            state = exhibition_request.get_state_display()
            entries.append(
                (
                    f"{REQUEST_CHOICE_PREFIX}{exhibition_request.pk}",
                    localize_event_text(exhibition_request.name) or str(exhibition_request.name),
                    f"{email} · {state}" if show_emails else state,
                )
            )
        for profile in self.organizer_created_profiles():
            entries.append(
                (
                    f"{PROFILE_CHOICE_PREFIX}{profile.pk}",
                    localize_event_text(profile.name) or str(profile.name),
                    profile.email if show_emails else "",
                )
            )
        entries.sort(key=lambda entry: entry[1].lower())
        field = self.fields["organizations"]
        field.choices = [(value, label) for value, label, _detail in entries]
        field.widget.option_details = {value: detail for value, _label, detail in entries}

    def organizer_created_profiles(self):
        return mail_helpers.organizer_created_profiles(self.event)

    def recipients(self):
        """Applications and profiles to email: the chosen organizations, otherwise everyone matching the filters."""
        return mail_helpers.resolve_compose_recipients(
            self.event,
            organizations=self.cleaned_data.get("organizations") or (),
            states=self.cleaned_data["states"],
            organization_type=self.cleaned_data["organization_type"],
            sponsor_group=self.cleaned_data["sponsor_group"],
        )


class ExhibitionMailTemplatesForm(SettingsForm):
    """Editable lifecycle email templates, stored in ``event.settings``."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for role in mail_helpers.TEMPLATE_ROLES:
            default_subject, default_body = mail_helpers.default_template_initial(role, self.locales)
            # The panel heading already names the template, so the fields are not prefixed with it.
            self.fields[mail_helpers.subject_settings_key(role)] = I18nFormField(
                label=_("Subject"),
                required=False,
                widget=I18nTextInput,
                initial=default_subject,
                locales=self.locales,
            )
            self.fields[mail_helpers.body_settings_key(role)] = ExhibitionEmailBodyFormField(
                label=_("Body"),
                required=False,
                placeholders=mail_helpers.role_placeholder_names(self.obj, role),
                initial=default_body,
            )
            self.fields[mail_helpers.body_settings_key(role)].widget.enabled_locales = self.locales


class ExhibitionCustomEmailTemplateForm(I18nModelForm):
    """Organizer-defined email template, independent of the fixed lifecycle templates."""

    class Meta:
        model = ExhibitionCustomEmailTemplate
        localized_fields = "__all__"
        fields = ["name", "subject", "body"]
        widgets = {
            "subject": I18nTextInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        placeholder_names = mail_helpers.placeholder_names(self.event, mail_helpers.REQUEST_PLACEHOLDER_CONTEXT)
        self.fields["body"] = ExhibitionEmailBodyFormField(
            label=self.fields["body"].label,
            required=False,
            placeholders=placeholder_names,
        )
        if self.event:
            self.fields["body"].widget.enabled_locales = self.event.settings.get("locales")


class ExhibitionProductCategoryForm(I18nModelForm):
    """A grouping for exhibition products, laid out like the Tickets category form."""

    class Meta:
        model = ExhibitionProductCategory
        localized_fields = "__all__"
        fields = ["name", "internal_name", "description", "is_addon"]

    def clean(self):
        cleaned = super().clean()
        if (
            self.instance.pk
            and cleaned.get("is_addon")
            and ExhibitionProductVariation.objects.filter(product__category=self.instance, active=True).exists()
        ):
            self.add_error(
                "is_addon",
                _("Categories containing products with active variations cannot be marked as add-on categories."),
            )
        return cleaned


class ExhibitionProductVariationsFormSet(I18nFormSet):
    title = _("Variations")

    def __init__(self, *args, event=None, **kwargs):
        if event is not None:
            kwargs["event"] = event
        super().__init__(*args, **kwargs)

    def _construct_form(self, i, **kwargs):
        kwargs["event"] = self.event
        return super()._construct_form(i, **kwargs)

    def _should_delete_form(self, form):
        should_delete = super()._should_delete_form(form)
        if should_delete and form.instance.pk and form.instance.order_positions.exists():
            form._delete_fail = True
            return False
        return should_delete

    def clean(self):
        super().clean()
        for form in self.forms:
            if getattr(form, "_delete_fail", False):
                form.fields["DELETE"].initial = False
                form.fields["DELETE"].disabled = True
                raise ValidationError(
                    _(
                        'The variation "%(variation)s" cannot be deleted because it has already been ordered. '
                        "Please set it as inactive instead."
                    )
                    % {"variation": form.instance}
                )


class ExhibitionProductVariationForm(I18nModelForm):
    class Meta:
        model = ExhibitionProductVariation
        localized_fields = "__all__"
        fields = [
            "value",
            "active",
            "price",
            "original_price",
            "available_from",
            "available_until",
            "description",
        ]
        field_classes = {
            "available_from": SplitDateTimeField,
            "available_until": SplitDateTimeField,
        }
        widgets = {
            "available_from": SplitDateTimePickerWidget(),
            "available_until": SplitDateTimePickerWidget(),
        }

    def __init__(self, *args, event=None, **kwargs):
        if event is not None:
            kwargs["event"] = event
        super().__init__(*args, **kwargs)
        if self.event:
            currency = get_exhibition_currency(self.event)
            change_decimal_field(self.fields["price"], currency)
            change_decimal_field(self.fields["original_price"], currency)
            self.fields["available_until"].help_text = _(
                "After this time the variation can no longer be bought. Event time zone (%(tz)s)."
            ) % {"tz": self.event.settings.timezone}
        self.fields["price"].required = False
        self.fields["original_price"].required = False
        self.fields["available_from"].required = False
        self.fields["available_until"].required = False

    def clean_price(self):
        price = self.cleaned_data.get("price")
        if price is not None and price < 0:
            raise ValidationError(_("The price must not be negative."))
        return price

    def clean_original_price(self):
        original_price = self.cleaned_data.get("original_price")
        if original_price is not None and original_price < 0:
            raise ValidationError(_("The price must not be negative."))
        return original_price

    def clean(self):
        cleaned_data = super().clean()
        available_from = cleaned_data.get("available_from")
        available_until = cleaned_data.get("available_until")
        if available_from and available_until and available_until < available_from:
            self.add_error("available_until", _("The end of the sales period must be after its start."))
        return cleaned_data


class ExhibitionProductAddOnsFormSet(I18nFormSet):
    title = _("Add-ons")

    def __init__(self, *args, event=None, **kwargs):
        if event is not None:
            kwargs["event"] = event
        super().__init__(*args, **kwargs)

    def _construct_form(self, i, **kwargs):
        kwargs["event"] = self.event
        return super()._construct_form(i, **kwargs)

    def clean(self):
        super().clean()
        categories = set()
        for i in range(0, self.total_form_count()):
            form = self.forms[i]
            if self.can_delete and self._should_delete_form(form):
                continue
            if "addon_category" in form.cleaned_data:
                category = form.cleaned_data["addon_category"]
                if category:
                    if category.pk in categories:
                        raise ValidationError(_("You added the same add-on category twice."))
                    categories.add(category.pk)


class ExhibitionProductAddOnForm(I18nModelForm):
    class Meta:
        model = ExhibitionProductAddOn
        localized_fields = "__all__"
        fields = [
            "addon_category",
            "min_count",
            "max_count",
            "price_included",
            "multi_allowed",
        ]
        help_texts = {
            "min_count": _(
                "Be aware that setting a minimal number makes it impossible to buy this product if all "
                "available add-ons are sold out."
            )
        }

    def __init__(self, *args, event=None, **kwargs):
        if event is not None:
            kwargs["event"] = event
        elif kwargs.get("instance") and getattr(kwargs["instance"], "base_product_id", None):
            kwargs.setdefault("event", kwargs["instance"].base_product.event)
        super().__init__(*args, **kwargs)
        if self.event:
            self.fields["addon_category"].queryset = ExhibitionProductCategory.objects.filter(event=self.event)

    def clean(self):
        cleaned = super().clean()
        category = cleaned.get("addon_category")
        # Category uniqueness across rules is checked on the formset. Do not call
        # clean_categories here: swapping two existing categories would fail against
        # the still-persisted sibling before save_addons finishes the swap.
        if category and self.event and category.event_id != self.event.pk:
            raise ValidationError(_("The add-on's category must belong to the same event as the product."))
        return cleaned


def effective_free_price_min(price, free_price_min):
    """Match checkout pricing: minimum is the higher of product price and configured minimum."""
    if price is None and free_price_min is None:
        return None
    if free_price_min is None:
        return price
    if price is None:
        return free_price_min
    return max(price, free_price_min)


def clean_free_price_bounds(cleaned_data, form=None):
    """Clear or validate free-price min/max; effective minimum matches checkout pricing."""
    if not cleaned_data.get("free_price"):
        cleaned_data["free_price_min"] = None
        cleaned_data["free_price_max"] = None
        return

    errors = {}
    free_price_min = cleaned_data.get("free_price_min")
    if free_price_min is not None and free_price_min < 0:
        msg = _("The minimum price must not be negative.")
        if form is not None:
            form.add_error("free_price_min", msg)
        else:
            errors["free_price_min"] = [msg]

    free_price_max = cleaned_data.get("free_price_max")
    if free_price_max is not None and free_price_max < 0:
        msg = _("The maximum price must not be negative.")
        if form is not None:
            form.add_error("free_price_max", msg)
        else:
            errors["free_price_max"] = [msg]

    effective_min = effective_free_price_min(
        cleaned_data.get("price"),
        cleaned_data.get("free_price_min"),
    )
    if effective_min is not None and free_price_max is not None and effective_min > free_price_max:
        msg = _(
            "Maximum price must be greater than or equal to the effective minimum "
            "(the higher of the product price and the minimum price, if set)."
        )
        if form is not None:
            form.add_error("free_price_max", msg)
        else:
            errors.setdefault("free_price_max", []).append(msg)

    if errors:
        raise ValidationError(errors)


class ExhibitionProductForm(I18nModelForm):
    """An exhibition or sponsorship package, laid out like the Tickets product form."""

    picture = ExtFileField(
        label=_("Product picture"),
        ext_whitelist=(".png", ".jpg", ".gif", ".jpeg", ".webp"),
        max_size=django_settings.MAX_SIZE_CONFIG[SizeKey.UPLOAD_SIZE_IMAGE],
        required=False,
        help_text=_("Upload a product image. The image will be automatically optimized on save (max 1000 px wide)."),
    )

    class Meta:
        model = ExhibitionProduct
        localized_fields = "__all__"
        fields = [
            "name",
            "description",
            "picture",
            "category",
            "purpose",
            "includes_booth",
            "price",
            "free_price",
            "free_price_min",
            "free_price_max",
            "original_price",
            "active",
            "available_from",
            "available_until",
            "min_per_order",
            "max_per_order",
            "require_approval",
            "allow_waitinglist",
            "start_next_variation_on_sellout",
        ]
        field_classes = {
            "available_from": SplitDateTimeField,
            "available_until": SplitDateTimeField,
        }
        widgets = {
            "purpose": forms.Select(attrs={"data-exhibition-product-purpose": ""}),
            "includes_booth": forms.CheckboxInput(attrs={"data-exhibition-product-booth": ""}),
            "available_from": SplitDateTimePickerWidget(),
            "available_until": SplitDateTimePickerWidget(attrs={"data-date-after": "#id_available_from_0"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["picture"].max_size = django_settings.MAX_SIZE_CONFIG[SizeKey.UPLOAD_SIZE_IMAGE]
        self.fields["picture"].widget.attrs["data-eventyay-file-wrapper"] = "disabled"
        self.fields["picture"].widget.attrs["data-event-settings-image-tools"] = "enabled"
        currency = get_exhibition_currency(self.event)
        change_decimal_field(self.fields["price"], currency)
        change_decimal_field(self.fields["free_price_min"], currency)
        change_decimal_field(self.fields["free_price_max"], currency)
        change_decimal_field(self.fields["original_price"], currency)
        self.fields["category"].queryset = ExhibitionProductCategory.objects.filter(event=self.event)
        self.fields["category"].empty_label = _("No category")

    def clean_picture(self):
        picture = self.cleaned_data.get("picture")
        if not isinstance(picture, UploadedFile):
            return picture
        validate_image(picture)
        try:
            optimized = optimize_uploaded_image(picture, "picture", self.picture_crop_box())
        except (ValueError, OSError) as exc:
            raise ValidationError(_("This image could not be processed. Please upload a different file.")) from exc
        return SimpleUploadedFile(
            f"{Path(picture.name).stem}.{optimized.optimized_ext}",
            optimized.optimized.read(),
            content_type=f"image/{optimized.optimized_ext}",
        )

    def picture_crop_box(self):
        # Core's product cropper supplies coordinates of the EXIF-oriented image.
        prefix = self.add_prefix("picture")
        try:
            x, y, width, height = (int(float(self.data.get(f"{prefix}_crop_{key}"))) for key in ("x", "y", "w", "h"))
        except (TypeError, ValueError, OverflowError):
            return None
        if x >= 0 and y >= 0 and 0 < width <= 10000 and 0 < height <= 10000:
            return x, y, x + width, y + height
        return None

    def save(self, commit=True):
        previous_name = ""
        if commit and self.instance.pk:
            # Read the persisted value, not the instance changed by form validation.
            previous_name = (
                ExhibitionProduct.objects.filter(pk=self.instance.pk).values_list("picture", flat=True).first()
            )
            if "picture" not in self.changed_data:
                self.instance.picture = previous_name
        instance = super().save(commit=commit)
        if commit and previous_name and previous_name != instance.picture.name:
            storage = instance.picture.storage
            transaction.on_commit(lambda: delete_product_picture(storage, previous_name), robust=True)
        return instance

    def clean_price(self):
        price = self.cleaned_data.get("price")
        if price is not None and price < 0:
            raise ValidationError(_("The price must not be negative."))
        return price

    def clean_original_price(self):
        original_price = self.cleaned_data.get("original_price")
        if original_price is not None and original_price < 0:
            raise ValidationError(_("The price must not be negative."))
        return original_price

    def clean(self):
        cleaned_data = super().clean()
        clean_free_price_bounds(cleaned_data, form=self)
        available_from = cleaned_data.get("available_from")
        available_until = cleaned_data.get("available_until")
        if available_from and available_until and available_until < available_from:
            self.add_error("available_until", _("The end of the sales period must be after its start."))
        min_per_order = cleaned_data.get("min_per_order")
        max_per_order = cleaned_data.get("max_per_order")
        if min_per_order and max_per_order and min_per_order > max_per_order:
            self.add_error(
                "max_per_order",
                _("The maximum number per order can not be lower than the minimum number per order."),
            )
        drops_booth = cleaned_data.get("purpose") == ExhibitionProductPurpose.SPONSORSHIP and not cleaned_data.get(
            "includes_booth"
        )
        if drops_booth and self.instance.pk:
            booth_quotas = {
                quota.pk: quota
                for quota in list(self.instance.quotas.filter(booth_capacity=True))
                + list(
                    ExhibitionQuota.objects.filter(
                        booth_capacity=True,
                        variations__product=self.instance,
                    )
                )
            }
            if booth_quotas:
                self.add_error(
                    "includes_booth",
                    _("This product is on the booth capacity quota {quotas}. Remove it from there first.").format(
                        quotas=", ".join(quota.name for quota in booth_quotas.values())
                    ),
                )
        return cleaned_data


class ExhibitionQuotaSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if value and value.instance.booth_capacity:
            option["attrs"]["data-booth-capacity"] = "true"
        return option


class ExhibitionProductCreateForm(ExhibitionProductForm):
    NO_QUOTA = "none"
    EXISTING_QUOTA = "existing"
    NEW_QUOTA = "new"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        quotas = ExhibitionQuota.objects.filter(event=self.event)
        choices = [(self.NO_QUOTA, _("Do not add to a quota now"))]
        if quotas.exists():
            choices.append((self.EXISTING_QUOTA, _("Add product to an existing quota")))
        choices.append((self.NEW_QUOTA, _("Create a new quota for this product")))
        self.fields["quota_option"] = forms.ChoiceField(
            label=_("Quota options"),
            widget=forms.RadioSelect,
            choices=choices,
            initial=self.NO_QUOTA,
            required=False,
        )
        self.fields["quota_add_existing"] = forms.ModelChoiceField(
            label=_("Add to existing quota"),
            queryset=quotas,
            widget=ExhibitionQuotaSelect,
            required=False,
        )
        self.fields["quota_add_new_name"] = forms.CharField(
            label=_("Name"),
            max_length=200,
            required=False,
            widget=forms.TextInput(attrs={"placeholder": _("New quota name")}),
        )
        self.fields["quota_add_new_size"] = forms.IntegerField(
            label=_("Total capacity"),
            min_value=0,
            max_value=2147483647,
            help_text=_("Leave empty for an unlimited number of sales."),
            required=False,
        )
        self.fields["quota_add_new_booth_capacity"] = forms.BooleanField(
            label=_("Booth capacity"),
            help_text=_("Only products including an exhibition booth can use a booth capacity quota."),
            required=False,
        )

    def includes_booth_for_quota(self):
        return self.cleaned_data.get("purpose") == ExhibitionProductPurpose.EXHIBITION or self.cleaned_data.get(
            "includes_booth"
        )

    def validate_existing_quota(self, quota):
        """Repeat this check after locking the existing quota, before saving the product."""
        if quota is None:
            self.add_error("quota_add_existing", _("Please select an existing quota."))
            return False
        if quota.booth_capacity and not self.includes_booth_for_quota():
            self.add_error(
                "quota_add_existing", _("A booth capacity quota can only hold products that include a booth.")
            )
            return False
        return True

    def clean(self):
        cleaned_data = super().clean()
        option = cleaned_data.get("quota_option")
        if option == self.EXISTING_QUOTA:
            self.validate_existing_quota(cleaned_data.get("quota_add_existing"))
        elif option == self.NEW_QUOTA:
            if not cleaned_data.get("quota_add_new_name"):
                self.add_error("quota_add_new_name", _("Quota name is required."))
            if cleaned_data.get("quota_add_new_booth_capacity") and not self.includes_booth_for_quota():
                self.add_error(
                    "quota_add_new_booth_capacity",
                    _("A booth capacity quota can only hold products that include a booth."),
                )
        return cleaned_data


class ExhibitionWaitingListForm(forms.ModelForm):
    class Meta:
        model = ExhibitionWaitingListEntry
        fields = ("name", "email")

    def __init__(self, *args, **kwargs):
        self.event = kwargs.pop("event")
        super().__init__(*args, **kwargs)
        self.fields["name"].required = False
        self.fields["email"].widget.attrs["placeholder"] = _("you@example.com")

    def clean(self):
        cleaned = super().clean()
        email = cleaned.get("email")
        if email and self.instance.product_id:
            try:
                ExhibitionWaitingListEntry.clean_duplicate(email, self.instance.product, self.instance.pk)
            except ValidationError as exc:
                self.add_error("email", exc)
        return cleaned


class ExhibitionWaitingListSettingsForm(forms.ModelForm):
    class Meta:
        model = ExhibitorSettings
        fields = ("waiting_list_enabled", "waiting_list_auto", "waiting_list_hours")


class ExhibitionOrderMarkPaidForm(forms.Form):
    payment_reference = forms.CharField(
        label=_("Payment reference"),
        help_text=_("For example the reference of the bank transfer you received."),
        max_length=255,
        required=False,
    )
    send_email = forms.BooleanField(
        label=_("Send the order confirmation email to the buyer"),
        initial=True,
        required=False,
    )


class ExhibitionOrderProductsForm(forms.Form):
    """The products and variations an organiser books, whether or not they are on public sale, with how many."""

    def __init__(self, *args, event, **kwargs):
        super().__init__(*args, **kwargs)
        self.event = event
        has_active_variation = ExhibitionProductVariation.objects.filter(product=OuterRef("pk"), active=True)
        self.products = list(
            ExhibitionProduct.objects.filter(event=event)
            .annotate(_has_active_variation=Exists(has_active_variation))
            .filter(_has_active_variation=False)
            .in_sales_order()
        )
        currency = get_exhibition_currency(event)
        self.variations = list(
            ExhibitionProductVariation.objects.filter(product__event=event, active=True)
            .select_related("product")
            .order_by("product__position", "product_id", "position", "id")
        )
        for product in self.products:
            self.fields[self.quantity_field_name(product)] = self.quantity_field(
                f"{product} ({money_filter(product.price, currency)})", product
            )
        for variation in self.variations:
            self.fields[self.variation_quantity_field_name(variation)] = self.quantity_field(
                f"{variation.product} – {variation} ({money_filter(variation.display_price, currency)})",
                variation.product,
            )

    @staticmethod
    def quantity_field(label, product):
        return forms.IntegerField(
            label=label,
            min_value=0,
            max_value=product.effective_max_per_order,
            required=False,
            widget=forms.NumberInput(attrs={"placeholder": "0"}),
        )

    @staticmethod
    def quantity_field_name(product):
        return f"quantity_{product.pk}"

    @staticmethod
    def variation_quantity_field_name(variation):
        return f"variation_quantity_{variation.pk}"

    @classmethod
    def is_submitted(cls, data):
        """Whether ``data`` carries a choice, from the quantity inputs or the chosen products and variations lists."""
        return (
            "products" in data
            or "variations" in data
            or any(key.startswith(("quantity_", "variation_quantity_")) for key in data)
        )

    def clean(self):
        cleaned_data = super().clean()
        chosen = {}
        getlist = self.data.getlist if hasattr(self.data, "getlist") else lambda _key: []
        options = [(product, None, "products", self.quantity_field_name(product)) for product in self.products] + [
            (variation.product, variation, "variations", self.variation_quantity_field_name(variation))
            for variation in self.variations
        ]
        for list_name, objects in (("products", self.products), ("variations", self.variations)):
            known = {str(obj.pk) for obj in objects}
            if any(pk not in known for pk in getlist(list_name)):
                raise ValidationError(_("One of the selected products does not exist."))
        for product, variation, list_name, field_name in options:
            obj = variation or product
            count = getlist(list_name).count(str(obj.pk)) + (cleaned_data.get(field_name) or 0)
            if count:
                chosen[(product, variation)] = count
        if not chosen:
            raise ValidationError(_("Please select at least one product or variation."))
        units_per_product = Counter()
        for (product, _variation), count in chosen.items():
            units_per_product[product] += count
        limit_errors = [
            str(error) for product, count in units_per_product.items() if (error := product.order_limit_error(count))
        ]
        # The platform limit only applies to buyers, as in Tickets.
        if size_error := order_size_error(units_per_product.total(), apply_platform_limit=False):
            limit_errors.insert(0, str(size_error))
        if limit_errors:
            raise ValidationError(limit_errors)
        line_items = [item for item, count in chosen.items() for _unit in range(count)]
        cleaned_data["line_products"] = [product for product, _variation in line_items]
        cleaned_data["line_variations"] = [variation for _product, variation in line_items]
        return cleaned_data


class ExhibitionOrderPricesForm(forms.Form):
    """Organisers may override the price of a free-price product without public bounds."""

    currency = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, event, line_items, **kwargs):
        super().__init__(*args, **kwargs)
        self.current_currency = get_exhibition_currency(event)
        self.fields["currency"].initial = self.current_currency
        self.price_keys = []
        for product, variation in line_items:
            key = f"price_{product.pk}_{variation.pk}" if variation else f"price_{product.pk}"
            self.price_keys.append(key if product.free_price else None)
            if product.free_price:
                label = f"{product} – {variation}" if variation else str(product)
                self.fields[key] = forms.DecimalField(
                    label=label,
                    min_value=0,
                    max_digits=13,
                    decimal_places=2,
                    required=False,
                    initial=variation.display_price if variation else product.price,
                )
                change_decimal_field(self.fields[key], self.current_currency)

    def clean_currency(self):
        currency = self.cleaned_data["currency"]
        if currency != self.current_currency:
            raise ValidationError(_("The exhibition currency has changed. Please review your selection."))
        return currency

    def refresh_currency_for_retry(self, currency):
        """Keep bound prices/errors, but render a fresh hidden token for explicit review."""
        self.data = self.data.copy()
        self.data[self.add_prefix("currency")] = currency
        self.current_currency = currency
        self.fields["currency"].initial = currency

    @property
    def prices(self):
        return [self.cleaned_data.get(key) if key else None for key in self.price_keys]


class ExhibitionOrderBookingForm(forms.Form):
    """How an organiser-created order stands on payment, and whether its buyer is emailed."""

    PAID = "paid"
    PENDING = "pending"

    payment_status = forms.ChoiceField(
        label=_("Payment status"),
        choices=(
            (PAID, _("Paid, or nothing to pay")),
            (PENDING, _("Pending, the buyer still has to pay")),
        ),
        initial=PAID,
        widget=forms.RadioSelect,
    )
    payment_provider = forms.ChoiceField(label=_("Payment method"), required=False)
    payment_reference = forms.CharField(
        label=_("Payment reference"),
        help_text=_("For example the reference of the bank transfer you received."),
        max_length=255,
        required=False,
    )
    send_email = forms.BooleanField(
        label=_("Send the order email to the buyer"),
        help_text=_("The confirmation for a paid order, or the order with payment details for a pending one."),
        initial=True,
        required=False,
    )

    def __init__(self, *args, event, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["payment_provider"].choices = [("", "—")] + [
            (identifier, provider.public_name) for identifier, provider in usable_payment_providers(event).items()
        ]

    @property
    def paid(self):
        return self.cleaned_data["payment_status"] == self.PAID


class ExhibitionQuotaForm(I18nModelForm):
    class Meta:
        model = ExhibitionQuota
        fields = ["name", "size", "booth_capacity", "products", "variations"]
        widgets = {
            "products": forms.CheckboxSelectMultiple,
            "variations": forms.CheckboxSelectMultiple,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["products"].queryset = ExhibitionProduct.objects.filter(event=self.event).in_sales_order()
        self.fields["variations"].queryset = (
            ExhibitionProductVariation.objects.filter(product__event=self.event)
            .select_related("product")
            .order_by("product__position", "product_id", "position", "id")
        )
        self.fields["variations"].label_from_instance = lambda variation: f"{variation.product} – {variation}"
        self.fields["variations"].help_text = _(
            "For products with variations, select the variations this quota applies to. "
            "Products without variations are selected in the products list above."
        )

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("booth_capacity"):
            without_booth = [product for product in cleaned_data.get("products") or [] if not product.includes_booth]
            variation_products = [
                variation.product
                for variation in cleaned_data.get("variations") or []
                if not variation.product.includes_booth
            ]
            without_booth = list({*without_booth, *variation_products})
            if without_booth:
                self.add_error(
                    "products",
                    _("A booth capacity quota can only hold products that include a booth. Remove {products}.").format(
                        products=", ".join(str(product) for product in without_booth)
                    ),
                )
        return cleaned_data


class ExhibitionOrderQuestionForm(ExhibitionQuestionForm):
    """A custom order form field, asked to buyers of the products it is assigned to."""

    class Meta(ExhibitionQuestionForm.Meta):
        model = ExhibitionOrderQuestion
        fields = ExhibitionQuestionForm.Meta.fields[:-1] + ["products", "active"]
        labels = {**ExhibitionQuestionForm.Meta.labels, "products": _("Products")}
        widgets = {**ExhibitionQuestionForm.Meta.widgets, "products": forms.CheckboxSelectMultiple}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["products"].queryset = ExhibitionProduct.objects.filter(event=self.event).in_sales_order()

    @cached_property
    def dependency_candidates(self):
        queryset = ExhibitionOrderQuestion.objects.filter(
            event=self.event,
            variant__in=DEPENDENCY_PARENT_VARIANTS,
        ).prefetch_related("options")
        if self.instance.pk:
            queryset = queryset.exclude(pk=self.instance.pk)
        return queryset

    def save(self, commit=True):
        instance = super(ExhibitionQuestionForm, self).save(commit=False)
        instance.event = self.event
        if not instance.pk:
            settings = ExhibitorSettings.objects.filter(event=self.event).first() or ExhibitorSettings(event=self.event)
            last_question = ExhibitionOrderQuestion.objects.filter(event=self.event).aggregate(Max("position"))[
                "position__max"
            ]
            last_field = max(field["position"] for field in settings.normalized_order_field_settings)
            instance.position = max(last_field, -1 if last_question is None else last_question) + 1
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class ExhibitionOrderQuestionOptionForm(ExhibitionQuestionOptionForm):
    class Meta(ExhibitionQuestionOptionForm.Meta):
        model = ExhibitionOrderQuestionOption


ExhibitionOrderQuestionOptionFormSet = inlineformset_factory(
    ExhibitionOrderQuestion,
    ExhibitionOrderQuestionOption,
    form=ExhibitionOrderQuestionOptionForm,
    formset=BaseExhibitionQuestionOptionFormSet,
    can_order=True,
    can_delete=True,
    extra=0,
)


class ExhibitionOrderForm(ExhibitionQuestionFieldsMixin, forms.Form):
    """What buyers fill in when they order: the active customer fields and the custom fields of their products."""

    required_css_class = "required"

    def __init__(self, *args, event, products, **kwargs):
        super().__init__(*args, **kwargs)
        settings = ExhibitorSettings.objects.filter(event=event).first() or ExhibitorSettings(event=event)
        positions = []
        for field in settings.normalized_order_field_settings:
            if field["active"]:
                self.fields[field["key"]] = self.customer_field(field)
                positions.append((field["position"], 0, field["key"]))
        for question in order_questions_for(list(products)):
            field = self.get_exhibition_question_field(question=question, answer=None, readonly=False)
            field.question = question
            field.answer = None
            self.apply_question_dependency(field, question)
            self.fields[f"question_{question.pk}"] = field
            positions.append((question.position, 1, f"question_{question.pk}"))
        self.order_fields([name for position, kind, name in sorted(positions)])

    @staticmethod
    def customer_field(field):
        options = {"label": field["label"], "required": field["required"]}
        if field["key"] == "email":
            return forms.EmailField(**options)
        if field["key"] == "website":
            return forms.URLField(max_length=200, **options)
        if field["key"] == "billing_address":
            return forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), **options)
        if field["key"] in ("phone", "vat_id"):
            return forms.CharField(max_length=64, **options)
        return forms.CharField(max_length=255, **options)

    def order_details(self):
        """The customer field answers, ready to pass to ``place_exhibition_order``."""
        return {key: self.cleaned_data.get(key) or "" for key in ORDER_DEFAULT_FIELD_KEYS if key in self.fields}

    def new_exhibition_answer(self, owner, question):
        return ExhibitionOrderAnswer(order=owner, question=question)


class ExhibitorInvitationPasswordForm(RecoverForm):
    """The Talks set-password form, with both fields required."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.required = True
