import os
import secrets
import string
import uuid
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.template.defaultfilters import floatformat
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.functional import cached_property
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django_countries import Countries
from eventyay.base.banlist import banned
from eventyay.base.decimal import round_decimal
from eventyay.base.models import Device, Event, Voucher
from eventyay.base.models.base import LoggedModel
from eventyay.base.models.fields import MultiStringField
from eventyay.base.models.tax import TaxedPrice
from eventyay.base.settings import GlobalSettingsObject
from eventyay.common.utils.language import localize_event_text
from i18nfield.fields import I18nCharField, I18nTextField
from i18nfield.strings import LazyI18nString

from .social_links import SOCIAL_LINK_CHOICES, get_social_link_spec


def generate_key():
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(8))


def generate_call_secret():
    return secrets.token_urlsafe(24)


def generate_order_secret():
    alphabet = string.ascii_lowercase + string.digits
    return get_random_string(length=32, allowed_chars=alphabet)


def generate_request_code():
    alphabet = string.ascii_uppercase + string.digits
    return get_random_string(length=12, allowed_chars=alphabet)


generate_proposal_code = generate_request_code


def normalize_booth_number(value):
    """Booth numbers are organizer-typed; a blank one means no booth yet and is stored as NULL."""
    return (value or "").strip() or None


def get_next_sponsor_group_level(event):
    if not event:
        return 1
    return (SponsorGroup.objects.filter(event=event).aggregate(max_level=Max("level")).get("max_level") or 0) + 1


def get_next_exhibitor_position(event):
    if not event:
        return 0
    max_position = (
        ExhibitorInfo.objects.filter(event=event, is_exhibitor=True)
        .aggregate(value=Max("exhibitor_position"))
        .get("value")
    )
    return (max_position if max_position is not None else -1) + 1


def get_next_sponsor_position(event, sponsor_group):
    if not event:
        return 0
    max_position = (
        ExhibitorInfo.objects.filter(event=event, is_sponsor=True, sponsor_group=sponsor_group)
        .aggregate(value=Max("sponsor_position"))
        .get("value")
    )
    return (max_position if max_position is not None else -1) + 1


ORGANIZATION_FOLDER_MAX_LENGTH = 40


def organization_folder_name(instance):
    """A short, path-safe folder name for an organization's files, so long names stay within the file field limit."""
    name = instance.name
    if isinstance(name, LazyI18nString):
        event = getattr(instance, "event", None)
        locale = getattr(event, "locale", None) if event is not None else None
        name = name.localize(locale) if locale else str(name)
    folder = slugify(str(name or ""), allow_unicode=True)[:ORGANIZATION_FOLDER_MAX_LENGTH].strip("-_")
    return folder or "organization"


def exhibitor_logo_path(instance, filename):
    return os.path.join("exhibitors", "logos", organization_folder_name(instance), filename)


def exhibitor_banner_path(instance, filename):
    return os.path.join("exhibitors", "banners", organization_folder_name(instance), filename)


exhibitor_header_image_path = exhibitor_banner_path


def exhibitor_slides_path(instance, filename):
    return os.path.join("exhibitors", "slides", organization_folder_name(instance), filename)


LAYOUT_IMAGE_EXTENSIONS = ("png", "jpg", "jpeg", "webp")


def exhibition_layout_path(instance, filename):
    return os.path.join("exhibitors", "layouts", str(instance.event_id), filename)


def exhibition_product_picture_path(instance, filename):
    """Use a public, unique name, independent of translated product names."""
    return os.path.join(
        "pub",
        instance.event.organizer.slug,
        instance.event.slug,
        f"exhibition-product-{uuid.uuid4().hex}{os.path.splitext(filename)[1].lower()}",
    )


def request_file_path(instance, filename, file_type):
    code = instance.code or "new"
    return os.path.join("exhibition-requests", str(code), file_type, filename)


def request_logo_path(instance, filename):
    return request_file_path(instance, filename, "logos")


proposal_logo_path = request_logo_path


def request_banner_path(instance, filename):
    return request_file_path(instance, filename, "banners")


proposal_header_image_path = request_banner_path


def exhibition_answer_path(instance, filename):
    code = instance.exhibition_request.code or "new"
    return os.path.join("exhibition-requests", str(code), "answers", str(instance.question_id), filename)


def exhibition_order_answer_path(instance, filename):
    return os.path.join("exhibition-orders", str(instance.order.code), "answers", str(instance.question_id), filename)


def request_slides_path(instance, filename):
    return request_file_path(instance, filename, "slides")


proposal_slides_path = request_slides_path


LOCKED_FIELD_NOTICE = _(
    "This field is required for the exhibitor profile to display on the public event page and cannot be removed."
)

BANNER_FIELD_NOTICE = _(
    "This field is always offered on the form and cannot be removed. It is optional unless you make it "
    "required: without a banner, the public pages stand the logo in."
)

LOGO_HELP_TEXT = _("PNG, JPG or WebP, up to 10 MB. A square image of at least 400 × 400 pixels works best.")

BANNER_HELP_TEXT = _("PNG, JPG or WebP, up to 10 MB. A wide image of at least 1200 × 400 pixels works best.")

REQUEST_DEFAULT_FIELDS = (
    {
        "key": "name",
        "label": _("Organization name"),
        "active": True,
        "required": True,
        "active_locked": True,
        "required_locked": True,
    },
    {"key": "description", "label": _("Organization description"), "active": True},
    {"key": "email", "label": _("Contact email"), "active": False},
    {"key": "url", "label": _("Organization website"), "active": False},
    {"key": "contact_url", "label": _("Contact page URL"), "active": False},
    {"key": "video_url", "label": _("Promotional video URL"), "active": False},
    {"key": "slides", "label": _("Promotional slides"), "active": False},
    {
        "key": "logo",
        "label": _("Logo"),
        "help_text": LOGO_HELP_TEXT,
        "lock_notice": LOCKED_FIELD_NOTICE,
        "active": True,
        "required": True,
        "active_locked": True,
        "required_locked": True,
    },
    {
        "key": "banner",
        "label": _("Exhibition banner"),
        "help_text": BANNER_HELP_TEXT,
        "lock_notice": BANNER_FIELD_NOTICE,
        "active": True,
        "active_locked": True,
    },
    {"key": "booth_name", "label": _("Preferred booth name"), "active": False},
    {
        "key": "notes",
        "label": _("Message to the organizers"),
        "active": False,
    },
    {
        "key": "social_links",
        "label": _("Social media"),
        "active": False,
    },
    {
        "key": "extra_links",
        "label": _("Extra links"),
        "active": False,
    },
)


REQUEST_DEFAULT_FIELD_KEYS = tuple(field["key"] for field in REQUEST_DEFAULT_FIELDS)

REQUEST_FORMSET_FIELD_KEYS = ("social_links", "extra_links")


def default_request_field_settings():
    return {
        field["key"]: {
            "active": field.get("active", True),
            "required": field.get("required", False),
            "position": index,
            "label": None,
            "help_text": None,
        }
        for index, field in enumerate(REQUEST_DEFAULT_FIELDS)
    }


default_proposal_field_settings = default_request_field_settings


def storable_request_field_settings(normalized):
    """Strip the derived keys added by normalization so only raw overrides are persisted."""
    return {
        key: {
            "active": value["active"],
            "required": value["required"],
            "position": value["position"],
            "label": value["custom_label"],
            "help_text": value["custom_help_text"],
        }
        for key, value in normalized.items()
    }


def get_default_request_field_definition(key):
    return next(field for field in REQUEST_DEFAULT_FIELDS if field["key"] == key)


ORDER_FIELD_LOCK_NOTICE = _("Every order needs this to tell who placed it and where to send the confirmation.")

ORDER_DEFAULT_FIELDS = (
    {
        "key": "organization_name",
        "label": _("Organization name"),
        "active": True,
        "required": True,
        "active_locked": True,
        "required_locked": True,
        "lock_notice": ORDER_FIELD_LOCK_NOTICE,
    },
    {
        "key": "name",
        "label": _("Contact person"),
        "active": True,
        "required": True,
        "active_locked": True,
        "required_locked": True,
        "lock_notice": ORDER_FIELD_LOCK_NOTICE,
    },
    {
        "key": "email",
        "label": _("Email"),
        "active": True,
        "required": True,
        "active_locked": True,
        "required_locked": True,
        "lock_notice": ORDER_FIELD_LOCK_NOTICE,
    },
    {"key": "phone", "label": _("Phone number"), "active": True},
    {"key": "website", "label": _("Website"), "active": True},
    {"key": "billing_address", "label": _("Billing address"), "active": False},
    {"key": "vat_id", "label": _("VAT ID"), "active": False},
)

ORDER_DEFAULT_FIELD_KEYS = tuple(field["key"] for field in ORDER_DEFAULT_FIELDS)


def default_allowed_fields():
    return ["attendee_name", "attendee_email"]


class VoucherDefaultsMixin(models.Model):
    """How many pool vouchers an exhibitor or sponsor receives when none is set on them directly."""

    voucher_default_count = models.PositiveIntegerField(
        default=1,
        verbose_name=_("Vouchers per exhibitor"),
    )

    class Meta:
        abstract = True


class ExhibitorGroup(models.TextChoices):
    """The two exhibitor groups every event has; they cannot be renamed, removed or added to."""

    PAID = "paid", _("Paid exhibitor")
    NON_PAID = "non_paid", _("Non-paid exhibitor")


EXHIBITION_SALES_CHANNELS = (("web", _("Web shop")), ("organizer", _("Organizer-created orders")))


def default_exhibition_sales_channels():
    return ["web", "organizer"]


class ExhibitorSettings(VoucherDefaultsMixin, LoggedModel):
    event = models.ForeignKey("base.Event", on_delete=models.CASCADE)
    display_net_prices = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name=_("Show net prices instead of gross prices"),
        help_text=_(
            "Show prices excluding tax in the exhibition product selection. Payment totals always include tax."
        ),
    )
    sales_channels = models.JSONField(default=default_exhibition_sales_channels)
    presale_start = models.DateTimeField(null=True, blank=True)
    presale_end = models.DateTimeField(null=True, blank=True)
    presale_start_show_date = models.BooleanField(default=True)
    show_products_outside_presale_period = models.BooleanField(default=True)
    redirect_to_checkout_directly = models.BooleanField(default=True)
    general_settings_configured = models.BooleanField(default=False)
    general_metadata = models.JSONField(default=dict, blank=True)

    def presale_status(self, now=None):
        """The independent Exhibition presale period; existing unconfigured shops keep their old behavior."""
        now = now or timezone.now()
        if self.presale_start and now < self.presale_start:
            return "upcoming"
        if self.presale_end:
            if now > self.presale_end:
                return "ended"
        elif self.general_settings_configured:
            if self.event.date_to and now > self.event.date_to:
                return "ended"
            if (
                not self.event.date_to
                and now.astimezone(self.event.timezone).date()
                > self.event.date_from.astimezone(self.event.timezone).date()
            ):
                return "ended"
        return "active"

    @property
    def web_sales_open(self):
        return "web" in self.sales_channels and self.presale_status() == "active"

    @property
    def organizer_sales_enabled(self):
        return "organizer" in self.sales_channels

    @property
    def exhibition_metadata(self):
        """Effective organizer-defined metadata values, with independent Exhibition overrides."""
        return {
            prop.name: self.general_metadata.get(str(prop.pk), prop.default)
            for prop in self.event.organizer.meta_properties.all()
        }

    paid_voucher_default_count = models.PositiveIntegerField(
        default=1,
        db_default=1,
        verbose_name=_("Vouchers per paid exhibitor"),
    )
    non_paid_voucher_default_count = models.PositiveIntegerField(
        default=1,
        db_default=1,
        verbose_name=_("Vouchers per non-paid exhibitor"),
    )
    voucher_pool_tag = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("Exhibitor voucher pool"),
        help_text=_("The voucher tag created under Tickets → Vouchers that exhibitors draw their codes from."),
    )
    sponsor_voucher_pool_tag = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("Sponsor voucher pool"),
        help_text=_("Leave empty to draw sponsor codes from the exhibitor pool as well."),
    )
    exhibitors_access_mail_subject = models.CharField(max_length=255)
    exhibitors_access_mail_body = models.TextField()
    voucher_attach_csv = models.BooleanField(
        default=True,
        verbose_name=_("Attach voucher list as CSV"),
        help_text=_("Adds a spreadsheet of the recipient's own voucher codes to the voucher email."),
    )
    device_default_count = models.PositiveIntegerField(
        default=1,
        validators=[MaxValueValidator(50)],
        verbose_name=_("Devices per profile"),
        help_text=_(
            "Created automatically when lead scanning is enabled for an exhibitor or sponsor that has no "
            "devices yet, and the access email is queued right away. Set to 0 to add devices by hand."
        ),
    )
    allowed_fields = models.JSONField(default=default_allowed_fields)
    call_enabled = models.BooleanField(default=False)
    call_headline = I18nCharField(
        max_length=200,
        blank=True,
        verbose_name=_("Call headline"),
    )
    call_text = I18nTextField(
        blank=True,
        verbose_name=_("Call text"),
    )
    call_deadline = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Submission deadline"),
    )
    call_hide_after_deadline = models.BooleanField(default=False)
    call_private = models.BooleanField(default=False)
    call_secret = models.CharField(max_length=64, default=generate_call_secret)
    request_field_settings = models.JSONField(default=default_request_field_settings)
    order_field_settings = models.JSONField(default=dict, blank=True)
    layout_image = models.ImageField(
        upload_to=exhibition_layout_path,
        null=True,
        blank=True,
        validators=[FileExtensionValidator(LAYOUT_IMAGE_EXTENSIONS)],
        verbose_name=_("Exhibition layout"),
        help_text=_(
            "A floor plan of the exhibition area. Visitors open it with View layout on the public Exhibition page. "
            "PNG, JPG or WebP."
        ),
    )
    layout_caption = I18nCharField(
        max_length=200,
        blank=True,
        verbose_name=_("Layout caption"),
        help_text=_('Shown under the layout, such as "Hall 1, ground floor".'),
    )
    waiting_list_enabled = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name=_("Enable waiting list"),
        help_text=_(
            "Once an exhibition product is sold out, people can add themselves to a waiting list. "
            "As soon as capacity frees up, a reserved invite can be sent to the next person on the list."
        ),
    )
    waiting_list_auto = models.BooleanField(
        default=True,
        db_default=True,
        verbose_name=_("Automatic waiting list assignment"),
        help_text=_(
            "When capacity becomes available, automatically send a reserved invite to the next person "
            "on the waiting list."
        ),
    )
    waiting_list_hours = models.PositiveIntegerField(
        default=48,
        db_default=48,
        verbose_name=_("Waiting list reservation duration"),
        validators=[MinValueValidator(1)],
        help_text=_("Number of hours a waiting-list invite stays valid after it is sent (at least one hour)."),
    )

    def save(self, *args, **kwargs):
        initialize_currency = self._state.adding
        result = super().save(*args, **kwargs)
        if initialize_currency:
            get_exhibition_currency(self.event, initialize=True)
        return result

    @property
    def visible_layout_url(self):
        return self.layout_image.url if self.layout_image else ""

    def is_field_allowed(self, identifier):
        return identifier in (self.allowed_fields or [])

    @property
    def call_is_open(self):
        if not self.call_enabled:
            return False
        return not self.call_deadline or self.call_deadline >= timezone.now()

    def regenerate_call_secret(self, requestor=None):
        self.call_secret = generate_call_secret()
        self.save(update_fields=["call_secret"])
        self.log_action(LOG_CALL_SECRET_REGENERATED, user=requestor)

    @property
    def normalized_order_field_settings(self):
        """The built-in order form fields in their configured order, with the locks of each applied."""
        stored = self.order_field_settings or {}
        fields = []
        for index, field in enumerate(ORDER_DEFAULT_FIELDS):
            saved = stored.get(field["key"], {})
            active = field.get("active_locked") or bool(saved.get("active", field.get("active", True)))
            required = field.get("required_locked") or bool(saved.get("required", field.get("required", False)))
            required = active and required
            fields.append(
                {
                    "key": field["key"],
                    "label": field["label"],
                    "active": active,
                    "required": required,
                    "position": saved.get("position", index),
                    "active_locked": field.get("active_locked", False),
                    "required_locked": field.get("required_locked", False),
                    "lock_notice": field.get("lock_notice", ""),
                }
            )
        return sorted(fields, key=lambda item: item["position"])

    @property
    def normalized_request_field_settings(self):
        stored_settings = self.request_field_settings or {}
        normalized = default_request_field_settings()
        for index, field in enumerate(REQUEST_DEFAULT_FIELDS):
            key = field["key"]
            stored_field = stored_settings.get(key, {})
            normalized[key]["active"] = bool(stored_field.get("active", normalized[key]["active"]))
            normalized[key]["required"] = bool(stored_field.get("required", normalized[key]["required"]))
            normalized[key]["position"] = stored_field.get("position", index)
            custom_label = (stored_field.get("label") or "").strip() or None
            custom_help_text = (stored_field.get("help_text") or "").strip() or None
            normalized[key]["custom_label"] = custom_label
            normalized[key]["custom_help_text"] = custom_help_text
            normalized[key]["label"] = custom_label or field["label"]
            normalized[key]["help_text"] = custom_help_text or field.get("help_text") or ""
            normalized[key]["default_label"] = field["label"]
            normalized[key]["lock_notice"] = field.get("lock_notice") or ""
            if field.get("active_locked"):
                normalized[key]["active"] = True
            if field.get("required_locked"):
                normalized[key]["required"] = True
            if field.get("supports_required") is False:
                normalized[key]["required"] = False
            if not normalized[key]["active"]:
                normalized[key]["required"] = False
        return normalized

    @property
    def ordered_request_field_keys(self):
        normalized = self.normalized_request_field_settings
        default_index = {key: i for i, key in enumerate(REQUEST_DEFAULT_FIELD_KEYS)}
        return sorted(
            REQUEST_DEFAULT_FIELD_KEYS,
            key=lambda key: (normalized[key]["position"], default_index[key]),
        )

    def request_field_is_active(self, key):
        return self.normalized_request_field_settings[key]["active"]

    def request_field_is_required(self, key):
        return self.normalized_request_field_settings[key]["required"]

    class Meta:
        unique_together = ("event",)


class ExhibitionCurrency(models.Model):
    """An event's Exhibition currency, independent from Tickets and other settings."""

    event = models.OneToOneField(Event, on_delete=models.CASCADE, related_name="exhibition_currency_setting")
    currency = models.CharField(
        max_length=10,
        choices=Event.CURRENCY_CHOICES,
        default="",
        verbose_name=_("Exhibition currency"),
        help_text=_("Currency for exhibition prices and new orders. Existing orders keep their own currency."),
    )

    def save(self, *args, **kwargs):
        if not self.currency:
            self.currency = self.event.currency
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"currency"}
        return super().save(*args, **kwargs)


def get_exhibition_currency_setting(event):
    """Initialize the event's persistent Exhibition currency at first use."""
    return ExhibitionCurrency.objects.get_or_create(event=event, defaults={"currency": event.currency})[0]


def lock_exhibition_currency(event):
    """Return the currency row under a lock, within a caller-owned transaction."""
    get_exhibition_currency_setting(event)
    return ExhibitionCurrency.objects.select_for_update().get(event=event)


def get_exhibition_currency(event, *, initialize=False):
    """Return the Exhibition currency; snapshot it when commerce is first set up.

    An untouched event has no Exhibition configuration yet, so it defaults to
    the Tickets currency. Reads do not create settings on unrelated events.
    """
    if initialize:
        return get_exhibition_currency_setting(event).currency
    return ExhibitionCurrency.objects.filter(event=event).values_list("currency", flat=True).first() or event.currency


class SponsorGroup(VoucherDefaultsMixin, LoggedModel):
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="sponsor_groups")
    name = I18nCharField(max_length=120, verbose_name=_("Group name"))
    level = models.PositiveIntegerField(default=1, db_index=True, verbose_name=_("Level"))
    show_on_front_page = models.BooleanField(
        default=False,
        verbose_name=_("Show this sponsor group on the front page."),
    )

    class Meta:
        ordering = ("level", "pk")

    @property
    def localized_name(self):
        return localize_event_text(self.name) or ""

    def __str__(self):
        return self.localized_name or str(self.name)


class ExhibitorInfo(LoggedModel):
    event = models.ForeignKey(Event, on_delete=models.CASCADE)
    name = I18nCharField(max_length=190, verbose_name=_("Name"))
    description = I18nTextField(verbose_name=_("Description"), null=True, blank=True)
    url = models.URLField(verbose_name=_("URL"), null=True, blank=True)
    email = models.EmailField(verbose_name=_("Email"), null=True, blank=True)
    contact_url = models.URLField(verbose_name=_("Contact URL"), null=True, blank=True)
    video_url = models.URLField(verbose_name=_("Video URL"), null=True, blank=True)
    slides = models.FileField(
        upload_to=exhibitor_slides_path,
        verbose_name=_("Slides"),
        null=True,
        blank=True,
    )
    slides_url = models.URLField(verbose_name=_("Slides URL"), null=True, blank=True)
    logo = models.ImageField(upload_to=exhibitor_logo_path, null=True, blank=True)
    banner = models.ImageField(upload_to=exhibitor_banner_path, null=True, blank=True)
    key = models.CharField(
        max_length=8,
        default=generate_key,
    )
    is_sponsor = models.BooleanField(default=False)
    sponsor_group = models.ForeignKey(
        SponsorGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="organizations",
    )
    is_exhibitor = models.BooleanField(default=True)
    exhibitor_group = models.CharField(
        max_length=16,
        choices=ExhibitorGroup.choices,
        blank=True,
        default="",
        db_default="",
        verbose_name=_("Exhibitor group"),
    )
    active = models.BooleanField(default=True)
    published = models.BooleanField(
        default=False,
        verbose_name=_("Published"),
        help_text=_("Only published organizations appear on the public event website."),
    )
    booth_number = models.CharField(
        max_length=100,
        null=True,
        blank=True,
    )
    booth_name = I18nCharField(
        max_length=100,
        verbose_name=_("Booth name"),
        blank=True,
    )
    lead_scanning_enabled = models.BooleanField(default=False)
    allow_voucher_access = models.BooleanField(default=False)
    allow_lead_access = models.BooleanField(default=False)
    lead_scanning_scope_by_device = models.BooleanField(default=False)
    exhibitor_position = models.IntegerField(default=0)
    sponsor_position = models.IntegerField(default=0)
    sessions = models.ManyToManyField(
        "base.Submission",
        blank=True,
        related_name="exhibitors",
        verbose_name=_("Related sessions"),
    )
    source_order = models.ForeignKey(
        "ExhibitionOrder",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("Created by order"),
    )

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(
                fields=["event", "booth_number"],
                condition=Q(booth_number__regex=r"\S"),
                name="exhibition_event_booth_number_uniq",
            ),
        ]

    def __str__(self):
        return str(self.name)

    def save(self, *args, **kwargs):
        self.booth_number = normalize_booth_number(self.booth_number)
        if self._state.adding:
            if self.is_exhibitor and not self.exhibitor_position:
                self.exhibitor_position = get_next_exhibitor_position(self.event)
            if self.is_sponsor and not self.sponsor_position:
                self.sponsor_position = get_next_sponsor_position(self.event, self.sponsor_group)
        super().save(*args, **kwargs)

    @property
    def recipient_email(self):
        """Where mail for this organization goes.

        Their own address when one was stored, otherwise the account that applied for them —
        the same fallback the lifecycle emails use, since the address is no longer editable on
        the profile form and manually created organizations never get one.
        """
        stored = (self.email or "").strip()
        if stored:
            return stored
        latest = self.latest_source_request
        if latest is None:
            return ""
        return (latest.email or "").strip() or (latest.user.email if latest.user_id else "")

    @property
    def latest_source_request(self):
        """The newest application behind this profile, read from any prefetched requests."""
        return max(self.source_requests.all(), key=lambda exhibition_request: exhibition_request.pk, default=None)

    @property
    def localized_booth_name(self):
        booth_name = self.booth_name
        if isinstance(booth_name, LazyI18nString):
            locale = getattr(self.event, "locale", None)
            booth_name = booth_name.localize(locale) if locale else str(booth_name)
        return booth_name or ""

    @property
    def group_label(self):
        """The group shown for the organization: its sponsor group while it sponsors, else its exhibitor group."""
        if self.is_sponsor:
            if self.sponsor_group_id:
                return _("Sponsor · {group}").format(group=self.sponsor_group.localized_name)
            return _("Sponsor")
        if self.exhibitor_group:
            return self.get_exhibitor_group_display()
        return _("No group")

    @property
    def missing_public_images(self):
        """Exhibitors need a logo before the public Exhibition page lists them; it stands in for a missing banner."""
        return self.is_exhibitor and not self.logo

    @property
    def visible_logo_url(self):
        return self.logo.url if self.logo else ""

    @property
    def visible_banner_url(self):
        return self.banner.url if self.banner else ""

    @property
    def visible_slides_url(self):
        if self.slides_url:
            return self.slides_url
        if self.slides:
            return self.slides.url
        return ""


class ExhibitorSocialLink(models.Model):
    exhibitor = models.ForeignKey(ExhibitorInfo, on_delete=models.CASCADE, related_name="social_links")
    network = models.CharField(max_length=32, choices=SOCIAL_LINK_CHOICES)
    url = models.URLField(verbose_name=_("URL"))

    class Meta:
        ordering = ("network", "url")

    @property
    def spec(self):
        return get_social_link_spec(self.network)

    def __str__(self):
        return f"{self.get_network_display()}: {self.url}"


class ExhibitorExtraLink(models.Model):
    exhibitor = models.ForeignKey(ExhibitorInfo, on_delete=models.CASCADE, related_name="extra_links")
    label = models.CharField(max_length=120, verbose_name=_("Label"))
    url = models.URLField(verbose_name=_("URL"))

    class Meta:
        ordering = ("label", "url")

    def __str__(self):
        return f"{self.label}: {self.url}"


class ExhibitionRequestState(models.TextChoices):
    DRAFT = "draft", _("draft")
    SUBMITTED = "submitted", _("submitted")
    ACCEPTED = "accepted", _("accepted")
    CONFIRMED = "confirmed", _("confirmed")
    REJECTED = "rejected", _("rejected")
    WITHDRAWN = "withdrawn", _("withdrawn")


ACCEPTED_REQUEST_STATES = frozenset({ExhibitionRequestState.ACCEPTED, ExhibitionRequestState.CONFIRMED})

REQUEST_STATE_TRANSITIONS = {
    ExhibitionRequestState.DRAFT: frozenset({ExhibitionRequestState.SUBMITTED}),
    ExhibitionRequestState.SUBMITTED: frozenset(
        {
            ExhibitionRequestState.ACCEPTED,
            ExhibitionRequestState.REJECTED,
            ExhibitionRequestState.WITHDRAWN,
        }
    ),
    ExhibitionRequestState.ACCEPTED: frozenset(
        {
            ExhibitionRequestState.CONFIRMED,
            ExhibitionRequestState.SUBMITTED,
            ExhibitionRequestState.REJECTED,
            ExhibitionRequestState.WITHDRAWN,
        }
    ),
    ExhibitionRequestState.CONFIRMED: frozenset(
        {
            ExhibitionRequestState.ACCEPTED,
            ExhibitionRequestState.SUBMITTED,
            ExhibitionRequestState.REJECTED,
            ExhibitionRequestState.WITHDRAWN,
        }
    ),
    ExhibitionRequestState.REJECTED: frozenset(
        {
            ExhibitionRequestState.SUBMITTED,
            ExhibitionRequestState.ACCEPTED,
        }
    ),
    ExhibitionRequestState.WITHDRAWN: frozenset({ExhibitionRequestState.SUBMITTED}),
}

REQUEST_REVIEW_ACTIONS = {
    "approve": ExhibitionRequestState.ACCEPTED,
    "confirm": ExhibitionRequestState.CONFIRMED,
    "unconfirm": ExhibitionRequestState.ACCEPTED,
    "reject": ExhibitionRequestState.REJECTED,
    "withdraw": ExhibitionRequestState.WITHDRAWN,
    "reopen": ExhibitionRequestState.SUBMITTED,
}

REQUEST_ACTION_SOURCE_STATES = {
    "approve": frozenset({ExhibitionRequestState.SUBMITTED, ExhibitionRequestState.REJECTED}),
    "unconfirm": frozenset({ExhibitionRequestState.CONFIRMED}),
}

REQUEST_BULK_ACTIONS = ("approve", "reject")

LOG_PREFIX = "eventyay.plugins.exhibition"

REQUEST_LOG_ACTIONS = {
    "approve": f"{LOG_PREFIX}.request.approved",
    "confirm": f"{LOG_PREFIX}.request.confirmed",
    "unconfirm": f"{LOG_PREFIX}.request.unconfirmed",
    "reject": f"{LOG_PREFIX}.request.rejected",
    "withdraw": f"{LOG_PREFIX}.request.withdrawn",
    "reopen": f"{LOG_PREFIX}.request.reopened",
}

LOG_REQUEST_CHANGED = f"{LOG_PREFIX}.request.changed"
LOG_REQUEST_EMAILED = f"{LOG_PREFIX}.request.emailed"
LOG_ORGANIZATION_CREATED = f"{LOG_PREFIX}.organization.created"
LOG_ORGANIZATION_REACTIVATED = f"{LOG_PREFIX}.organization.reactivated"
LOG_ORGANIZATION_ADDED = f"{LOG_PREFIX}.organization.added"
LOG_ORGANIZATION_CHANGED = f"{LOG_PREFIX}.organization.changed"
LOG_ORGANIZATION_DELETED = f"{LOG_PREFIX}.organization.deleted"
LOG_ORGANIZATION_SYNCED = f"{LOG_PREFIX}.organization.synced"
LOG_ORGANIZATION_PUBLISHED = f"{LOG_PREFIX}.organization.published"
LOG_ORGANIZATION_UNPUBLISHED = f"{LOG_PREFIX}.organization.unpublished"
LOG_ORGANIZATION_ORDERED = f"{LOG_PREFIX}.organization.ordered"
LOG_ORGANIZATION_ORDER_CANCELLED = f"{LOG_PREFIX}.organization.order_cancelled"
LOG_SETTINGS_CHANGED = f"{LOG_PREFIX}.settings.changed"
LOG_CALL_SETTINGS_CHANGED = f"{LOG_PREFIX}.call.settings.changed"
LOG_CALL_SECRET_REGENERATED = f"{LOG_PREFIX}.call.secret.regenerated"
LOG_GROUP_ADDED = f"{LOG_PREFIX}.sponsorgroup.added"
LOG_GROUP_CHANGED = f"{LOG_PREFIX}.sponsorgroup.changed"
LOG_GROUP_DELETED = f"{LOG_PREFIX}.sponsorgroup.deleted"
LOG_QUESTION_ADDED = f"{LOG_PREFIX}.question.added"
LOG_QUESTION_CHANGED = f"{LOG_PREFIX}.question.changed"
LOG_QUESTION_DELETED = f"{LOG_PREFIX}.question.deleted"
LOG_EMAIL_SENT = f"{LOG_PREFIX}.email.sent"
LOG_EMAIL_SKIPPED = f"{LOG_PREFIX}.email.skipped"
LOG_PRODUCT_ADDED = f"{LOG_PREFIX}.product.added"
LOG_PRODUCT_CHANGED = f"{LOG_PREFIX}.product.changed"
LOG_PRODUCT_DELETED = f"{LOG_PREFIX}.product.deleted"
LOG_TAX_RULE_ADDED = f"{LOG_PREFIX}.tax_rule.added"
LOG_TAX_RULE_CHANGED = f"{LOG_PREFIX}.tax_rule.changed"
LOG_TAX_RULE_DELETED = f"{LOG_PREFIX}.tax_rule.deleted"
LOG_TAX_SETTINGS_CHANGED = f"{LOG_PREFIX}.tax_settings.changed"
LOG_PRODUCT_CATEGORY_ADDED = f"{LOG_PREFIX}.product_category.added"
LOG_PRODUCT_CATEGORY_CHANGED = f"{LOG_PREFIX}.product_category.changed"
LOG_PRODUCT_CATEGORY_DELETED = f"{LOG_PREFIX}.product_category.deleted"
LOG_ORDER_PLACED = f"{LOG_PREFIX}.order.placed"
LOG_ORDER_PAID = f"{LOG_PREFIX}.order.paid"
LOG_ORDER_CANCELLED = f"{LOG_PREFIX}.order.cancelled"
LOG_ORDER_EXPIRED = f"{LOG_PREFIX}.order.expired"
LOG_ORDER_PAYMENT_CHANGED = f"{LOG_PREFIX}.order.payment_changed"
LOG_ORDER_STRIPE_RECONCILED = f"{LOG_PREFIX}.order.stripe_reconciled"
LOG_ORDER_APPROVED = f"{LOG_PREFIX}.order.approved"
LOG_ORDER_DENIED = f"{LOG_PREFIX}.order.denied"
LOG_ORDER_REFUND_CREATED = f"{LOG_PREFIX}.order.refund.created"
LOG_ORDER_REFUND_DONE = f"{LOG_PREFIX}.order.refund.done"
LOG_ORDER_REFUND_CANCELLED = f"{LOG_PREFIX}.order.refund.cancelled"
LOG_ORDER_REFUND_FAILED = f"{LOG_PREFIX}.order.refund.failed"
LOG_WAITINGLIST_INVITE = f"{LOG_PREFIX}.waitinglist.invite"
LOG_WAITINGLIST_DELETED = f"{LOG_PREFIX}.waitinglist.deleted"
LOG_QUOTA_ADDED = f"{LOG_PREFIX}.quota.added"
LOG_QUOTA_CHANGED = f"{LOG_PREFIX}.quota.changed"
LOG_QUOTA_DELETED = f"{LOG_PREFIX}.quota.deleted"
LOG_ORDER_FORM_CHANGED = f"{LOG_PREFIX}.order_form.changed"
LOG_ORDER_QUESTION_ADDED = f"{LOG_PREFIX}.order_question.added"
LOG_ORDER_QUESTION_CHANGED = f"{LOG_PREFIX}.order_question.changed"
LOG_ORDER_QUESTION_DELETED = f"{LOG_PREFIX}.order_question.deleted"

SUBMITTER_PROFILE_FIELD_LABELS = {
    "description": _("Organization Description"),
    "email": _("Contact email"),
    "url": _("Organization Website"),
    "contact_url": _("Contact Page URL"),
    "video_url": _("Promotional Video URL"),
    "slides": _("Promotional Slides"),
    "logo": _("Logo"),
    "banner": _("Exhibition banner"),
    "booth_name": _("Preferred booth name"),
    "notes": _("Message to the organizers"),
    "social_links": _("Social Media"),
    "extra_links": _("Extra Links"),
}


class ExhibitionRequest(LoggedModel):
    code = models.CharField(
        max_length=12,
        unique=True,
        default=generate_request_code,
    )
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_requests",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="exhibition_requests",
    )
    approved_exhibitor = models.ForeignKey(
        ExhibitorInfo,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="source_requests",
    )
    state = models.CharField(
        max_length=16,
        choices=ExhibitionRequestState.choices,
        default=ExhibitionRequestState.SUBMITTED,
        db_index=True,
    )
    name = I18nCharField(max_length=190, verbose_name=_("Name"))
    description = I18nTextField(verbose_name=_("Description"), null=True, blank=True)
    content_locale = models.CharField(
        max_length=32,
        default=settings.LANGUAGE_CODE,
        verbose_name=_("Language"),
    )
    url = models.URLField(verbose_name=_("URL"), null=True, blank=True)
    email = models.EmailField(verbose_name=_("Email"), null=True, blank=True)
    contact_url = models.URLField(verbose_name=_("Contact URL"), null=True, blank=True)
    video_url = models.URLField(verbose_name=_("Video URL"), null=True, blank=True)
    slides = models.FileField(
        upload_to=request_slides_path,
        verbose_name=_("Slides"),
        null=True,
        blank=True,
    )
    slides_url = models.URLField(verbose_name=_("Slides URL"), null=True, blank=True)
    logo = models.ImageField(upload_to=request_logo_path, null=True, blank=True)
    banner = models.ImageField(upload_to=request_banner_path, null=True, blank=True)
    is_sponsor = models.BooleanField(default=False)
    sponsor_group = models.ForeignKey(
        SponsorGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="exhibition_requests",
    )
    is_exhibitor = models.BooleanField(default=True)
    booth_number = models.CharField(
        max_length=100,
        null=True,
        blank=True,
    )
    booth_name = I18nCharField(
        max_length=100,
        verbose_name=_("Booth name"),
        blank=True,
    )
    notes = models.TextField(
        null=True,
        blank=True,
        verbose_name=_("Message to the organizers"),
    )
    review_notes = models.TextField(
        null=True,
        blank=True,
        verbose_name=_("Internal review notes"),
    )
    submitted = models.DateTimeField(null=True, blank=True)
    profile_edited_at = models.DateTimeField(null=True, blank=True)
    accepted_profile_snapshot = models.JSONField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-updated", "-created")

    def __str__(self):
        return str(self.name)

    @property
    def is_accepted(self):
        return self.state in ACCEPTED_REQUEST_STATES

    @property
    def editable(self):
        return self.state in {
            ExhibitionRequestState.DRAFT,
            ExhibitionRequestState.SUBMITTED,
            *ACCEPTED_REQUEST_STATES,
        }

    def can_transition_to(self, target_state):
        return target_state in REQUEST_STATE_TRANSITIONS.get(self.state, frozenset())

    def can_apply_action(self, action):
        """Whether a review action may run from the current state; actions sharing a target state are told apart."""
        sources = REQUEST_ACTION_SOURCE_STATES.get(action)
        if sources is not None and self.state not in sources:
            return False
        return self.can_transition_to(REQUEST_REVIEW_ACTIONS[action])

    def available_review_actions(self):
        return [action for action in REQUEST_REVIEW_ACTIONS if self.can_apply_action(action)]

    def available_bulk_actions(self):
        return [action for action in REQUEST_BULK_ACTIONS if self.can_apply_action(action)]

    def set_organization_active(self, active, requestor=None):
        """Follow the request's state, and never leave a hidden profile marked as published.

        Re-approving later would otherwise put it straight back on the public site without
        the organizer making a publication decision.
        """
        exhibitor = self.approved_exhibitor if self.approved_exhibitor_id else None
        if exhibitor is None:
            return
        changed = {}
        if exhibitor.active != active:
            changed["active"] = active
        if not active and exhibitor.published:
            changed["published"] = False
        if not changed:
            return
        for field, value in changed.items():
            setattr(exhibitor, field, value)
        exhibitor.save(update_fields=list(changed))
        exhibitor.log_action(
            LOG_ORGANIZATION_CHANGED,
            data={"active": active, "reason": "request_state_change", "exhibition_request": self.code},
            user=requestor,
        )
        if "published" in changed:
            exhibitor.log_action(LOG_ORGANIZATION_UNPUBLISHED, user=requestor)

    def log_transition(self, action, previous, requestor=None):
        """Record who moved the request between states, and in which direction."""
        self.log_action(
            REQUEST_LOG_ACTIONS[action],
            data={"from": previous, "to": self.state, "code": self.code},
            user=requestor,
        )

    def approve(self, requestor=None):
        """Accept the request, create or reactivate its organization profile and queue the acceptance email."""
        from .mail import REQUEST_ACCEPTED, queue_request_email
        from .utils import create_exhibitor_from_request

        previous = self.state
        exhibitor = create_exhibitor_from_request(self, requestor=requestor)
        self.log_transition("approve", previous, requestor=requestor)
        queue_request_email(self.event, self, REQUEST_ACCEPTED, requestor=requestor)
        return exhibitor

    def confirm(self, requestor=None):
        """Confirm participation only while the request is still accepted; ``False`` if it changed meanwhile."""
        with transaction.atomic():
            updated = ExhibitionRequest.objects.filter(pk=self.pk, state=ExhibitionRequestState.ACCEPTED).update(
                state=ExhibitionRequestState.CONFIRMED, updated=timezone.now()
            )
            if not updated:
                self.refresh_from_db(fields=["state"])
                return False
            previous = self.state
            self.state = ExhibitionRequestState.CONFIRMED
            self.log_transition("confirm", previous, requestor=requestor)
        return True

    def unconfirm(self, requestor=None):
        """Move a confirmed request back to accepted; ``False`` if it is no longer confirmed."""
        with transaction.atomic():
            updated = ExhibitionRequest.objects.filter(pk=self.pk, state=ExhibitionRequestState.CONFIRMED).update(
                state=ExhibitionRequestState.ACCEPTED, updated=timezone.now()
            )
            if not updated:
                self.refresh_from_db(fields=["state"])
                return False
            previous = self.state
            self.state = ExhibitionRequestState.ACCEPTED
            self.log_transition("unconfirm", previous, requestor=requestor)
        return True

    def lock_current_state(self):
        """Lock the row and take its committed state, so a full save cannot write back a stale one."""
        self.state = ExhibitionRequest.objects.select_for_update().values_list("state", flat=True).get(pk=self.pk)
        return self.state

    def reject(self, requestor=None):
        """Reject the request, hide any organization profile and queue the rejection email."""
        from .mail import REQUEST_REJECTED, queue_request_email

        previous = self.state
        self.state = ExhibitionRequestState.REJECTED
        self.save(update_fields=["state", "updated"])
        self.set_organization_active(False, requestor=requestor)
        self.log_transition("reject", previous, requestor=requestor)
        queue_request_email(self.event, self, REQUEST_REJECTED, requestor=requestor)

    @property
    def can_be_withdrawn(self):
        return self.can_transition_to(ExhibitionRequestState.WITHDRAWN)

    @property
    def can_be_confirmed(self):
        return self.state == ExhibitionRequestState.ACCEPTED

    @property
    def can_be_reinstated(self):
        return self.state == ExhibitionRequestState.WITHDRAWN

    def withdraw(self, requestor=None):
        previous = self.state
        self.state = ExhibitionRequestState.WITHDRAWN
        self.save(update_fields=["state", "updated"])
        self.set_organization_active(False, requestor=requestor)
        self.log_transition("withdraw", previous, requestor=requestor)

    def reopen(self, requestor=None):
        """Move the request back to submitted for a fresh decision; sends no decision email."""
        previous = self.state
        self.state = ExhibitionRequestState.SUBMITTED
        self.submitted = self.submitted or timezone.now()
        self.save(update_fields=["state", "submitted", "updated"])
        self.set_organization_active(False, requestor=requestor)
        self.log_transition("reopen", previous, requestor=requestor)

    @property
    def requires_open_call_to_edit(self):
        return not self.is_accepted

    @property
    def edited_after_acceptance(self):
        return self.is_accepted and self.profile_edited_at is not None

    def submitter_profile_values(self):
        """Serialise the submitter-owned profile fields into a comparable {key: text} mapping."""
        values = {
            "description": localize_event_text(self.description) or "",
            "email": self.email or "",
            "url": self.url or "",
            "contact_url": self.contact_url or "",
            "video_url": self.video_url or "",
            "slides": self.visible_slides_url,
            "logo": self.visible_logo_url,
            "banner": self.visible_banner_url,
            "booth_name": self.localized_booth_name,
            "notes": self.notes or "",
            "social_links": "\n".join(f"{link.get_network_display()}: {link.url}" for link in self.social_links.all()),
            "extra_links": "\n".join(f"{link.label}: {link.url}" for link in self.extra_links.all()),
        }
        for answer in self.answers.all():
            values[f"answer_{answer.question_id}"] = str(answer.answer_string)
        return {key: str(value) for key, value in values.items()}

    def capture_profile_snapshot(self):
        self.accepted_profile_snapshot = self.submitter_profile_values()

    def profile_field_changes(self):
        """Return the field-level diff between the acceptance snapshot and the current profile."""
        if not self.accepted_profile_snapshot:
            return []
        old_values = self.accepted_profile_snapshot
        new_values = self.submitter_profile_values()
        all_keys = set(old_values) | set(new_values)
        answer_labels = self._answer_field_labels(all_keys)
        base_keys = list(SUBMITTER_PROFILE_FIELD_LABELS)
        answer_keys = sorted(
            (key for key in all_keys if key.startswith("answer_")),
            key=lambda key: int(key.removeprefix("answer_")),
        )
        other_keys = sorted(all_keys - set(base_keys) - set(answer_keys))
        ordered_keys = base_keys + answer_keys + other_keys
        changes = []
        for key in ordered_keys:
            old = old_values.get(key, "")
            new = new_values.get(key, "")
            if old == new:
                continue
            changes.append(
                {
                    "label": SUBMITTER_PROFILE_FIELD_LABELS.get(key) or answer_labels.get(key) or key,
                    "old": old,
                    "new": new,
                }
            )
        return changes

    def _answer_field_labels(self, keys):
        answer_ids = {
            key.removeprefix("answer_")
            for key in keys
            if key.startswith("answer_") and key.removeprefix("answer_").isdigit()
        }
        if not answer_ids:
            return {}
        questions = ExhibitionQuestion.objects.filter(id__in=answer_ids)
        return {f"answer_{question.id}": question.localized_question for question in questions}

    @property
    def content_locale_display(self):
        names = dict(getattr(self.event, "named_content_locales", None) or [])
        return names.get(self.content_locale, self.content_locale)

    @property
    def localized_booth_name(self):
        booth_name = self.booth_name
        if isinstance(booth_name, LazyI18nString):
            locale = getattr(self.event, "locale", None)
            booth_name = booth_name.localize(locale) if locale else str(booth_name)
        return booth_name or ""

    @property
    def visible_logo_url(self):
        return self.logo.url if self.logo else ""

    @property
    def visible_banner_url(self):
        return self.banner.url if self.banner else ""

    @property
    def visible_slides_url(self):
        if self.slides_url:
            return self.slides_url
        if self.slides:
            return self.slides.url
        return ""


class ExhibitionRequestSocialLink(models.Model):
    exhibition_request = models.ForeignKey(ExhibitionRequest, on_delete=models.CASCADE, related_name="social_links")
    network = models.CharField(max_length=32, choices=SOCIAL_LINK_CHOICES)
    url = models.URLField(verbose_name=_("URL"))

    class Meta:
        ordering = ("network", "url")

    @property
    def spec(self):
        return get_social_link_spec(self.network)

    def __str__(self):
        return f"{self.get_network_display()}: {self.url}"


class ExhibitionRequestExtraLink(models.Model):
    exhibition_request = models.ForeignKey(ExhibitionRequest, on_delete=models.CASCADE, related_name="extra_links")
    label = models.CharField(max_length=120, verbose_name=_("Label"))
    url = models.URLField(verbose_name=_("URL"))

    class Meta:
        ordering = ("label", "url")

    def __str__(self):
        return f"{self.label}: {self.url}"


class ExhibitionQuestionVariant(models.TextChoices):
    NUMBER = "number", _("Number")
    STRING = "string", _("Text (one line)")
    TEXT = "text", _("Multiline text")
    URL = "url", _("URL")
    EMAIL = "email", _("Email address")
    BOOLEAN = "boolean", _("Confirm Checkbox")
    CHOICES = "choices", _("Radio button (Choose one option)")
    SELECT = "select", _("Dropdown (Choose one option)")
    MULTIPLE = "multiple_choice", _("Checkbox (Choose one or several options)")
    FILE = "file", _("File upload")
    DATE = "date", _("Date")
    TIME = "time", _("Time")
    DATETIME = "datetime", _("Date and time")
    COUNTRY = "country", _("Country code (ISO 3166-1 alpha-2)")
    PHONE = "phone", _("Phone number")


QUESTION_OPTION_VARIANTS = frozenset(
    {
        ExhibitionQuestionVariant.CHOICES,
        ExhibitionQuestionVariant.MULTIPLE,
        ExhibitionQuestionVariant.SELECT,
    }
)

# Only fields with a fixed set of answers can be depended on, because a dependency
# is expressed as "the parent field has one of these values".
DEPENDENCY_PARENT_VARIANTS = frozenset({ExhibitionQuestionVariant.BOOLEAN}) | QUESTION_OPTION_VARIANTS


class BaseExhibitionQuestion(LoggedModel):
    """The custom field definition shared by the exhibitor form and the order forms."""

    variant = models.CharField(
        max_length=32,
        choices=ExhibitionQuestionVariant.choices,
        default=ExhibitionQuestionVariant.STRING,
    )
    question = I18nCharField(max_length=800, verbose_name=_("Custom question"))
    help_text = I18nCharField(
        null=True,
        blank=True,
        max_length=800,
        verbose_name=_("help text"),
    )
    required = models.BooleanField(default=False, verbose_name=_("required"))
    active = models.BooleanField(default=True, verbose_name=_("active"))
    position = models.IntegerField(default=0)
    dependency_question = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="dependent_questions",
        verbose_name=_("Custom field dependency"),
        help_text=_("This field will only be shown if the selected field has one of the specified values."),
    )
    dependency_values = MultiStringField(default=list, verbose_name=_("Dependency values"))

    class Meta:
        abstract = True
        ordering = ("position", "id")

    @property
    def localized_question(self):
        return localize_event_text(self.question) or ""

    def dependency_value_choices(self):
        """The values a dependent field can be keyed on, as ``(value, label)`` pairs."""
        if self.variant == ExhibitionQuestionVariant.BOOLEAN:
            return [("True", _("is checked")), ("False", _("is not checked"))]
        if self.variant in QUESTION_OPTION_VARIANTS:
            return [(str(option.pk), str(option)) for option in self.options.all()]
        return []

    def __str__(self):
        return self.localized_question or str(self.question)


class ExhibitionQuestion(BaseExhibitionQuestion):
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_questions",
    )

    class Meta(BaseExhibitionQuestion.Meta):
        pass


class ExhibitionQuestionOption(models.Model):
    question = models.ForeignKey(
        ExhibitionQuestion,
        on_delete=models.CASCADE,
        related_name="options",
    )
    answer = I18nCharField(verbose_name=_("Response"))
    position = models.IntegerField(default=0)

    class Meta:
        ordering = ("position", "id")

    def __str__(self):
        return localize_event_text(self.answer) or str(self.answer)


def prune_dependency_option(option):
    """Drop a deleted answer option from the fields that keyed a dependency on it.

    A field left with no values to match on stops being conditional rather than
    becoming permanently invisible.
    """
    value = str(option.pk)
    question_model = option._meta.get_field("question").related_model
    for dependent in question_model.objects.filter(dependency_question_id=option.question_id):
        remaining = [item for item in dependent.dependency_values if item != value]
        if remaining == list(dependent.dependency_values):
            continue
        dependent.dependency_values = remaining
        if not remaining:
            dependent.dependency_question = None
        dependent.save(update_fields=["dependency_values", "dependency_question"])


def clear_dependencies_on(question):
    """Reset the fields that depend on a field that is about to be deleted."""
    question.dependent_questions.update(dependency_question=None, dependency_values=[])


class AnswerDisplayMixin:
    """How a stored answer reads back, whatever form it was given on."""

    @property
    def answer_string(self):
        if self.question.variant == ExhibitionQuestionVariant.BOOLEAN:
            if self.answer == "True":
                return _("Yes")
            if self.answer == "False":
                return _("No")
            return ""
        if self.question.variant in QUESTION_OPTION_VARIANTS:
            return ", ".join(str(option) for option in self.options.all())
        if self.question.variant == ExhibitionQuestionVariant.FILE:
            return os.path.basename(self.file.name) if self.file else ""
        if self.question.variant == ExhibitionQuestionVariant.COUNTRY:
            return Countries().name(self.answer) or self.answer or ""
        return self.answer or ""

    @property
    def file_url(self):
        return self.file.url if self.file else ""


class ExhibitionAnswer(AnswerDisplayMixin, models.Model):
    question = models.ForeignKey(
        ExhibitionQuestion,
        on_delete=models.CASCADE,
        related_name="answers",
    )
    exhibition_request = models.ForeignKey(
        ExhibitionRequest,
        on_delete=models.CASCADE,
        related_name="answers",
    )
    answer = models.TextField(blank=True)
    file = models.FileField(upload_to=exhibition_answer_path, null=True, blank=True)
    options = models.ManyToManyField(ExhibitionQuestionOption, related_name="answers")

    class Meta:
        unique_together = ("question", "exhibition_request")


class Lead(models.Model):
    exhibitor = models.ForeignKey(ExhibitorInfo, on_delete=models.CASCADE)
    exhibitor_name = models.CharField(max_length=190)
    pseudonymization_id = models.CharField(max_length=190)
    scanned = models.DateTimeField()
    scan_type = models.CharField(max_length=50)
    device_name = models.CharField(max_length=50)
    attendee = models.JSONField(null=True, blank=True)
    booth_number = models.CharField(max_length=100, editable=True)
    booth_name = models.CharField(
        max_length=100,
        verbose_name=_("Booth name"),
    )

    def __str__(self):
        return f"Lead scanned by {self.exhibitor.name}"


class ExhibitionProductPurpose(models.TextChoices):
    EXHIBITION = "exhibition", _("Exhibition")
    SPONSORSHIP = "sponsorship", _("Sponsorship")


class ExhibitionProductQuerySet(models.QuerySet):
    def for_event(self, event):
        return self.filter(event=event)

    def consuming_booth_capacity(self):
        """The products that take up physical exhibition space."""
        return self.filter(includes_booth=True)

    def available(self, now_dt=None):
        """The products on sale right now: the database side of ``ExhibitionProduct.is_available()``."""
        now_dt = now_dt or timezone.now()
        return self.filter(
            Q(available_from__isnull=True) | Q(available_from__lte=now_dt),
            Q(available_until__isnull=True) | Q(available_until__gte=now_dt),
            active=True,
        )

    def in_sales_order(self):
        """Products grouped by category in the configured order, uncategorised ones last."""
        return self.order_by(F("category__position").asc(nulls_last=True), "category_id", "position", "id")


def get_next_product_category_position(event):
    max_position = ExhibitionProductCategory.objects.filter(event=event).aggregate(value=Max("position")).get("value")
    return (max_position if max_position is not None else -1) + 1


class ExhibitionProductCategory(LoggedModel):
    """A group of exhibition products, such as Sponsorship or Add-ons, kept apart from the ticket categories."""

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_product_categories",
    )
    name = I18nCharField(max_length=255, verbose_name=_("Category name"))
    internal_name = models.CharField(
        max_length=255,
        blank=True,
        verbose_name=_("Internal name"),
        help_text=_("If you set this, it will be used instead of the public name in the backend."),
    )
    description = I18nTextField(
        verbose_name=_("Category description"),
        null=True,
        blank=True,
    )
    position = models.IntegerField(default=0)
    is_addon = models.BooleanField(
        default=False,
        verbose_name=_("Products in this category are add-on products"),
        help_text=_(
            "If selected, the products belonging to this category are not for sale on their own. They can "
            "only be bought in combination with a product that has this category configured as a possible "
            "source for add-ons."
        ),
    )

    class Meta:
        verbose_name = _("Exhibition product category")
        verbose_name_plural = _("Exhibition product categories")
        ordering = ("position", "id")

    @property
    def localized_name(self):
        return localize_event_text(self.name) or ""

    @property
    def backend_name(self):
        return self.internal_name or self.localized_name

    def save(self, *args, **kwargs):
        if self._state.adding and not self.position:
            self.position = get_next_product_category_position(self.event)
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.localized_name or str(self.name)


def get_next_product_position(event):
    max_position = ExhibitionProduct.objects.filter(event=event).aggregate(value=Max("position")).get("value")
    return (max_position if max_position is not None else -1) + 1


class ExhibitionTaxRule(LoggedModel):
    """A standard tax rule belonging exclusively to Exhibition."""

    event = models.ForeignKey("base.Event", related_name="exhibition_tax_rules", on_delete=models.CASCADE)
    name = I18nCharField(verbose_name=_("Name"), help_text=_('Should be short, e.g. "VAT"'), max_length=190)
    rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        verbose_name=_("Tax rate"),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    price_includes_tax = models.BooleanField(
        verbose_name=_("The configured product prices include the tax amount"),
        default=True,
    )

    class Meta:
        ordering = ("event", "rate", "id")
        constraints = [
            models.CheckConstraint(
                condition=Q(rate__gte=0, rate__lte=100), name="exhibition_tax_rate_between_0_and_100"
            ),
        ]

    def __str__(self):
        label = _("incl. {rate}% {name}") if self.price_includes_tax else _("plus {rate}% {name}")
        return label.format(rate=self.rate, name=localize_event_text(self.name))

    def allow_delete(self):
        return not self.products.exists()

    def tax(self, base_price, *, base_price_is="auto", currency=None):
        """Mirror the standard Tickets calculation without using a Ticket rule."""
        rate = Decimal(self.rate)
        currency = currency or get_exhibition_currency(self.event)
        if not rate:
            return TaxedPrice(gross=base_price, net=base_price, tax=Decimal("0"), rate=rate, name=self.name)
        if base_price_is == "auto":
            base_price_is = "gross" if self.price_includes_tax else "net"
        if base_price_is == "gross":
            gross = base_price
            net = round_decimal(gross - gross * (1 - 100 / (100 + rate)), currency)
        elif base_price_is == "net":
            net = base_price
            gross = round_decimal(net * (1 + rate / 100), currency)
        else:
            raise ValueError("Unknown base price type")
        return TaxedPrice(gross=gross, net=net, tax=gross - net, rate=rate, name=self.name)


def exhibition_display_net_prices(event):
    # Cache the setting on the request-local event instance. Missing settings default to gross prices.
    if not hasattr(event, "_exhibition_display_net_prices"):
        event._exhibition_display_net_prices = bool(
            ExhibitorSettings.objects.filter(event=event).values_list("display_net_prices", flat=True).first()
        )
    return event._exhibition_display_net_prices


# Technical ceiling on the units in one order, add-ons included. It only matters when the platform sets no
# limit, so a crafted request cannot make the checkout build an unbounded list of order positions.
MAX_UNITS_PER_ORDER = 1000


def platform_order_limit():
    """The platform's "Maximum number of items per order", as in Tickets, or None when it is unlimited."""
    return GlobalSettingsObject().settings.get("max_products_per_order", default=0, as_type=int) or None


def order_size_error(count, *, addon_count=0, apply_platform_limit=True):
    """Why an order cannot hold this many units, or None. Add-ons only count towards the technical ceiling."""
    limit = platform_order_limit() if apply_platform_limit else None
    if limit is None or count <= limit:
        if count + addon_count <= MAX_UNITS_PER_ORDER:
            return None
        limit = MAX_UNITS_PER_ORDER
    return _("You cannot select more than %(max)s products per order.") % {"max": limit}


class ExhibitionProduct(LoggedModel):
    """An exhibition or sponsorship package the event sells.

    Exhibition products are their own data, kept apart from the Tickets products: they are
    managed only under Exhibition and never show up in the ticket shop. The fields follow
    the Tickets product so both behave alike.
    """

    objects = ExhibitionProductQuerySet.as_manager()

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_products",
    )
    category = models.ForeignKey(
        ExhibitionProductCategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="products",
        verbose_name=_("Category"),
    )
    name = I18nCharField(max_length=255, verbose_name=_("Product name"))
    description = I18nTextField(
        verbose_name=_("Description"),
        help_text=_("This is shown below the product name in lists."),
        null=True,
        blank=True,
    )
    picture = models.ImageField(
        verbose_name=_("Product picture"),
        upload_to=exhibition_product_picture_path,
        max_length=255,
        blank=True,
        null=True,
    )
    price = models.DecimalField(
        verbose_name=_("Price"),
        max_digits=13,
        decimal_places=2,
        default=0,
    )
    tax_rule = models.ForeignKey(
        ExhibitionTaxRule,
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="products",
        verbose_name=_("Sales tax"),
        help_text=_("Only standard tax rules without reverse charge or custom country rules are supported."),
    )
    original_price = models.DecimalField(
        verbose_name=_("Original price"),
        blank=True,
        null=True,
        max_digits=13,
        decimal_places=2,
        help_text=_(
            "If set, this will be displayed next to the current price to show that the current price is a "
            "discounted one. This is just a cosmetic setting and will not actually impact pricing."
        ),
    )
    free_price = models.BooleanField(
        default=False,
        verbose_name=_("Free price input"),
        help_text=_(
            "If this option is active, your users can choose the price themselves. The minimum "
            "and maximum prices can be configured below. If not configured, the product price is "
            "used as the minimum. You could use this e.g. to collect additional donations for your "
            "event. This is currently not supported for products that are bought as an add-on to "
            "other products."
        ),
    )
    free_price_min = models.DecimalField(
        verbose_name=_("Minimum price"),
        help_text=_(
            "The minimum price a user has to enter. If left empty, the product price will be used as the minimum."
        ),
        max_digits=13,
        decimal_places=2,
        null=True,
        blank=True,
    )
    free_price_max = models.DecimalField(
        verbose_name=_("Maximum price"),
        help_text=_("The maximum price a user can enter. If left empty, there is no upper limit."),
        max_digits=13,
        decimal_places=2,
        null=True,
        blank=True,
    )
    active = models.BooleanField(default=True, verbose_name=_("Active"))
    available_from = models.DateTimeField(
        verbose_name=_("Available from"),
        null=True,
        blank=True,
        help_text=_("This product will not be sold before the given date."),
    )
    available_until = models.DateTimeField(
        verbose_name=_("Available until"),
        null=True,
        blank=True,
        help_text=_("This product will not be sold after the given date."),
    )
    position = models.IntegerField(default=0)
    purpose = models.CharField(
        max_length=16,
        choices=ExhibitionProductPurpose.choices,
        default=ExhibitionProductPurpose.SPONSORSHIP,
        verbose_name=_("Product purpose"),
    )
    includes_booth = models.BooleanField(
        default=True,
        verbose_name=_("Includes exhibition booth"),
        help_text=_(
            "Sponsorships come with a booth unless you turn this off, for example for a purely "
            "digital package. Exhibition products always include one."
        ),
    )
    min_per_order = models.PositiveIntegerField(
        verbose_name=_("Minimum amount per order"),
        null=True,
        blank=True,
        help_text=_(
            "This product can only be bought if it is added to the order at least this many times. If you keep "
            "the field empty or set it to 0, there is no special limit for this product."
        ),
    )
    max_per_order = models.PositiveIntegerField(
        verbose_name=_("Maximum amount per order"),
        null=True,
        blank=True,
        help_text=_(
            "This product can only be bought at most this many times within one order. If you keep the field "
            "empty or set it to 0, there is no special limit for this product. The limit for the maximum "
            "number of products in the whole order applies regardless."
        ),
    )
    require_approval = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name=_("Buying this product requires approval"),
        help_text=_(
            "If this product is part of an order, the order stays pending approval until you confirm "
            "it. Payment and completion are blocked until then. Use this for packages that only "
            "selected applicants should receive."
        ),
    )
    allow_waitinglist = models.BooleanField(
        default=True,
        db_default=True,
        verbose_name=_("Generate waiting list for this product"),
        help_text=_(
            "If the waiting list is enabled for the event and this product sells out, buyers can "
            "join a waiting list for it."
        ),
    )
    start_next_variation_on_sellout = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name=_("Start the next variation as soon as the current one sells out"),
        help_text=_(
            "If this is checked and variations have sales periods, the next variation "
            "(by position) goes on sale immediately when the previous one is sold out, "
            'even before its "Available from" date.'
        ),
    )

    class Meta:
        verbose_name = _("Exhibition product")
        verbose_name_plural = _("Exhibition products")
        ordering = ("position", "id")

    @property
    def localized_name(self):
        return localize_event_text(self.name) or ""

    @property
    def is_exhibition(self):
        return self.purpose == ExhibitionProductPurpose.EXHIBITION

    @property
    def is_sponsorship(self):
        return self.purpose == ExhibitionProductPurpose.SPONSORSHIP

    @property
    def consumes_booth_capacity(self):
        """Only products that come with physical exhibition space take up a booth."""
        return self.includes_booth

    def is_available_by_time(self, now_dt=None):
        now_dt = now_dt or timezone.now()
        if self.available_from and self.available_from > now_dt:
            return False
        if self.available_until and self.available_until < now_dt:
            return False
        return True

    def is_available(self, now_dt=None):
        """Whether the product is on sale, going by its active flag and its availability window."""
        return self.active and self.is_available_by_time(now_dt)

    def remaining_capacity(self, quota_cache=None, *, count_waitinglist=True):
        """How many more can be sold going by the product's quotas, or None when nothing limits it.

        Products with variations are limited through each variation's quotas instead. When
        ``count_waitinglist`` is True (shop display), unassigned waiters and active invites reserve
        capacity. When False (invite assignment), only sold positions and active invites count,
        matching ticket ``check_quotas(count_waitinglist=…)``. ``quota_cache`` always counts waiters.
        """
        if self.has_variations:
            return None
        if quota_cache is not None and count_waitinglist:
            return quota_cache.product_remaining(self)
        remaining = []
        for quota in self.quotas.all():
            if quota.size is None:
                continue
            used = quota.count_used(count_waitinglist=count_waitinglist)
            remaining.append(max(quota.size - used, 0))
        return min(remaining) if remaining else None

    def validate_tax_rule(self):
        if self.tax_rule_id and (self.tax_rule.event_id != self.event_id):
            raise ExhibitionOrderError(
                _("This exhibition product has an unsupported tax rule. Please contact the organizer.")
            )

    def calculate_tax(self, price, *, base_price_is="auto", currency=None):
        """Configured prices follow the rule's inclusive/exclusive setting, as in Tickets.

        Exhibition checkout has no structured invoice country or verified VAT ID;
        country-specific rules are therefore rejected before order placement.
        """
        price = Decimal(price)
        if self.tax_rule_id:
            currency = currency or get_exhibition_currency(self.event)
            taxed = self.tax_rule.tax(price, base_price_is=base_price_is, currency=currency)
            # Match ticket get_price rounding (including zero-decimal currencies).
            gross = round_decimal(taxed.gross, currency)
            net = round_decimal(taxed.net, currency)
            return TaxedPrice(gross=gross, net=net, tax=gross - net, rate=taxed.rate, name=taxed.name)
        return TaxedPrice(gross=price, net=price, tax=Decimal("0.00"), rate=Decimal("0.00"), name="")

    def price_in_basis(self, price, basis, *, currency=None):
        if basis == "auto" or not self.tax_rule_id:
            return Decimal(price)
        taxed = self.calculate_tax(price, currency=currency)
        return taxed.net if basis == "net" else taxed.gross

    def shop_display_price(self, price, *, base_price_is="auto", currency=None):
        if not self.tax_rule_id:
            return Decimal(price)
        taxed = self.calculate_tax(price, base_price_is=base_price_is, currency=currency)
        return taxed.net if exhibition_display_net_prices(self.event) else taxed.gross

    @property
    def shop_min_price(self):
        return self.shop_display_price(self.effective_min_price)

    @property
    def shop_price(self):
        return self.shop_display_price(self.price)

    @property
    def shop_tax_label(self):
        if not self.tax_rule_id or not self.tax_rule.rate:
            return ""
        label = (
            _("plus %(rate)s%% %(tax)s") if exhibition_display_net_prices(self.event) else _("incl. %(rate)s%% %(tax)s")
        )
        return label % {
            "rate": floatformat(self.tax_rule.rate, -2),
            "tax": localize_event_text(self.tax_rule.name) or _("taxes"),
        }

    @property
    def effective_max_per_order(self):
        """The organizer's maximum per order, never above the technical ceiling."""
        return min(self.max_per_order or MAX_UNITS_PER_ORDER, MAX_UNITS_PER_ORDER)

    @property
    def smallest_order(self):
        """The fewest units one order can hold, which is also what a waiting-list invite reserves."""
        return max(self.min_per_order or 1, 1)

    def can_cover_smallest_order(self, remaining):
        """Whether ``remaining`` places (None for unlimited) are enough for the smallest order."""
        return remaining is None or remaining >= self.smallest_order

    def order_limit_error(self, count):
        """Why ``count`` of this product cannot be in one order, or None when the amount is allowed."""
        if count and count > self.effective_max_per_order:
            return _("You cannot select more than %(max)s products of the product %(product)s.") % {
                "max": self.effective_max_per_order,
                "product": self,
            }
        if count and self.min_per_order and count < self.min_per_order:
            return _("You need to select at least %(min)s products of the product %(product)s.") % {
                "min": self.min_per_order,
                "product": self,
            }
        return None

    def original_price_for_display(self, price, variation=None, *, currency=None):
        """Return a cosmetic comparison price only when it is higher than the current price.

        A variation's original price takes precedence over the product's original price,
        which serves as the fallback for variations without their own comparison price.
        """
        original_price = (
            variation.original_price if variation and variation.original_price is not None else self.original_price
        )
        if original_price is not None:
            original_price = self.shop_display_price(original_price, currency=currency)
            if price.is_finite() and original_price > price:
                return original_price
        return None

    MAX_FREE_PRICE = Decimal("100000000")

    @property
    def effective_min_price(self):
        """The lower bound for free-price input (product price when min is unset or lower)."""
        return self._effective_min_price()

    def _effective_min_price(self, variation=None):
        base_price = variation.display_price if variation is not None else self.price
        if self.free_price and self.free_price_min is not None:
            return max(base_price, self.free_price_min)
        return base_price

    def resolve_custom_price(
        self, custom_price=None, *, validate_bounds=True, variation=None, price_basis="auto", currency=None
    ):
        """Resolve the chosen amount in its displayed net/gross basis, like ticket get_price.

        Fixed prices and the configured bounds always use the tax rule's configured price basis.
        """
        if not self.free_price:
            return variation.display_price if variation is not None else self.price
        currency = currency or get_exhibition_currency(self.event)
        effective_min = self.price_in_basis(self._effective_min_price(variation), price_basis, currency=currency)
        effective_max = (
            self.price_in_basis(self.free_price_max, price_basis, currency=currency)
            if self.free_price_max is not None
            else None
        )
        if custom_price is None or custom_price == "":
            custom_price = effective_min
        if not isinstance(custom_price, Decimal):
            try:
                custom_price = Decimal(str(custom_price).replace(",", ".").strip())
            except (InvalidOperation, ValueError) as exc:
                raise ExhibitionOrderError(_("Please enter a valid price.")) from exc
        if not custom_price.is_finite() or custom_price < 0:
            raise ExhibitionOrderError(_("Please enter a valid price."))
        if custom_price > self.MAX_FREE_PRICE:
            raise ExhibitionOrderError(_("The entered price exceeds the permitted maximum."))

        if validate_bounds:
            if effective_max is not None and custom_price > effective_max:
                raise ExhibitionOrderError(
                    _(
                        "The entered price exceeds the permitted maximum. "
                        "The price range is %(min)s to %(max)s %(currency)s."
                    )
                    % {"min": effective_min, "max": effective_max, "currency": currency}
                )
            if custom_price < effective_min:
                if effective_max is not None:
                    raise ExhibitionOrderError(
                        _(
                            "The entered price is below the permitted minimum. "
                            "The price range is %(min)s to %(max)s %(currency)s."
                        )
                        % {"min": effective_min, "max": effective_max, "currency": currency}
                    )
                raise ExhibitionOrderError(
                    _("The entered price is below the permitted minimum. The minimum price is %(min)s %(currency)s.")
                    % {"min": effective_min, "currency": currency}
                )
        chosen = max(custom_price, effective_min)
        # Ticket pricing applies tax before rounding gross and net, so retain the
        # exact buyer-entered amount until calculate_tax for taxed display-basis prices.
        return chosen if self.tax_rule_id and price_basis != "auto" else round_decimal(chosen, currency)

    @property
    def has_variations(self):
        """Whether buyers must pick a variation (only active ones count)."""
        prefetched = getattr(self, "_prefetched_objects_cache", {}).get("variations")
        if prefetched is not None:
            return any(variation.active for variation in prefetched)
        return self.active_variations().exists()

    def active_variations(self):
        return self.variations.filter(active=True)

    def save(self, *args, **kwargs):
        """Saving settles the booth rule, so no caller can store another answer."""
        if self._state.adding:
            get_exhibition_currency(self.event, initialize=True)
            if not self.position:
                self.position = get_next_product_position(self.event)
        if self.is_exhibition and not self.includes_booth:
            self.includes_booth = True
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"includes_booth"}
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.localized_name or str(self.name)


class ExhibitionProductVariation(models.Model):
    """A named option under an exhibition product, such as booth size or package tier."""

    product = models.ForeignKey(
        ExhibitionProduct,
        on_delete=models.CASCADE,
        related_name="variations",
    )
    value = I18nCharField(max_length=255, verbose_name=_("Variation name"))
    description = I18nTextField(
        verbose_name=_("Description"),
        help_text=_("This is shown below the variation name in lists."),
        null=True,
        blank=True,
    )
    active = models.BooleanField(default=True, verbose_name=_("Active"))
    position = models.PositiveIntegerField(default=0, verbose_name=_("Position"))
    price = models.DecimalField(
        decimal_places=2,
        max_digits=13,
        null=True,
        blank=True,
        verbose_name=_("Price"),
        help_text=_("Leave empty to use the product's price."),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    original_price = models.DecimalField(
        verbose_name=_("Original price"),
        blank=True,
        null=True,
        max_digits=13,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text=_(
            "If set, this will be displayed next to the current price to show that the current price is a "
            "discounted one. This is just a cosmetic setting and will not actually impact pricing."
        ),
    )
    available_from = models.DateTimeField(
        verbose_name=_("Available from"),
        null=True,
        blank=True,
        help_text=_("When this variation goes on sale. Leave empty to use the product's sales start."),
    )
    available_until = models.DateTimeField(
        verbose_name=_("Available until"),
        null=True,
        blank=True,
        help_text=_(
            "After this time the variation can no longer be bought. Leave empty to use the product's sales end."
        ),
    )

    class Meta:
        verbose_name = _("Exhibition product variation")
        verbose_name_plural = _("Exhibition product variations")
        ordering = ("position", "id")

    @property
    def localized_name(self):
        return localize_event_text(self.value) or ""

    @property
    def display_price(self):
        return self.price if self.price is not None else self.product.price

    @property
    def shop_price(self):
        return self.product.shop_display_price(self.display_price)

    @property
    def shop_original_price(self):
        return self.product.shop_display_price(self.original_price) if self.original_price is not None else None

    @property
    def effective_min_price(self):
        return self.product._effective_min_price(self)

    @property
    def shop_min_price(self):
        return self.product.shop_display_price(self.effective_min_price)

    def _previous_active_variation(self):
        """Return the previous active variation of the same product by position, if any."""
        siblings = getattr(self.product, "_prefetched_objects_cache", {}).get("variations")
        if siblings is not None:
            previous = None
            for variation in sorted(siblings, key=lambda v: (v.position, v.pk or 0)):
                if variation.pk == self.pk:
                    return previous
                if variation.active:
                    previous = variation
            return None
        return (
            self.product.variations.filter(active=True)
            .filter(Q(position__lt=self.position) | Q(position=self.position, pk__lt=self.pk))
            .order_by("-position", "-pk")
            .first()
        )

    def _opened_early_by_sellout(self, quota_cache=None):
        if not self.product.start_next_variation_on_sellout:
            return False
        previous = self._previous_active_variation()
        if previous is None:
            return False
        return previous.remaining_capacity(quota_cache) == 0

    def is_available_by_time(self, now_dt=None):
        """Whether this variation is inside its sales period (or opened early on previous sellout)."""
        now_dt = now_dt or timezone.now()
        if self.available_until and self.available_until < now_dt:
            return False
        if self.available_from and self.available_from > now_dt:
            return self._opened_early_by_sellout()
        return True

    def is_available(self, now_dt=None):
        """Whether this variation is active and currently open for sale."""
        if not self.active:
            return False
        return self.is_available_by_time(now_dt)

    def remaining_capacity(self, quota_cache=None):
        """How many more of this variation can be sold, or None when nothing limits it."""
        if quota_cache is not None:
            return quota_cache.variation_remaining(self)
        quotas = (
            ExhibitionQuota.objects.filter(Q(variations=self) | Q(products=self.product_id)).distinct().with_usage()
        )
        remaining = [quota.remaining for quota in quotas if quota.size is not None]
        return min(remaining) if remaining else None

    def __str__(self):
        return self.localized_name or str(self.value)


class ExhibitionProductAddOn(models.Model):
    """An add-on rule allowing products of a category to be attached to an exhibition package."""

    base_product = models.ForeignKey(
        ExhibitionProduct,
        on_delete=models.CASCADE,
        related_name="addons",
    )
    addon_category = models.ForeignKey(
        ExhibitionProductCategory,
        on_delete=models.CASCADE,
        related_name="addon_to",
        verbose_name=_("Category"),
    )
    min_count = models.PositiveIntegerField(
        default=0,
        verbose_name=_("Minimum number"),
    )
    max_count = models.PositiveIntegerField(
        default=1,
        verbose_name=_("Maximum number"),
    )
    price_included = models.BooleanField(
        default=False,
        verbose_name=_("Add-Ons are included in the price"),
        help_text=_(
            "If selected, adding add-ons to this product is free, even if the add-ons would normally cost "
            "money individually."
        ),
    )
    multi_allowed = models.BooleanField(
        default=False,
        verbose_name=_("Allow the same product to be selected multiple times"),
    )
    position = models.PositiveIntegerField(
        default=0,
        verbose_name=_("Position"),
    )

    class Meta:
        verbose_name = _("Exhibition product add-on")
        verbose_name_plural = _("Exhibition product add-ons")
        unique_together = (("base_product", "addon_category"),)
        ordering = ("position", "id")

    def clean(self):
        if self.min_count > self.max_count:
            raise ValidationError(_("The minimum number of add-ons cannot be greater than the maximum number."))

    @staticmethod
    def clean_categories(event, product, addon, new_category):
        if new_category and event != new_category.event:
            raise ValidationError(_("The add-on's category must belong to the same event as the product."))
        if product is not None and product.pk:
            for existing in product.addons.all():
                if (addon is None or existing.pk != addon.pk) and existing.addon_category == new_category:
                    raise ValidationError(_("The product already has an add-on of this category."))

    def __str__(self):
        return f"{self.base_product} -> {self.addon_category}"


class ExhibitionOrderStatus(models.TextChoices):
    PENDING = "pending", _("Pending")
    PAID = "paid", _("Paid")
    CANCELLED = "cancelled", _("Cancelled")
    EXPIRED = "expired", _("Expired")


RESERVING_ORDER_STATUSES = (ExhibitionOrderStatus.PENDING, ExhibitionOrderStatus.PAID)

ORDER_CODE_CHARSET = "ABCDEFGHJKLMNPQRSTUVWXYZ379"


class ExhibitionOrderStateError(Exception):
    """An order was asked for a status it cannot reach from its current one."""


class ExhibitionOrderError(Exception):
    """An exhibition order could not be placed as requested."""


class ExhibitionQuotaExceeded(ExhibitionOrderError):
    """A quota has no capacity left for the products asked for."""


class ExhibitionOrderLimitError(ExhibitionOrderError):
    """The order breaks a product's minimum or maximum amount per order; the message is shown to the buyer."""


def generate_exhibition_order_code(event):
    while True:
        code = get_random_string(length=settings.ENTROPY["order_code"], allowed_chars=ORDER_CODE_CHARSET)
        if not banned(code) and not ExhibitionOrder.objects.filter(event=event, code=code).exists():
            return code


def i18n_texts(value):
    """Every translation of an i18n value, trimmed and casefolded for comparing names."""
    data = value.data if isinstance(value, LazyI18nString) else value
    texts = data.values() if isinstance(data, dict) else [data]
    return {str(text).strip().casefold() for text in texts if text}


def find_order_organizations(order):
    """The organisations of the same name as the order's, since one email can manage several organisations."""
    name = (order.organization_name or order.name).strip().casefold()
    if not name:
        return []
    return [
        organization
        for organization in ExhibitorInfo.objects.filter(event=order.event).order_by("pk")
        if name in i18n_texts(organization.name)
    ]


class ExhibitionOrderQuerySet(models.QuerySet):
    def for_organization(self, organization):
        """Orders linked to an organisation, either as a whole or through one of their booths."""
        booths = ExhibitionOrderPosition.objects.filter(order=OuterRef("pk"), organization=organization)
        return self.filter(Q(organization=organization) | Exists(booths))


def group_tax_amounts(taxes):
    amounts = defaultdict(Decimal)
    for name, rate, amount in taxes:
        if name or amount:
            label = name if isinstance(name, str) else str(localize_event_text(name) or "")
            amounts[(label, rate)] += amount
    return [{"name": name, "rate": rate, "amount": amount} for (name, rate), amount in sorted(amounts.items())]


class ExhibitionOrder(LoggedModel):
    """A purchase of exhibition products, kept apart from the ticket orders."""

    objects = ExhibitionOrderQuerySet.as_manager()

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_orders",
    )
    code = models.CharField(max_length=16, verbose_name=_("Order code"))
    secret = models.CharField(max_length=32, default=generate_order_secret)
    status = models.CharField(
        max_length=16,
        choices=ExhibitionOrderStatus.choices,
        default=ExhibitionOrderStatus.PENDING,
        db_index=True,
        verbose_name=_("Status"),
    )
    organization_name = models.CharField(max_length=255, blank=True, verbose_name=_("Organization"))
    name = models.CharField(max_length=255, verbose_name=_("Contact name"))
    email = models.EmailField(verbose_name=_("Email"))
    phone = models.CharField(max_length=64, blank=True, verbose_name=_("Phone number"))
    website = models.URLField(max_length=200, blank=True, verbose_name=_("Website"))
    billing_address = models.TextField(blank=True, verbose_name=_("Billing address"))
    vat_id = models.CharField(max_length=64, blank=True, verbose_name=_("VAT ID"))
    total = models.DecimalField(max_digits=13, decimal_places=2, verbose_name=_("Total"))
    currency = models.CharField(max_length=10, verbose_name=_("Currency"))
    payment_provider = models.CharField(max_length=255, blank=True, verbose_name=_("Payment method"))
    payment_reference = models.CharField(max_length=255, blank=True, verbose_name=_("Payment reference"))
    payment_date = models.DateTimeField(null=True, blank=True, verbose_name=_("Payment date"))
    expires = models.DateTimeField(null=True, blank=True, verbose_name=_("Expiration date"))
    require_approval = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name=_("Requires approval"),
        help_text=_("This order must be approved by an organizer before it can be paid or completed."),
    )
    created = models.DateTimeField(auto_now_add=True, verbose_name=_("Order date"))
    organization = models.ForeignKey(
        ExhibitorInfo,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="exhibition_orders",
        verbose_name=_("Organization"),
    )

    class Meta:
        verbose_name = _("Exhibition order")
        verbose_name_plural = _("Exhibition orders")
        ordering = ("-created", "-id")
        constraints = [
            models.UniqueConstraint(fields=["event", "code"], name="exhibition_order_code_unique_per_event"),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding:
            self.code = self.code or generate_exhibition_order_code(self.event)
            self.currency = self.currency or get_exhibition_currency(self.event, initialize=True)
        return super().save(*args, **kwargs)

    @cached_property
    def tax_breakdown(self):
        return group_tax_amounts(
            (position.tax_name, position.tax_rate, position.tax_value) for position in self.positions.all()
        )

    @property
    def display_net_prices(self):
        return exhibition_display_net_prices(self.event)

    @property
    def tax_total(self):
        return sum((row["amount"] for row in self.tax_breakdown), Decimal("0.00"))

    @property
    def net_total(self):
        return self.total - self.tax_total

    def nested_positions(self):
        """Base positions with each add-on listed immediately under its parent.

        Insertion order from two-pass ``bulk_create`` puts every base position
        before every add-on, so id-ordered querysets do not nest. Views that
        render an order should use this list instead.
        """
        positions = list(self.positions.select_related("product").all())
        addons_by_base = defaultdict(list)
        bases = []
        for position in positions:
            if position.addon_to_id is None:
                bases.append(position)
            else:
                addons_by_base[position.addon_to_id].append(position)
        nested = []
        for base in bases:
            nested.append(base)
            nested.extend(addons_by_base.pop(base.pk, []))
        for orphaned in addons_by_base.values():
            nested.extend(orphaned)
        return nested

    @property
    def has_unresolved_stripe_checkout(self):
        return bool(self.pk and self.stripe_checkouts.filter(state__in=UNRESOLVED_STRIPE_STATES).exists())

    @property
    def can_be_marked_paid(self):
        return (
            self.status in (ExhibitionOrderStatus.PENDING, ExhibitionOrderStatus.EXPIRED)
            and not self.require_approval
            and not self.has_unresolved_stripe_checkout
        )

    @property
    def can_be_cancelled(self):
        return self.status != ExhibitionOrderStatus.CANCELLED and not self.has_unresolved_stripe_checkout

    @property
    def can_be_approved(self):
        return self.status == ExhibitionOrderStatus.PENDING and self.require_approval

    @property
    def can_be_denied(self):
        return self.can_be_approved

    @property
    def can_download_invoice(self):
        """An invoice is only issued once the order has been paid."""
        return self.status == ExhibitionOrderStatus.PAID

    def mark_paid(self, *, provider="", reference="", user=None):
        """Record a received payment and link the organisation; an expired order needs its quota room back."""
        if self.require_approval:
            raise ExhibitionOrderStateError(f"Order {self.code} still requires approval before payment.")
        with transaction.atomic():
            self._transition(
                {ExhibitionOrderStatus.PENDING, ExhibitionOrderStatus.EXPIRED},
                ExhibitionOrderStatus.PAID,
                LOG_ORDER_PAID,
                user,
                check=self._reclaim_quota_capacity,
                payment_provider=provider or self.payment_provider,
                payment_reference=reference,
                payment_date=timezone.now(),
            )
            self.link_organization(user=user)

    def approve(self, *, user=None):
        """Clear the approval hold so the buyer can pay, or confirm a free order immediately."""
        from datetime import timedelta

        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if not current.require_approval or current.status != ExhibitionOrderStatus.PENDING:
                raise ExhibitionOrderStateError(f"Order {self.code} is not pending approval.")
            self.require_approval = False
            update_fields = ["require_approval"]
            if self.total:
                days = self.event.settings.get("payment_term_days", as_type=int) or 14
                self.expires = timezone.now() + timedelta(days=days)
                update_fields.append("expires")
            self.save(update_fields=update_fields)
            self.log_action(LOG_ORDER_APPROVED, user=user)
            if not self.total:
                # Same identifier as orders.FREE_PAYMENT_PROVIDER; avoid importing orders here.
                self.mark_paid(provider="free", user=user)

    def deny(self, *, user=None):
        """Reject an order awaiting approval and release any reserved quota."""
        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if not current.require_approval or current.status != ExhibitionOrderStatus.PENDING:
                raise ExhibitionOrderStateError(f"Order {self.code} is not pending approval.")
            self.require_approval = False
            self.status = ExhibitionOrderStatus.CANCELLED
            self.save(update_fields=["require_approval", "status"])
            self.log_action(LOG_ORDER_DENIED, user=user)
            self.release_organization(user=user)

    def cancel(self, *, user=None, assign_waitinglist=True):
        with transaction.atomic():
            self._transition(
                {ExhibitionOrderStatus.PENDING, ExhibitionOrderStatus.PAID, ExhibitionOrderStatus.EXPIRED},
                ExhibitionOrderStatus.CANCELLED,
                LOG_ORDER_CANCELLED,
                user,
            )
            # Keep cancelled rows out of approval-pending filters/queries.
            if self.require_approval:
                self.require_approval = False
                self.save(update_fields=["require_approval"])
            self.release_organization(user=user)
        if assign_waitinglist:
            from .waitinglist import trigger_assignment

            trigger_assignment(self.event, user=user)

    def change_payment_provider(self, provider, *, user=None):
        """Switch a pending order to another payment method, as a buyer retrying the payment does."""
        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if (
                current.status != ExhibitionOrderStatus.PENDING
                or current.require_approval
                or current.has_unresolved_stripe_checkout
            ):
                raise ExhibitionOrderStateError(f"Order {self.code} is not awaiting a new payment method.")
            previous = current.payment_provider
            self.payment_provider = provider
            self.save(update_fields=["payment_provider"])
            self.log_action(LOG_ORDER_PAYMENT_CHANGED, data={"old_provider": previous, "provider": provider}, user=user)

    @property
    def linked_organizations(self):
        """Every profile of this order: one per booth, or the one an order without booths belongs to."""
        return list(
            ExhibitorInfo.objects.filter(Q(pk=self.organization_id) | Q(exhibition_order_positions__order=self))
            .order_by("pk")
            .distinct()
        )

    def link_organization(self, user=None):
        """Give each booth of a paid order its own profile, as every ticket stands for its own attendee.

        A profile of the same name that has no paid booth yet is reused before a new one is created.
        Products without a booth belong to the order's first profile, add-ons to that of their base product.
        """
        positions = list(self.positions.all())
        addons = defaultdict(list)
        for position in positions:
            if position.addon_to_id:
                addons[position.addon_to_id].append(position)
        bases = [position for position in positions if not position.addon_to_id]
        booths = [position for position in bases if position.includes_booth]
        others = [position for position in bases if not position.includes_booth]

        candidates = find_order_organizations(self)
        if self.organization and self.organization not in candidates:
            candidates.insert(0, self.organization)
        if booths:
            taken = self._organizations_with_a_booth()
            candidates = [organization for organization in candidates if organization.pk not in taken]
        elif self.organization:
            candidates = [self.organization]

        first = None
        for index, booth in enumerate(booths or [None]):
            members = ([booth, *addons[booth.pk]] if booth else []) + (others if index == 0 else [])
            if index == 0:
                members += [addon for position in others for addon in addons[position.pk]]
            organization = self._assign_organization(candidates.pop(0) if candidates else None, members, user)
            if booth and booth.organization_id != organization.pk:
                booth.organization = organization
                booth.save(update_fields=["organization"])
            first = first or organization
        if self.organization_id != first.pk:
            self.organization = first
            self.save(update_fields=["organization"])
        return first

    def _organizations_with_a_booth(self):
        """Profiles that already stand for a booth of another paid order."""
        booths = ExhibitionOrderPosition.objects.filter(
            order__event=self.event,
            order__status=ExhibitionOrderStatus.PAID,
            includes_booth=True,
            addon_to__isnull=True,
        ).exclude(order=self)
        # Orders paid before booths had their own profile only carry the link on the order.
        return {own or shared for own, shared in booths.values_list("organization_id", "order__organization_id")}

    def _assign_organization(self, organization, positions, user):
        """Create or reuse a profile and give it the roles that its products come with."""
        is_sponsor = any(position.is_sponsorship for position in positions)
        has_booth = any(position.includes_booth for position in positions)
        changed = {}
        created = organization is None
        if created:
            organization = ExhibitorInfo.objects.create(
                event=self.event,
                name=self.organization_name or self.name,
                email=self.email,
                url=self.website or None,
                is_sponsor=is_sponsor,
                is_exhibitor=has_booth,
                source_order=self,
            )
        else:
            if not organization.active and organization.source_order_id:
                changed["active"] = True
            if is_sponsor and not organization.is_sponsor:
                changed["is_sponsor"] = True
                changed["sponsor_position"] = get_next_sponsor_position(self.event, organization.sponsor_group)
            if has_booth and not organization.is_exhibitor:
                changed["is_exhibitor"] = True
                changed["exhibitor_position"] = get_next_exhibitor_position(self.event)
            for name, value in changed.items():
                setattr(organization, name, value)
            if changed:
                organization.save(update_fields=list(changed))
        organization.log_action(
            LOG_ORGANIZATION_ORDERED,
            data={"exhibition_order": self.code, "created": created, "changed": list(changed)},
            user=user,
        )
        return organization

    def release_organization(self, user=None):
        """Hide the profiles an order created once no paid order or accepted request keeps them."""
        for organization in self.linked_organizations:
            self._release(organization, user)

    def _release(self, organization, user):
        if not organization.active or not organization.source_order_id:
            return
        other_orders = ExhibitionOrder.objects.for_organization(organization).exclude(pk=self.pk)
        if other_orders.filter(status=ExhibitionOrderStatus.PAID).exists():
            return
        if organization.source_requests.filter(state__in=ACCEPTED_REQUEST_STATES).exists():
            return
        was_published = organization.published
        organization.active = False
        organization.published = False
        organization.save(update_fields=["active", "published"])
        organization.log_action(LOG_ORGANIZATION_ORDER_CANCELLED, data={"exhibition_order": self.code}, user=user)
        if was_published:
            organization.log_action(LOG_ORGANIZATION_UNPUBLISHED, user=user)

    def expire(self):
        self._transition(
            {ExhibitionOrderStatus.PENDING},
            ExhibitionOrderStatus.EXPIRED,
            LOG_ORDER_EXPIRED,
            None,
        )
        from .waitinglist import trigger_assignment

        trigger_assignment(self.event)

    def _reclaim_quota_capacity(self, current):
        """An expired order released its quota capacity, so reviving it needs that capacity back."""
        if current.status == ExhibitionOrderStatus.EXPIRED:
            reserve_quota_capacity(
                [
                    (position.product, position.variation)
                    for position in self.positions.select_related("product", "variation")
                ]
            )

    def _transition(self, allowed_from, status, action, user, check=None, **fields):
        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if current.status not in allowed_from or current.has_unresolved_stripe_checkout:
                raise ExhibitionOrderStateError(f"Order {self.code} cannot change from {current.status} to {status}.")
            if check:
                check(current)
            fields["status"] = status
            for name, value in fields.items():
                setattr(self, name, value)
            self.save(update_fields=list(fields))
            self.log_action(
                action,
                data={key: str(value) for key, value in fields.items() if key != "status"},
                user=user,
            )

    def __str__(self):
        return self.code


class ExhibitionStripeCheckoutState(models.TextChoices):
    OPEN = "open", _("Awaiting Stripe payment")
    PAID = "paid", _("Paid")
    EXPIRED = "expired", _("Expired")
    FAILED = "failed", _("Failed")
    REVIEW = "review", _("Requires organizer review")


UNRESOLVED_STRIPE_STATES = (ExhibitionStripeCheckoutState.OPEN, ExhibitionStripeCheckoutState.REVIEW)


class ExhibitionStripeCheckout(models.Model):
    """An independent Stripe attempt. No ticket OrderPayment or raw card details are stored."""

    order = models.ForeignKey(ExhibitionOrder, on_delete=models.CASCADE, related_name="stripe_checkouts")
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    state = models.CharField(
        max_length=16, choices=ExhibitionStripeCheckoutState.choices, default=ExhibitionStripeCheckoutState.OPEN
    )
    session_id = models.CharField(max_length=255, blank=True, null=True, unique=True)
    payment_intent = models.CharField(max_length=255, blank=True, default="")
    # Hosted attempts from older deployments remain reconcilable. New buyer
    # payments use Stripe Elements and an independent PaymentIntent.
    kind = models.CharField(
        max_length=16, choices=(("hosted", _("Hosted checkout")), ("card", _("Credit card"))), default="hosted"
    )
    payment_method_id = models.CharField(max_length=255, blank=True, default="")
    amount_minor = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=10)
    stripe_account = models.CharField(max_length=255, blank=True, default="")
    stripe_destination = models.CharField(max_length=255, blank=True, default="")
    stripe_api_account = models.CharField(max_length=255)
    livemode = models.BooleanField()
    success_url = models.URLField(max_length=2048)
    cancel_url = models.URLField(max_length=2048)
    created = models.DateTimeField(auto_now_add=True)
    checked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["order"],
                condition=Q(state__in=UNRESOLVED_STRIPE_STATES),
                name="exhibition_stripe_checkout_one_unresolved",
            ),
        ]
        indexes = [models.Index(fields=["state", "checked_at"], name="exhibition_stripe_check_idx")]


class ExhibitionRefundState(models.TextChoices):
    PENDING = "pending", _("Pending")
    DONE = "done", _("Done")
    CANCELLED = "cancelled", _("Cancelled")
    FAILED = "failed", _("Failed")


class ExhibitionRefundMethod(models.TextChoices):
    MANUAL = "manual", _("Manual refund")
    STRIPE = "stripe", _("Refund to original payment method (Stripe)")


class ExhibitionOrderRefund(models.Model):
    """A refund recorded separately from Ticket payments and Exhibition order entitlements.

    Manual refunds are transfers outside the system and stay pending until an
    organizer confirms completion. The original payment is captured for history;
    verified Stripe payments can also be refunded directly through the provider.
    """

    order = models.ForeignKey(ExhibitionOrder, on_delete=models.CASCADE, related_name="refunds")
    request_id = models.UUIDField(default=uuid.uuid4, editable=False)
    amount = models.DecimalField(max_digits=13, decimal_places=2, verbose_name=_("Amount"))
    currency = models.CharField(max_length=10, verbose_name=_("Currency"))
    state = models.CharField(
        max_length=16,
        choices=ExhibitionRefundState.choices,
        default=ExhibitionRefundState.PENDING,
        verbose_name=_("Status"),
    )
    method = models.CharField(
        max_length=16, choices=ExhibitionRefundMethod.choices, default=ExhibitionRefundMethod.MANUAL
    )
    provider_refund_id = models.CharField(max_length=255, blank=True)
    provider_started_at = models.DateTimeField(null=True, blank=True)
    original_provider = models.CharField(max_length=255, blank=True)
    original_payment_reference = models.CharField(max_length=255, blank=True)
    reference = models.CharField(max_length=255, blank=True, verbose_name=_("Refund reference"))
    comment = models.TextField(blank=True, verbose_name=_("Refund reason"))
    created = models.DateTimeField(auto_now_add=True, verbose_name=_("Created"))
    execution_date = models.DateTimeField(null=True, blank=True, verbose_name=_("Completed"))
    cancel_order = models.BooleanField(default=False)

    class Meta:
        ordering = ("created", "pk")
        constraints = [
            models.UniqueConstraint(fields=("order", "request_id"), name="exhibition_refund_request_unique_per_order"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="exhibition_refund_amount_positive"),
        ]
        verbose_name = _("Exhibition order refund")
        verbose_name_plural = _("Exhibition order refunds")

    @property
    def can_be_processed(self):
        return self.state == ExhibitionRefundState.PENDING and self.method == ExhibitionRefundMethod.MANUAL

    @property
    def can_check_provider(self):
        return self.state == ExhibitionRefundState.PENDING and self.method == ExhibitionRefundMethod.STRIPE


class ExhibitionOrderPosition(models.Model):
    """One product bought in an exhibition order, with its name, purpose, booth and price as sold."""

    order = models.ForeignKey(
        ExhibitionOrder,
        on_delete=models.CASCADE,
        related_name="positions",
    )
    product = models.ForeignKey(
        ExhibitionProduct,
        on_delete=models.RESTRICT,
        related_name="order_positions",
        verbose_name=_("Product"),
    )
    variation = models.ForeignKey(
        ExhibitionProductVariation,
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="order_positions",
        verbose_name=_("Variation"),
    )
    name = I18nCharField(max_length=255, verbose_name=_("Product name"))
    purpose = models.CharField(
        max_length=16,
        choices=ExhibitionProductPurpose.choices,
        verbose_name=_("Product purpose"),
    )
    includes_booth = models.BooleanField(default=False, verbose_name=_("Includes exhibition booth"))
    price = models.DecimalField(max_digits=13, decimal_places=2, verbose_name=_("Price"))
    tax_rate = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    tax_value = models.DecimalField(max_digits=13, decimal_places=2, default=0)
    tax_name = models.CharField(max_length=190, blank=True, default="")
    addon_to = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="addons",
        verbose_name=_("Add-on to"),
    )
    organization = models.ForeignKey(
        ExhibitorInfo,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="exhibition_order_positions",
        verbose_name=_("Organization"),
        help_text=_("The profile this booth belongs to. Only booths have one of their own."),
    )

    class Meta:
        ordering = ("order", "id")

    @classmethod
    def _position_name(cls, product, variation=None):
        if variation is None:
            return product.name
        product_data = getattr(product.name, "data", None) or {"en": str(product.name)}
        variation_data = getattr(variation.value, "data", None) or {"en": str(variation.value)}
        combined = {}
        for locale in set(product_data) | set(variation_data):
            product_label = product_data.get(locale) or product_data.get("en") or next(iter(product_data.values()), "")
            variation_label = (
                variation_data.get(locale) or variation_data.get("en") or next(iter(variation_data.values()), "")
            )
            combined[locale] = (
                f"{product_label} – {variation_label}"
                if product_label and variation_label
                else (product_label or variation_label)
            )
        return LazyI18nString(combined)

    @classmethod
    def for_product(cls, order, product, *, variation=None, addon_to=None, price=None, taxed_price=None):
        if variation is not None and variation.product_id != product.pk:
            raise ExhibitionOrderError("Variation does not belong to the selected product.")
        if price is None:
            price = variation.display_price if variation is not None else product.price
        if taxed_price is None:
            product.validate_tax_rule()
            taxed_price = product.calculate_tax(price, currency=order.currency)
        return cls(
            order=order,
            product=product,
            variation=variation,
            name=cls._position_name(product, variation),
            purpose=product.purpose,
            includes_booth=product.includes_booth,
            price=taxed_price.gross,
            tax_rate=taxed_price.rate,
            tax_value=taxed_price.tax,
            tax_name=str(localize_event_text(taxed_price.name) or ""),
            addon_to=addon_to,
        )

    @property
    def net_price(self):
        return self.price - self.tax_value

    @property
    def is_addon(self):
        return self.addon_to_id is not None

    @property
    def localized_name(self):
        return localize_event_text(self.name) or ""

    @property
    def is_sponsorship(self):
        return self.purpose == ExhibitionProductPurpose.SPONSORSHIP

    def __str__(self):
        return self.localized_name or str(self.name)


class ExhibitionOrderQuestion(BaseExhibitionQuestion):
    """A custom order form field, asked to buyers of the products it is assigned to, as in Tickets."""

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_order_questions",
    )
    products = models.ManyToManyField(
        ExhibitionProduct,
        related_name="order_questions",
        blank=True,
        verbose_name=_("Products"),
        help_text=_("This field will be asked to buyers of the selected products."),
    )

    class Meta(BaseExhibitionQuestion.Meta):
        pass


class ExhibitionOrderQuestionOption(models.Model):
    question = models.ForeignKey(
        ExhibitionOrderQuestion,
        on_delete=models.CASCADE,
        related_name="options",
    )
    answer = I18nCharField(verbose_name=_("Response"))
    position = models.IntegerField(default=0)

    class Meta:
        ordering = ("position", "id")

    def __str__(self):
        return localize_event_text(self.answer) or str(self.answer)


class ExhibitionOrderAnswer(AnswerDisplayMixin, models.Model):
    order = models.ForeignKey(
        ExhibitionOrder,
        on_delete=models.CASCADE,
        related_name="answers",
    )
    question = models.ForeignKey(
        ExhibitionOrderQuestion,
        on_delete=models.RESTRICT,
        related_name="answers",
    )
    answer = models.TextField(blank=True)
    file = models.FileField(upload_to=exhibition_order_answer_path, null=True, blank=True)
    options = models.ManyToManyField(ExhibitionOrderQuestionOption, related_name="answers")

    class Meta:
        unique_together = ("question", "order")


def order_questions_for(products):
    """The active custom fields assigned to any of the products, each once, in form order."""
    product_ids = [product.pk for product in products]
    asked = ExhibitionOrderQuestion.products.through.objects.filter(exhibitionproduct_id__in=product_ids)
    return (
        ExhibitionOrderQuestion.objects.filter(active=True, pk__in=asked.values("exhibitionorderquestion_id"))
        .prefetch_related("options")
        .order_by("position", "pk")
    )


def generate_waiting_list_invite_code():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return get_random_string(length=16, allowed_chars=alphabet)


class ExhibitionWaitingListException(Exception):
    """Raised when a waiting-list invite cannot be sent."""


class ExhibitionWaitingListMailError(ExhibitionWaitingListException):
    """Invite reservation was rolled back because delivery failed; other waiters may still be served."""


def exhibition_general_settings(event):
    return ExhibitorSettings.objects.filter(event=event).first() or ExhibitorSettings(event=event)


def waiting_list_sales_open(event):
    """Whether an exhibition invite can be sent for this event now."""
    if not event.live:
        return False
    settings_obj = exhibition_general_settings(event)
    if not settings_obj.web_sales_open:
        return False
    if settings_obj.general_settings_configured or settings_obj.presale_end:
        return True
    now = timezone.now()
    if event.date_to:
        return now <= event.date_to
    # A one-day event without an explicit end date ends after its local event day.
    return now.astimezone(event.timezone).date() <= event.date_from.astimezone(event.timezone).date()


class ExhibitionWaitingListEntry(LoggedModel):
    """Someone waiting for a sold-out exhibition product, mirroring ticket waiting lists."""

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_waitinglistentries",
        verbose_name=_("Event"),
    )
    product = models.ForeignKey(
        ExhibitionProduct,
        on_delete=models.CASCADE,
        related_name="waitinglistentries",
        verbose_name=_("Product"),
        help_text=_("The product the buyer is waiting for."),
    )
    created = models.DateTimeField(verbose_name=_("On waiting list since"), auto_now_add=True)
    name = models.CharField(max_length=255, verbose_name=_("Name"), blank=True, default="")
    email = models.EmailField(verbose_name=_("E-mail address"))
    locale = models.CharField(max_length=190, default="en")
    priority = models.IntegerField(default=0)
    invite_code = models.CharField(
        max_length=32,
        null=True,
        blank=True,
        unique=True,
        verbose_name=_("Assigned invite code"),
    )
    invite_valid_until = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Invite valid until"),
    )
    invite_redeemed_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Invite redeemed at"),
    )
    redeemed_order = models.ForeignKey(
        "ExhibitionOrder",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="waitinglist_entries",
        verbose_name=_("Redeemed order"),
    )

    class Meta:
        verbose_name = _("Exhibition waiting list entry")
        verbose_name_plural = _("Exhibition waiting list entries")
        ordering = ("-priority", "created")

    def __str__(self):
        return f"{self.email} waits for {self.product}"

    @property
    def has_active_invite(self):
        return bool(
            self.invite_code
            and self.invite_redeemed_at is None
            and self.invite_valid_until
            and self.invite_valid_until > timezone.now()
        )

    @property
    def is_waiting(self):
        return self.invite_code is None and self.invite_redeemed_at is None

    def clean(self):
        ExhibitionWaitingListEntry.clean_duplicate(self.email, self.product, self.pk)
        ExhibitionWaitingListEntry.clean_product(self.event, self.product)

    @staticmethod
    def clean_product(event, product):
        if product.event_id != event.pk:
            raise ValidationError(_("The selected product does not belong to this event."))

    @staticmethod
    def clean_duplicate(email, product, pk=None):
        qs = ExhibitionWaitingListEntry.objects.filter(
            product=product,
            email__iexact=email,
            invite_code__isnull=True,
            invite_redeemed_at__isnull=True,
        )
        if pk:
            qs = qs.exclude(pk=pk)
        if qs.exists():
            raise ValidationError(
                _(
                    "You are already on this waiting list! We will notify you as soon as a "
                    "package becomes available for you."
                )
            )

    def send_invite(self, *, user=None, hours=None):
        """Reserve capacity with an invite code and email the buyer, like a ticket waiting-list voucher."""
        from eventyay.base.services.mail import mail

        from . import mail as exhibition_mail

        if self.invite_code or self.invite_redeemed_at:
            raise ExhibitionWaitingListException(_("An invite has already been sent to this person."))
        if not waiting_list_sales_open(self.event):
            raise ExhibitionWaitingListException(_("Sales are not currently running for this event."))
        if not self.product.is_available():
            raise ExhibitionWaitingListException(_("This product is not currently on sale."))
        if self.product.has_variations:
            raise ExhibitionWaitingListException(_("Waiting lists are not available for products with variations."))
        if not self.product.can_cover_smallest_order(self.product.remaining_capacity(count_waitinglist=False)):
            raise ExhibitionWaitingListException(_("This product is currently not available."))

        settings_obj = ExhibitorSettings.objects.filter(event=self.event).first()
        hours = hours if hours is not None else (settings_obj.waiting_list_hours if settings_obj else 48)
        if hours < 1:
            raise ExhibitionWaitingListException(_("Waiting-list invites must be valid for at least one hour."))

        with transaction.atomic():
            entry = type(self).objects.select_for_update().filter(pk=self.pk).first()
            if entry is None:
                raise ExhibitionWaitingListException(_("This waiting list entry no longer exists."))
            self.refresh_from_db()
            if self.invite_code or self.invite_redeemed_at:
                raise ExhibitionWaitingListException(_("An invite has already been sent to this person."))
            # Lock quotas before the capacity check so concurrent invites cannot oversell.
            quota_ids = list(self.product.quotas.order_by("pk").values_list("pk", flat=True))
            if quota_ids:
                list(ExhibitionQuota.objects.select_for_update().filter(pk__in=quota_ids).order_by("pk"))
            if not waiting_list_sales_open(self.event):
                raise ExhibitionWaitingListException(_("Sales are not currently running for this event."))
            if not self.product.is_available():
                raise ExhibitionWaitingListException(_("This product is not currently on sale."))
            if self.product.has_variations:
                raise ExhibitionWaitingListException(_("Waiting lists are not available for products with variations."))
            if not self.product.can_cover_smallest_order(self.product.remaining_capacity(count_waitinglist=False)):
                raise ExhibitionWaitingListException(_("This product is currently not available."))

            code = generate_waiting_list_invite_code()
            while type(self).objects.filter(invite_code=code).exists():
                code = generate_waiting_list_invite_code()
            self.invite_code = code
            self.invite_valid_until = timezone.now() + timedelta(hours=hours)
            self.invite_redeemed_at = None
            self.redeemed_order = None
            self.save(update_fields=["invite_code", "invite_valid_until", "invite_redeemed_at", "redeemed_order"])
            self.log_action(LOG_WAITINGLIST_INVITE, user=user, data={"invite_code": code, "hours": hours})

        subject, body = exhibition_mail.rendered_waiting_list_invite(self)
        try:
            mail(
                self.email,
                subject,
                LazyI18nString(body),
                None,
                self.event,
                locale=self.locale,
            )
        except Exception:
            # Release the reservation so auto-assign / manual retry can recover.
            type(self).objects.filter(pk=self.pk, invite_code=code).update(
                invite_code=None,
                invite_valid_until=None,
            )
            self.invite_code = None
            self.invite_valid_until = None
            raise ExhibitionWaitingListMailError(_("The invite email could not be sent. Please try again.")) from None

    def mark_redeemed(self, order):
        updated = (
            type(self)
            .objects.filter(pk=self.pk, invite_redeemed_at__isnull=True)
            .update(
                invite_redeemed_at=timezone.now(),
                redeemed_order=order,
            )
        )
        if not updated:
            raise ExhibitionWaitingListException(_("This waiting-list invite has already been redeemed."))
        self.refresh_from_db(fields=["invite_redeemed_at", "redeemed_order"])


def waiting_list_units():
    """Places held by waiting-list entries: each one takes its product's smallest possible order."""
    return Coalesce(Sum(Greatest(Coalesce("product__min_per_order", Value(1)), Value(1))), 0)


def waiting_list_capacity_filter():
    """Active invites always count. Uninvited waiters count only while their queue is open."""
    active_invite = Q(
        invite_code__isnull=False,
        invite_redeemed_at__isnull=True,
        invite_valid_until__gt=timezone.now(),
    )
    enabled_events = ExhibitorSettings.objects.filter(waiting_list_enabled=True).values("event_id")
    uninvited_open_queue = Q(
        invite_code__isnull=True,
        invite_redeemed_at__isnull=True,
        product__allow_waitinglist=True,
        product__event_id__in=enabled_events,
    )
    return active_invite | uninvited_open_queue


class ExhibitionQuotaQuerySet(models.QuerySet):
    def with_usage(self):
        """Annotate real order positions, waiting-list reservations and total capacity used."""
        product_sold = (
            ExhibitionOrderPosition.objects.filter(
                product__quotas=OuterRef("pk"),
                order__status__in=RESERVING_ORDER_STATUSES,
            )
            .order_by()
            .values("product__quotas")
            .annotate(count=Count("pk"))
            .values("count")
        )
        waiting = (
            ExhibitionWaitingListEntry.objects.filter(product__quotas=OuterRef("pk"))
            .filter(waiting_list_capacity_filter())
            .order_by()
            .values("product__quotas")
            .annotate(count=waiting_list_units())
            .values("count")
        )
        # Exclude positions already covered by quota.products so a position matching both links counts once.
        variation_sold = (
            ExhibitionOrderPosition.objects.filter(
                variation__quotas=OuterRef("pk"),
                order__status__in=RESERVING_ORDER_STATUSES,
            )
            .exclude(product__quotas=OuterRef("pk"))
            .order_by()
            .values("variation__quotas")
            .annotate(count=Count("pk"))
            .values("count")
        )
        return self.annotate(
            _product_used=Coalesce(Subquery(product_sold), 0),
            _variation_used=Coalesce(Subquery(variation_sold), 0),
            _waiting_used=Coalesce(Subquery(waiting), 0),
        ).annotate(
            sold=F("_product_used") + F("_variation_used"),
            reserved=F("_waiting_used"),
            used=F("_product_used") + F("_variation_used") + F("_waiting_used"),
        )


class ExhibitionQuota(LoggedModel):
    """A limit on how many of its products can be sold; a booth capacity quota only holds booth products."""

    objects = ExhibitionQuotaQuerySet.as_manager()

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_quotas",
    )
    name = models.CharField(max_length=200, verbose_name=_("Name"))
    size = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("Total capacity"),
        help_text=_("Leave empty for an unlimited number of sales."),
    )
    booth_capacity = models.BooleanField(
        default=False,
        verbose_name=_("Booth capacity"),
        help_text=_(
            "This quota counts the physical exhibition booths, so only products that include a booth can be "
            "added to it."
        ),
    )
    products = models.ManyToManyField(
        ExhibitionProduct,
        related_name="quotas",
        blank=True,
        verbose_name=_("Products"),
    )
    variations = models.ManyToManyField(
        ExhibitionProductVariation,
        related_name="quotas",
        blank=True,
        verbose_name=_("Variations"),
    )

    class Meta:
        verbose_name = _("Exhibition quota")
        verbose_name_plural = _("Exhibition quotas")
        ordering = ("name", "id")

    def positions_against_quota(self):
        """Positions that consume a place in this quota."""
        return (
            ExhibitionOrderPosition.objects.filter(
                order__status__in=RESERVING_ORDER_STATUSES,
            )
            .filter(Q(product__in=self.products.all()) | Q(variation__in=self.variations.all()))
            .distinct()
        )

    def count_used(self, *, count_waitinglist=True):
        used = self.positions_against_quota().count()
        if count_waitinglist:
            used += self.count_waitinglist()
        else:
            used += self.count_active_invites()
        return used

    def count_waitinglist(self):
        """Places held by unassigned waiters on an open queue, plus active (unredeemed, unexpired) invites."""
        return (
            ExhibitionWaitingListEntry.objects.filter(product__quotas=self)
            .filter(waiting_list_capacity_filter())
            .aggregate(units=waiting_list_units())["units"]
        )

    def count_active_invites(self):
        """Places held by active invites (like ticket vouchers with block_quota)."""
        return ExhibitionWaitingListEntry.objects.filter(
            product__quotas=self,
            invite_code__isnull=False,
            invite_redeemed_at__isnull=True,
            invite_valid_until__gt=timezone.now(),
        ).aggregate(units=waiting_list_units())["units"]

    def matches_item(self, product, variation=None):
        """Whether a product/variation selection consumes a place in this quota."""
        if variation is not None and self.variations.filter(pk=variation.pk).exists():
            return True
        return self.products.filter(pk=product.pk).exists()

    @property
    def remaining(self):
        """Places left, or None for an unlimited quota; reads the ``with_usage()`` annotation when present."""
        if self.size is None:
            return None
        used = self.used if hasattr(self, "used") else self.count_used()
        return max(self.size - used, 0)

    def __str__(self):
        return self.name


class ExhibitionQuotaCache:
    """Quota usage for one event, loaded once so a page can check many products and variations."""

    def __init__(self, event):
        quotas = {quota.pk: quota for quota in ExhibitionQuota.objects.filter(event=event).with_usage()}
        self._by_product = defaultdict(list)
        self._by_variation = defaultdict(list)
        product_links = ExhibitionQuota.products.through.objects.filter(exhibitionquota_id__in=quotas)
        for quota_id, product_id in product_links.values_list("exhibitionquota_id", "exhibitionproduct_id"):
            self._by_product[product_id].append(quotas[quota_id])
        variation_links = ExhibitionQuota.variations.through.objects.filter(exhibitionquota_id__in=quotas)
        for quota_id, variation_id in variation_links.values_list(
            "exhibitionquota_id", "exhibitionproductvariation_id"
        ):
            self._by_variation[variation_id].append(quotas[quota_id])

    @staticmethod
    def _remaining(quotas):
        remaining = [quota.remaining for quota in quotas if quota.size is not None]
        return min(remaining) if remaining else None

    def product_remaining(self, product):
        return self._remaining(self._by_product.get(product.pk, ()))

    def variation_remaining(self, variation):
        quotas = {quota.pk: quota for quota in self._by_product.get(variation.product_id, ())}
        quotas.update((quota.pk, quota) for quota in self._by_variation.get(variation.pk, ()))
        return self._remaining(quotas.values())


def reserve_quota_capacity(items, *, ignore_invite=None):
    """Lock quotas for the selected products/variations and raise if one lacks room.

    ``items`` is a sequence of products or ``(product, variation)`` pairs. A bare product
    means no variation. Add-ons are passed as products without variations.
    """
    normalized = []
    for item in items:
        if isinstance(item, tuple):
            product, variation = item
        else:
            product, variation = item, None
        normalized.append((product, variation))

    product_ids = [product.pk for product, _variation in normalized]
    variation_ids = [variation.pk for _product, variation in normalized if variation is not None]
    quota_ids = set(
        ExhibitionQuota.products.through.objects.filter(exhibitionproduct_id__in=product_ids).values_list(
            "exhibitionquota_id", flat=True
        )
    )
    if variation_ids:
        quota_ids |= set(
            ExhibitionQuota.variations.through.objects.filter(
                exhibitionproductvariation_id__in=variation_ids
            ).values_list("exhibitionquota_id", flat=True)
        )
    if not quota_ids:
        return
    quotas = ExhibitionQuota.objects.select_for_update().filter(pk__in=quota_ids).order_by("pk")
    for quota in quotas:
        if quota.size is None:
            continue
        quota_product_ids = set(quota.products.values_list("pk", flat=True))
        quota_variation_ids = set(quota.variations.values_list("pk", flat=True))
        needed = 0
        names = []
        for product, variation in normalized:
            matches = product.pk in quota_product_ids or (variation is not None and variation.pk in quota_variation_ids)
            if matches:
                needed += 1
                names.append(f"{product} – {variation}" if variation is not None else str(product))
        used = quota.count_used(count_waitinglist=False)
        if ignore_invite and ignore_invite.product_id in quota_product_ids and ignore_invite.has_active_invite:
            used = max(used - ignore_invite.product.smallest_order, 0)
        if needed and used + needed > quota.size:
            raise ExhibitionQuotaExceeded(f"{', '.join(names)} is sold out.")


class ExhibitorTag(models.Model):
    exhibitor = models.ForeignKey(ExhibitorInfo, on_delete=models.CASCADE, related_name="tags")
    name = models.CharField(max_length=50)
    use_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("exhibitor", "name")
        ordering = ["-use_count", "name"]

    def __str__(self):
        return f"{self.name} ({self.exhibitor.name})"


class ExhibitorVoucher(models.Model):
    """A pool code handed to an organization; kept without one after deletion if it was emailed or used."""

    exhibitor = models.ForeignKey(
        ExhibitorInfo, on_delete=models.SET_NULL, null=True, blank=True, related_name="vouchers"
    )
    voucher = models.OneToOneField(Voucher, on_delete=models.CASCADE, related_name="exhibitor_link")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created",)

    def __str__(self):
        holder = self.exhibitor.name if self.exhibitor_id else "deleted organization"
        return f"{self.voucher.code} ({holder})"


class OrganizationVoucherState(models.TextChoices):
    NOT_SENT = "not_sent", _("Not sent")
    OUTBOX = "outbox", _("In outbox")
    SENT = "sent", _("Sent — not claimed")
    PARTIAL = "partial", _("Partly claimed")
    CLAIMED = "claimed", _("Claimed")


class ExhibitorDevice(models.Model):
    exhibitor = models.ForeignKey(ExhibitorInfo, on_delete=models.CASCADE, related_name="devices")
    device = models.OneToOneField(Device, on_delete=models.CASCADE, related_name="exhibitor_link")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created", "pk")

    def __str__(self):
        return f"{self.device.name} ({self.exhibitor.name})"


class ExhibitionEmailQueue(LoggedModel):
    """A single email queued for one recipient, with placeholders already rendered."""

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_email_queue",
    )
    exhibition_request = models.ForeignKey(
        ExhibitionRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="emails",
    )
    exhibitor = models.ForeignKey(
        ExhibitorInfo,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="emails",
    )
    exhibition_order = models.ForeignKey(
        ExhibitionOrder,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="emails",
    )
    batch = models.UUIDField(null=True, blank=True, db_index=True)
    role = models.CharField(max_length=40, blank=True, default="", db_index=True)
    to_email = models.EmailField(verbose_name=_("Recipient"))
    subject = models.CharField(max_length=255, verbose_name=_("Subject"))
    body = models.TextField(verbose_name=_("Body"))
    reply_to = models.CharField(max_length=255, blank=True, default="")
    locale = models.CharField(max_length=32, blank=True, default="")
    attachment = models.ForeignKey(
        "base.CachedFile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    scheduled_at = models.DateTimeField(null=True, blank=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Queued email")
        verbose_name_plural = _("Queued emails")
        ordering = ("-created",)

    def __str__(self):
        state = "sent" if self.sent_at else "pending"
        return f"{self.to_email} · {state} · {self.subject}"

    DELIVERY_FIELDS = ("to_email", "subject", "body", "reply_to", "locale", "attachment_id")

    def send(self, requestor=None):
        """Deliver the email via core mail() and mark it sent, holding the row so a concurrent discard waits.

        A composed email whose recipient has left its group since it was queued is dropped instead of sent.
        Returns whether this call delivered the email.
        """
        from eventyay.base.services.mail import mail

        from .mail import still_in_compose_group

        if self.sent_at:
            return False

        with transaction.atomic():
            current = (
                type(self)
                .objects.select_for_update()
                .filter(pk=self.pk, sent_at__isnull=True)
                .values(*self.DELIVERY_FIELDS)
                .first()
            )
            if current is None:
                return False
            for name, value in current.items():
                setattr(self, name, value)
            if not still_in_compose_group(self):
                self.log_action(
                    LOG_EMAIL_SKIPPED,
                    user=requestor,
                    data={"to": self.to_email, "subject": self.subject},
                )
                self.delete()
                return False
            mail(
                email=self.to_email,
                subject=self.subject,
                template=LazyI18nString(self.body),
                # The queue contains already-rendered Exhibition content;
                # do not let core mail inject Ticket meta_* values again.
                context=None,
                event=self.event,
                locale=self.locale or None,
                auto_email=False,
                event_reply_to=self.reply_to or None,
                attach_cached_files=[self.attachment_id] if self.attachment_id else None,
            )
            self.sent_at = timezone.now()
            self.scheduled_at = None
            self.save(update_fields=["sent_at", "scheduled_at", "updated"])
            self.log_action(
                LOG_EMAIL_SENT,
                user=requestor,
                data={"to": self.to_email, "subject": self.subject},
            )
        return True

    send.alters_data = True


class ExhibitionEmailDraft(models.Model):
    """A composed email saved for later, kept as the organizer left it and never queued or sent.

    Queued rows hold text already rendered for one recipient, so a draft instead keeps
    the raw subject and body with their placeholders, plus the recipient choices.
    """

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_email_drafts",
    )
    exhibition_request = models.ForeignKey(
        ExhibitionRequest,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="email_drafts",
    )
    states = models.JSONField(default=list, blank=True)
    organization_type = models.CharField(max_length=40, blank=True, default="")
    # Clearing the group would widen the draft's audience, so a group stays while drafts filter by it.
    sponsor_group = models.ForeignKey(
        SponsorGroup,
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="email_drafts",
    )
    organizations = models.JSONField(default=list, blank=True)
    subject = I18nCharField(max_length=255, null=True, blank=True, verbose_name=_("Subject"))
    body = I18nTextField(null=True, blank=True, verbose_name=_("Body"))
    scheduled_at = models.DateTimeField(null=True, blank=True)
    attachment = models.ForeignKey(
        "base.CachedFile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    FORM_FIELDS = (
        "states",
        "organization_type",
        "sponsor_group",
        "organizations",
        "subject",
        "body",
        "scheduled_at",
        "attachment",
    )

    class Meta:
        verbose_name = _("Email draft")
        verbose_name_plural = _("Email drafts")
        ordering = ("-updated", "-pk")

    def __str__(self):
        return str(self.subject or "") or str(_("(no subject)"))

    def form_initial(self):
        """Compose form values that restore this draft for editing."""
        return {name: getattr(self, name) for name in self.FORM_FIELDS}

    def fill_from_form(self, cleaned_data):
        """Copy the compose form's values onto the draft; fields the form leaves out keep their defaults."""
        for name in self.FORM_FIELDS:
            if name in cleaned_data and name != "attachment":
                setattr(self, name, cleaned_data[name])
        if "attachment" in cleaned_data:
            self.attachment = cleaned_data["attachment"] or None
        self.states = list(self.states or [])
        self.organizations = list(self.organizations or [])

    def recipient_count(self):
        """How many addresses this draft would reach if queued now, resolved the way the compose form does."""
        from .mail import compose_recipient_emails, resolve_compose_recipients

        if self.exhibition_request_id:
            exhibition_requests, profiles = [self.exhibition_request], ()
        else:
            exhibition_requests, profiles = resolve_compose_recipients(
                self.event,
                organizations=self.organizations or (),
                states=self.states or (),
                organization_type=self.organization_type,
                sponsor_group=self.sponsor_group,
            )
        return len(compose_recipient_emails(exhibition_requests, profiles))


class ExhibitionCustomEmailTemplate(models.Model):
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="exhibition_custom_email_templates",
    )
    name = models.CharField(max_length=190, verbose_name=_("Template name"))
    subject = I18nCharField(max_length=255, verbose_name=_("Subject"))
    body = I18nTextField(verbose_name=_("Body"), blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Custom email template")
        verbose_name_plural = _("Custom email templates")
        ordering = ("name",)

    def __str__(self):
        return self.name
