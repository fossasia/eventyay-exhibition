import json
import logging
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlencode

from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import UploadedFile
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Count, Exists, F, Max, Min, OuterRef, Prefetch, Q
from django.db.models.deletion import RestrictedError
from django.forms.models import inlineformset_factory
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _, ngettext
from django.views import View
from django.views.generic import DeleteView, DetailView, FormView, ListView, TemplateView
from eventyay.base.services.system_questions import (
    STATE_REQUIRED,
    get_system_question_base_state,
)
from eventyay.common.utils.language import localize_event_text
from eventyay.control.forms.filter import advanced_filter_count, advanced_filters_open_from_get
from eventyay.control.permissions import EventPermissionRequiredMixin
from eventyay.control.views import CreateView, PaginationMixin, UpdateView

from . import mail as mail_helpers
from .exports import EXPORT_FORMAT_XLSX, EXPORT_FORMATS, OrganizationsExporter, RequestsExporter
from .filters import (
    EmailFilterForm,
    ExhibitorFilterForm,
    OrderFilterForm,
    PublicExhibitorFilterForm,
    RequestFilterForm,
)
from .forms import (
    CallSettingsForm,
    ExhibitionComposeForm,
    ExhibitionCustomEmailTemplateForm,
    ExhibitionDefaultFieldForm,
    ExhibitionEmailQueueForm,
    ExhibitionGeneralSettingsForm,
    ExhibitionLayoutForm,
    ExhibitionMailTemplatesForm,
    ExhibitionOrderBookingForm,
    ExhibitionOrderForm,
    ExhibitionOrderMarkPaidForm,
    ExhibitionOrderPricesForm,
    ExhibitionOrderProductsForm,
    ExhibitionOrderQuestionForm,
    ExhibitionOrderQuestionOptionFormSet,
    ExhibitionProductAddOnForm,
    ExhibitionProductAddOnsFormSet,
    ExhibitionProductCategoryForm,
    ExhibitionProductForm,
    ExhibitionProductVariationForm,
    ExhibitionProductVariationsFormSet,
    ExhibitionQuestionForm,
    ExhibitionQuestionOptionFormSet,
    ExhibitionQuotaForm,
    ExhibitionRequestExtraLinkFormSet,
    ExhibitionRequestForm,
    ExhibitionRequestReviewForm,
    ExhibitionRequestReviewNotesForm,
    ExhibitionRequestSocialLinkFormSet,
    ExhibitorDeviceDefaultsForm,
    ExhibitorDeviceProvisionForm,
    ExhibitorExtraLinkFormSet,
    ExhibitorInfoForm,
    ExhibitorSocialLinkFormSet,
    ExhibitorVoucherBatchForm,
    ExhibitorVoucherDefaultsForm,
    SponsorGroupForm,
    social_link_prefixes,
)
from .invoice import invoice_response
from .mail import order_public_url
from .models import (
    LOG_CALL_SETTINGS_CHANGED,
    LOG_GROUP_ADDED,
    LOG_GROUP_CHANGED,
    LOG_GROUP_DELETED,
    LOG_ORDER_FORM_CHANGED,
    LOG_ORDER_QUESTION_ADDED,
    LOG_ORDER_QUESTION_CHANGED,
    LOG_ORDER_QUESTION_DELETED,
    LOG_ORGANIZATION_ADDED,
    LOG_ORGANIZATION_CHANGED,
    LOG_ORGANIZATION_DELETED,
    LOG_ORGANIZATION_PUBLISHED,
    LOG_ORGANIZATION_UNPUBLISHED,
    LOG_PRODUCT_ADDED,
    LOG_PRODUCT_CATEGORY_ADDED,
    LOG_PRODUCT_CATEGORY_CHANGED,
    LOG_PRODUCT_CATEGORY_DELETED,
    LOG_PRODUCT_CHANGED,
    LOG_PRODUCT_DELETED,
    LOG_QUESTION_ADDED,
    LOG_QUESTION_CHANGED,
    LOG_QUESTION_DELETED,
    LOG_QUOTA_ADDED,
    LOG_QUOTA_CHANGED,
    LOG_QUOTA_DELETED,
    LOG_REQUEST_CHANGED,
    LOG_REQUEST_EMAILED,
    LOG_SETTINGS_CHANGED,
    ORDER_DEFAULT_FIELD_KEYS,
    QUESTION_OPTION_VARIANTS,
    REQUEST_DEFAULT_FIELD_KEYS,
    REQUEST_DEFAULT_FIELDS,
    REQUEST_REVIEW_ACTIONS,
    ExhibitionCustomEmailTemplate,
    ExhibitionEmailDraft,
    ExhibitionEmailQueue,
    ExhibitionOrder,
    ExhibitionOrderAnswer,
    ExhibitionOrderError,
    ExhibitionOrderPosition,
    ExhibitionOrderQuestion,
    ExhibitionOrderQuestionOption,
    ExhibitionOrderStateError,
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitionProductAddOn,
    ExhibitionProductCategory,
    ExhibitionProductVariation,
    ExhibitionQuestion,
    ExhibitionQuestionOption,
    ExhibitionQuota,
    ExhibitionQuotaExceeded,
    ExhibitionRequest,
    ExhibitionRequestState,
    ExhibitionStripeCheckoutState,
    ExhibitorDevice,
    ExhibitorInfo,
    ExhibitorSettings,
    ExhibitorVoucher,
    SponsorGroup,
    exhibition_general_settings,
    get_exhibition_currency,
    get_exhibition_currency_setting,
    get_next_sponsor_group_level,
    lock_exhibition_currency,
    storable_request_field_settings,
)
from .orders import (
    paid_products_lack_payment_method,
    payment_method_names,
    place_exhibition_order,
    send_order_email,
)
from .refunds import refund_summary
from .shop import checkout_session_key, group_by_category, shop_products
from .social_links import serialize_social_link
from .utils import (
    VOUCHER_CSV_FILENAME,
    add_external_image_csp_sources,
    allow_blob_image_previews,
    build_exhibitor_video_embed,
    build_voucher_csv,
    claim_pool_vouchers,
    event_exhibitor_settings,
    invitation_account,
    pending_voucher_emails,
    pool_remaining,
    provision_exhibitor_devices,
    public_exhibitor_sessions,
    public_exhibitors_queryset,
    reset_exhibitor_device_setup,
    resolve_voucher_defaults,
    should_hide_applicant_emails,
    split_vouchers_for_deletion,
    sync_exhibitor_from_request,
    voucher_was_emailed,
    with_voucher_state,
)

logger = logging.getLogger(__name__)


def event_kwargs(event):
    return {
        "organizer": event.organizer.slug,
        "event": event.slug,
    }


def call_access_session_key(event):
    return f"exhibition_call_access_{event.pk}"


def call_auth_urls(event):
    """Log in / registration URLs that send the visitor on to the exhibition request form."""
    next_url = reverse("plugins:exhibition:request.add", kwargs=event_kwargs(event))
    return {
        "call_login_url": f"{reverse('auth.login')}?next={quote(next_url)}",
        "call_register_url": f"{reverse('account_signup')}?next={quote(next_url)}",
    }


def organization_list_url(event, organization_type):
    """URL of the Sponsors or Exhibitors list, defaulting to Exhibitors."""
    route = {
        "sponsor": "plugins:exhibition:sponsors",
        "exhibitor": "plugins:exhibition:exhibitors",
    }.get(organization_type, "plugins:exhibition:exhibitors")
    return reverse(route, kwargs=event_kwargs(event))


def organization_list_type(request, organization):
    """The list a row action on ``organization`` came from: ``?type=`` first, else its own type."""
    organization_type = request.POST.get("type") or request.GET.get("type")
    if organization_type in ("sponsor", "exhibitor"):
        return organization_type
    return "sponsor" if organization.is_sponsor and not organization.is_exhibitor else "exhibitor"


def organization_list_return_url(request, organization):
    """The Exhibitors or Sponsors list page a row action on ``organization`` came from."""
    organization_type = organization_list_type(request, organization)
    return list_return_url(request, organization_list_url(request.event, organization_type))


def with_list_state(request, url):
    """``url`` carrying the ``type`` and ``next`` of the list the page was opened from."""
    params = {key: request.GET[key] for key in ("type", "next") if request.GET.get(key)}
    return f"{url}?{urlencode(params)}" if params else url


def list_return_url(request, list_url):
    """The ``next`` page of ``list_url`` a row action came from, so it keeps its page and filters."""
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    if next_url.startswith(f"{list_url}?"):
        return next_url
    return list_url


def send_request_confirmation(event, exhibition_request, requestor):
    """Send the submission confirmation email once the transaction commits."""
    transaction.on_commit(
        lambda: mail_helpers.queue_request_email(
            event,
            exhibition_request,
            mail_helpers.REQUEST_NEW,
            send_now=True,
            requestor=requestor,
        ),
        robust=True,
    )


def queue_profile_invitation(event, exhibitor):
    """Queue the invitation to edit a created profile in the same transaction, for the organizer to send.

    An exhibitor without an account gets one, and the new-account email with a set-password link.
    """
    email = (exhibitor.email or "").strip()
    if not exhibitor.is_exhibitor or not email:
        return None
    account, needs_password = invitation_account(email)
    return mail_helpers.queue_exhibitor_profile_email(
        event, exhibitor, invited_user=account if needs_password else None
    )


def send_request_organizer_notification(event, exhibition_request, action):
    """Notify eligible organizers once the applicant action commits."""
    transaction.on_commit(lambda: mail_helpers.send_request_organizer_emails(event, exhibition_request, action))


def queue_exhibitor_access_mail(request, exhibitor):
    """Queue the access-credentials email for review, saying so when there is nothing to send."""
    if not (exhibitor.email or "").strip():
        messages.warning(
            request,
            _("No lead scanning email was queued because this profile has no email address on file."),
        )
        return None
    if not mail_helpers.exhibitor_has_devices(exhibitor):
        messages.warning(
            request,
            _(
                "No lead scanning email was queued because this profile has no devices yet. "
                "It will be queued as soon as you add their first device."
            ),
        )
        return None
    if not mail_helpers.devices_awaiting_setup(exhibitor).exists():
        messages.info(
            request,
            _("No lead scanning email was queued because all of this profile's devices are already set up."),
        )
        return None
    queued = mail_helpers.queue_exhibitor_access_email(request.event, exhibitor, requestor=request.user)
    if queued:
        messages.info(request, _("An access-credentials email was placed in the outbox."))
    return queued


def grant_lead_scanning_access(request, exhibitor):
    """Give a profile the event's default devices if they have none, then queue the access email."""
    if not exhibitor.lead_scanning_enabled:
        return None
    exhibitor = ExhibitorInfo.objects.select_for_update().get(pk=exhibitor.pk)
    if not mail_helpers.exhibitor_has_devices(exhibitor):
        count = event_exhibitor_settings(request.event).device_default_count
        if count:
            provision_exhibitor_devices(exhibitor, count, user=request.user)
            messages.info(
                request,
                ngettext(
                    "%(count)d lead-scanning device was created for this profile.",
                    "%(count)d lead-scanning devices were created for this profile.",
                    count,
                )
                % {"count": count},
            )
    return queue_exhibitor_access_mail(request, exhibitor)


def access_newly_granted(exhibitor, previous=None):
    """True when lead scanning or voucher access is enabled and was not before."""
    previous = previous or {}
    return (exhibitor.lead_scanning_enabled and not previous.get("lead_scanning_enabled")) or (
        exhibitor.allow_voucher_access and not previous.get("allow_voucher_access")
    )


def organization_type_of(exhibitor):
    if exhibitor.is_sponsor and exhibitor.is_exhibitor:
        return "both"
    if exhibitor.is_sponsor:
        return "sponsor"
    if exhibitor.is_exhibitor:
        return "exhibitor"
    return None


class PublicEventLoginRequiredMixin(LoginRequiredMixin):
    def get_login_url(self):
        return reverse("auth.login")


class PublicCallEnabledMixin:
    hide_after_deadline = False
    enforce_private = False
    require_call_enabled = True

    def get_exhibition_settings(self):
        return ExhibitorSettings.objects.get_or_create(event=self.request.event)[0]

    def has_private_call_access(self, settings):
        return self.request.session.get(call_access_session_key(self.request.event)) == settings.call_secret

    def can_access_private_call(self, settings):
        return self.has_private_call_access(settings)

    def is_call_open(self, settings):
        return settings.call_enabled and (
            settings.call_is_open or (settings.call_private and self.has_private_call_access(settings))
        )

    def call_is_visible(self, settings):
        """Whether the call itself may be shown, going by its switch, its deadline and its privacy."""
        if self.require_call_enabled and not settings.call_enabled:
            return False
        if self.hide_after_deadline and settings.call_hide_after_deadline and not self.is_call_open(settings):
            return False
        if self.enforce_private and settings.call_private and not self.can_access_private_call(settings):
            return False
        return True

    def page_is_visible(self, settings):
        return self.call_is_visible(settings)

    def dispatch(self, request, *args, **kwargs):
        if not self.page_is_visible(self.get_exhibition_settings()):
            raise Http404()
        return super().dispatch(request, *args, **kwargs)


def export_download_response(exporter, export_format):
    filename, content_type, payload = exporter.render({"_format": export_format})
    if content_type == "text/csv":
        content_type += "; charset=utf-8"
    response = HttpResponse(payload, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store"
    return response


class ClampedPaginationMixin(PaginationMixin):
    """Shows the last page instead of a 404 when the requested page no longer exists."""

    def paginate_queryset(self, queryset, page_size):
        paginator = self.get_paginator(
            queryset,
            page_size,
            orphans=self.get_paginate_orphans(),
            allow_empty_first_page=self.get_allow_empty(),
        )
        number = self.kwargs.get(self.page_kwarg) or self.request.GET.get(self.page_kwarg)
        page = paginator.get_page(paginator.num_pages if number == "last" else number)
        return paginator, page, page.object_list, page.has_other_pages()


class FilteredListMixin(ClampedPaginationMixin):
    """Wires a control-panel FilterForm and pagination into a ListView."""

    selection_field = None

    def build_filter_form(self):
        raise NotImplementedError

    @cached_property
    def filter_form(self):
        return self.build_filter_form()

    def apply_filters(self, queryset):
        if self.filter_form.is_valid():
            return self.filter_form.filter_qs(queryset)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["filter_form"] = self.filter_form
        context["advanced_filters_open"] = advanced_filters_open_from_get(self.filter_form)
        context["advanced_filter_count"] = advanced_filter_count(self.filter_form)
        if self.selection_field:
            context["selectable_ids"] = list(self.object_list.order_by().values_list(self.selection_field, flat=True))
        return context


class DashboardView(EventPermissionRequiredMixin, TemplateView):
    """Landing page for the plugin: headline counts plus the most recent requests."""

    template_name = "exhibitors/dashboard.html"
    permission = (
        "can_change_event_settings",
        "can_view_orders",
        "can_change_exhibition_proposals",
        "is_exhibition_reviewer",
    )

    RECENT_REQUEST_LIMIT = 5

    def can_view_organizations(self):
        return self.request.user.has_event_permission(
            self.request.event.organizer,
            self.request.event,
            ("can_change_event_settings", "can_view_orders"),
            request=self.request,
        )

    def can_review_requests(self):
        return self.request.user.has_event_permission(
            self.request.event.organizer,
            self.request.event,
            ("can_change_event_settings", "can_change_exhibition_proposals", "is_exhibition_reviewer"),
            request=self.request,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        event = self.request.event
        context["show_organizations"] = self.can_view_organizations()
        context["show_requests"] = self.can_review_requests()

        if context["show_organizations"]:
            organizations = ExhibitorInfo.objects.filter(event=event)
            context["exhibitor_count"] = organizations.filter(is_exhibitor=True).count()
            context["sponsor_count"] = organizations.filter(is_sponsor=True).count()

        if context["show_requests"]:
            exhibition_requests = ExhibitionRequest.objects.filter(event=event)
            context["pending_request_count"] = exhibition_requests.filter(
                state=ExhibitionRequestState.SUBMITTED
            ).count()
            context["recent_requests"] = list(
                exhibition_requests.exclude(state=ExhibitionRequestState.DRAFT).order_by("-submitted", "-pk")[
                    : self.RECENT_REQUEST_LIMIT
                ]
            )

        if self.request.user.has_event_permission(
            event.organizer, event, "can_change_event_settings", request=self.request
        ):
            context["exhibition_settings"] = ExhibitorSettings.objects.filter(event=event).first()
        return context


class SettingsView(EventPermissionRequiredMixin, ListView):
    model = ExhibitorInfo
    template_name = "exhibitors/settings.html"
    context_object_name = "exhibitors"
    permission = "can_change_settings"
    active_tab = "exhibitors"

    def get_queryset(self):
        return ExhibitorInfo.objects.filter(event=self.request.event)

    def get_active_tab(self):
        tab = self.request.GET.get("tab") or self.request.POST.get("tab") or self.active_tab
        if tab not in {"general", "exhibitors", "sponsors", "call", "vouchers", "leads"}:
            return "exhibitors"
        return tab

    def get_settings_url(self, tab):
        route_names = {
            "general": "plugins:exhibition:settings.general",
            "call": "plugins:exhibition:settings.call",
            "sponsors": "plugins:exhibition:settings.sponsors",
            "vouchers": "plugins:exhibition:settings.vouchers",
            "leads": "plugins:exhibition:settings.leads",
        }
        route_name = route_names.get(tab, "plugins:exhibition:settings.exhibitors")
        return reverse(
            route_name,
            kwargs=event_kwargs(self.request.event),
        )

    def get_currency_form(self, data=None, for_update=False):
        """Build the independent General currency field.

        The caller must hold an atomic transaction when for_update is True.
        """
        # Importing core event forms during plugin initialization loads CFP phrases too early.
        from .currency import ExhibitionCurrencyForm

        currency_setting = (
            lock_exhibition_currency(self.request.event)
            if for_update
            else get_exhibition_currency_setting(self.request.event)
        )
        return ExhibitionCurrencyForm(data=data, instance=currency_setting)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        settings = ExhibitorSettings.objects.get_or_create(event=self.request.event)[0]
        ctx["settings"] = settings
        ctx["data_access_fields"] = self.get_data_access_fields(kwargs.get("data_access_settings") or settings)
        ctx["device_defaults_form"] = kwargs.get("device_defaults_form") or ExhibitorDeviceDefaultsForm(
            instance=settings
        )
        ctx["layout_form"] = kwargs.get("layout_form") or ExhibitionLayoutForm(
            instance=settings,
            event=self.request.event,
        )
        allow_blob_image_previews(self.request)
        add_external_image_csp_sources(self.request, [settings.visible_layout_url] if settings.layout_image else [])
        ctx["active_tab"] = self.get_active_tab()
        if ctx["active_tab"] == "general":
            ctx["currency_form"] = kwargs.get("currency_form") or self.get_currency_form()
            ctx["general_settings_form"] = kwargs.get("general_settings_form") or self.get_general_settings_form(
                settings
            )

        edit_group_forms = kwargs.get("edit_group_forms", {})
        sponsor_groups = list(
            SponsorGroup.objects.filter(event=self.request.event)
            .annotate(organization_count=Count("organizations"))
            .order_by("level", "pk")
        )
        for group in sponsor_groups:
            group.edit_form = edit_group_forms.get(group.pk) or SponsorGroupForm(
                instance=group,
                event=self.request.event,
                prefix=f"group-{group.pk}",
            )

        ctx["sponsor_groups"] = sponsor_groups
        ctx["add_group_form"] = kwargs.get("add_group_form") or SponsorGroupForm(
            event=self.request.event,
            initial={"level": self.get_next_sponsor_group_level()},
            prefix="new-group",
        )
        ctx["call_settings_form"] = kwargs.get("call_settings_form") or CallSettingsForm(
            instance=settings,
            event=self.request.event,
        )
        ctx["voucher_defaults_form"] = kwargs.get("voucher_defaults_form") or ExhibitorVoucherDefaultsForm(
            instance=settings,
            event=self.request.event,
        )
        ctx["exhibitor_pool_tag"] = settings.voucher_pool_tag
        ctx["exhibitor_pool_remaining"] = pool_remaining(self.request.event, settings.voucher_pool_tag)
        ctx["sponsor_pool_tag"] = settings.sponsor_voucher_pool_tag
        ctx["sponsor_pool_remaining"] = pool_remaining(self.request.event, settings.sponsor_voucher_pool_tag)
        ctx["show_add_group_form"] = kwargs.get("show_add_group_form", False)
        ctx["expanded_group_pk"] = kwargs.get("expanded_group_pk")
        return ctx

    def get_general_settings_form(self, settings, data=None):
        event = self.request.event
        return ExhibitionGeneralSettingsForm(
            data=data,
            instance=settings,
            event=event,
            can_change_protected_metadata=self.request.user.has_organizer_permission(
                event.organizer, "can_change_organizer_settings", request=self.request
            ),
        )

    SYSTEM_QUESTION_FIELD_LABELS = {
        "company": _("Company name"),
        "job_title": _("Job title"),
        "street": _("Address"),
    }

    def get_data_access_fields(self, settings):
        fields = [
            {
                "value": "attendee_name",
                "label": _("Attendee Name"),
                "checked": settings.is_field_allowed("attendee_name"),
            },
            {
                "value": "attendee_email",
                "label": _("Attendee Email"),
                "checked": settings.is_field_allowed("attendee_email"),
            },
        ]
        event = self.request.event
        for field_id, label in self.SYSTEM_QUESTION_FIELD_LABELS.items():
            if get_system_question_base_state(event, field_id) != STATE_REQUIRED:
                continue
            value = f"system_{field_id}"
            fields.append({"value": value, "label": label, "checked": settings.is_field_allowed(value)})

        required_questions = self.request.event.questions.filter(required=True, active=True).order_by("position", "id")
        for question in required_questions:
            value = f"question_{question.pk}"
            fields.append(
                {
                    "value": value,
                    "label": str(question.question),
                    "checked": settings.is_field_allowed(value),
                }
            )
        return fields

    def get_next_sponsor_group_level(self):
        return get_next_sponsor_group_level(self.request.event)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        # All settings tabs share this row. Lock before reading it so a sibling
        # ModelForm save cannot restore stale General fields after another tab saves.
        settings = ExhibitorSettings.objects.select_for_update().get_or_create(event=self.request.event)[0]
        action = request.POST.get("action", "save_exhibitor_settings")
        active_tab = self.get_active_tab()
        # Any form below that fails validation renders the page again, and the list context needs this.
        self.object_list = self.get_queryset()

        if action == "save_general_settings":
            form = self.get_general_settings_form(settings, request.POST)
            currency_form = self.get_currency_form(data=request.POST, for_update=True)
            general_valid = form.is_valid()
            currency_valid = currency_form.is_valid()
            if not general_valid or not currency_valid:
                return self.render_to_response(
                    self.get_context_data(general_settings_form=form, currency_form=currency_form)
                )
            form.save()
            currency_form.save()
            changed = list(form.changed_data) + list(currency_form.changed_data)
            settings.log_action(LOG_SETTINGS_CHANGED, data={"changed": changed}, user=request.user)
            messages.success(request, _("Settings have been saved."))
            return redirect(self.get_settings_url("general"))

        if action == "save_exhibitor_settings":
            allowed_fields = request.POST.getlist("exhibitors_access_voucher")
            layout_form = ExhibitionLayoutForm(
                request.POST,
                request.FILES,
                instance=settings,
                event=self.request.event,
            )
            if not layout_form.is_valid():
                settings.allowed_fields = allowed_fields
                messages.error(self.request, _("We could not save your changes. See below for details."))
                return self.render_to_response(
                    self.get_context_data(layout_form=layout_form, data_access_settings=settings)
                )
            layout_form.instance.allowed_fields = allowed_fields
            layout_form.save()
            settings.log_action(
                LOG_SETTINGS_CHANGED,
                data={"allowed_fields": settings.allowed_fields, "changed": layout_form.changed_data},
                user=request.user,
            )
            messages.success(self.request, _("Settings have been saved."))
            return redirect(self.get_settings_url("exhibitors"))

        if action == "save_lead_settings":
            device_defaults_form = ExhibitorDeviceDefaultsForm(request.POST, instance=settings)
            if not device_defaults_form.is_valid():
                return self.render_to_response(self.get_context_data(device_defaults_form=device_defaults_form))
            device_defaults_form.save()
            settings.log_action(
                LOG_SETTINGS_CHANGED,
                data={"changed": device_defaults_form.changed_data},
                user=request.user,
            )
            messages.success(self.request, _("Settings have been saved."))
            return redirect(self.get_settings_url("leads"))

        if action == "save_voucher_settings":
            voucher_defaults_form = ExhibitorVoucherDefaultsForm(
                request.POST,
                instance=settings,
                event=self.request.event,
            )
            if not voucher_defaults_form.is_valid():
                return self.render_to_response(self.get_context_data(voucher_defaults_form=voucher_defaults_form))
            voucher_defaults_form.save()
            settings.log_action(
                LOG_SETTINGS_CHANGED,
                data={"changed": voucher_defaults_form.changed_data},
                user=request.user,
            )
            messages.success(self.request, _("Settings have been saved."))
            return redirect(self.get_settings_url("vouchers"))

        if action == "save_call_settings":
            form = CallSettingsForm(
                request.POST,
                instance=settings,
                event=request.event,
            )
            if form.is_valid():
                form.save()
                settings.log_action(
                    LOG_CALL_SETTINGS_CHANGED,
                    data={"changed": form.changed_data},
                    user=request.user,
                )
                messages.success(self.request, _("Call settings have been saved."))
                return redirect(self.get_settings_url("call"))
            return self.render_to_response(self.get_context_data(call_settings_form=form))

        if action == "regenerate_call_secret":
            settings.regenerate_call_secret(requestor=request.user)
            messages.success(
                self.request,
                _("A new secret call link has been generated. The old link no longer works."),
            )
            return redirect(self.get_settings_url("call"))

        if action == "add_group":
            form = SponsorGroupForm(
                request.POST,
                event=request.event,
                prefix="new-group",
            )
            if form.is_valid():
                group = form.save(commit=False)
                group.event = request.event
                group.save()
                group.log_action(LOG_GROUP_ADDED, data={"name": group.localized_name}, user=request.user)
                messages.success(self.request, _("Sponsor group added."))
                return redirect(self.get_settings_url("sponsors"))

            messages.error(self.request, _("We could not save your changes. See below for details."))
            return self.render_to_response(
                self.get_context_data(
                    add_group_form=form,
                    show_add_group_form=True,
                )
            )

        if action == "rename_group":
            group = get_object_or_404(SponsorGroup, pk=request.POST.get("group_id"), event=request.event)
            form = SponsorGroupForm(
                request.POST,
                instance=group,
                event=request.event,
                prefix=f"group-{group.pk}",
            )
            if form.is_valid():
                form.save()
                group.log_action(LOG_GROUP_CHANGED, data={"changed": form.changed_data}, user=request.user)
                messages.success(self.request, _("Sponsor group updated."))
                return redirect(self.get_settings_url("sponsors"))

            messages.error(self.request, _("We could not save your changes. See below for details."))
            return self.render_to_response(
                self.get_context_data(
                    edit_group_forms={group.pk: form},
                    expanded_group_pk=group.pk,
                )
            )

        messages.error(self.request, _("Unknown action."))
        return redirect(self.get_settings_url(active_tab))


class ExhibitorListView(EventPermissionRequiredMixin, FilteredListMixin, ListView):
    model = ExhibitorInfo
    permission = ("can_change_event_settings", "can_view_orders")
    template_name = "exhibitors/exhibitor_info.html"
    context_object_name = "exhibitors"
    selection_field = "pk"
    organization_type = None

    def build_filter_form(self):
        return ExhibitorFilterForm(
            data=self.request.GET,
            event=self.request.event,
            organization_type=self.organization_type,
        )

    def get_queryset(self):
        queryset = ExhibitorInfo.objects.filter(event=self.request.event).select_related("sponsor_group")
        queryset = with_voucher_state(queryset, self.request.event)
        if self.organization_type == "sponsor":
            queryset = queryset.filter(is_sponsor=True).order_by("sponsor_position", "name", "pk")
        elif self.organization_type == "exhibitor":
            queryset = queryset.filter(is_exhibitor=True).order_by("exhibitor_position", "name", "pk")
        else:
            queryset = queryset.order_by("name", "pk")
        return self.apply_filters(queryset)

    def get(self, request, *args, **kwargs):
        if request.GET.get("download") == "yes":
            if not request.user.has_event_permission(
                request.event.organizer, request.event, "can_change_event_settings", request=request
            ):
                raise PermissionDenied()
            return self.download()
        return super().get(request, *args, **kwargs)

    def download(self):
        export_format = self.request.GET.get("_format", EXPORT_FORMAT_XLSX)
        if export_format not in EXPORT_FORMATS:
            return HttpResponseBadRequest(_("Unsupported export format."))
        queryset = self.get_queryset()
        selected_pks = self.request.GET.getlist("pk")
        if selected_pks:
            queryset = queryset.filter(pk__in=selected_pks)
        exporter = OrganizationsExporter(self.request, queryset, self.organization_type)
        return export_download_response(exporter, export_format)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["organization_type"] = self.organization_type
        context["reorder_enabled"] = not self.filter_form.filtered and not context["is_paginated"]
        context["send_vouchers_url"] = self.send_vouchers_url()
        context["publish_url"] = self.publish_url()
        context["public_preview_url"] = self.public_preview_url()
        context["query_string"] = self.request.GET.urlencode()
        if self.organization_type == "sponsor":
            context["sponsor_group_sections"] = self.build_sponsor_group_sections(context["exhibitors"])
        return context

    def send_vouchers_url(self):
        """URL of the bulk voucher send action, or ``None`` when the user may not use it."""
        if not self.request.user.has_event_permission(
            self.request.event.organizer, self.request.event, "can_change_event_settings", request=self.request
        ):
            return None
        route = {
            "sponsor": "plugins:exhibition:sponsors.send_vouchers",
            "exhibitor": "plugins:exhibition:exhibitors.send_vouchers",
        }.get(self.organization_type)
        if route is None:
            return None
        return reverse(route, kwargs=event_kwargs(self.request.event))

    def publish_url(self):
        """URL of the publish actions, or ``None`` when the user may not use them."""
        if not self.request.user.has_event_permission(
            self.request.event.organizer, self.request.event, "can_change_event_settings", request=self.request
        ):
            return None
        route = {
            "sponsor": "plugins:exhibition:sponsors.publish",
            "exhibitor": "plugins:exhibition:exhibitors.publish",
        }.get(self.organization_type, "plugins:exhibition:organizations.publish")
        return reverse(route, kwargs=event_kwargs(self.request.event))

    def public_preview_url(self):
        """Public Exhibition page including approved exhibitors that are not published yet."""
        # The public Exhibition page lists exhibitors only, so a sponsor list has nothing to preview there.
        if self.organization_type == "sponsor":
            return None
        return reverse("plugins:exhibition:public_list", kwargs=event_kwargs(self.request.event)) + "?preview=1"

    def build_sponsor_group_sections(self, sponsors):
        groups = list(SponsorGroup.objects.filter(event=self.request.event).order_by("level", "pk"))
        sections = [{"group": group, "organizations": []} for group in groups]
        ungrouped = {"group": None, "organizations": []}
        section_by_group = {group.pk: section for group, section in zip(groups, sections)}
        for sponsor in sponsors:
            section = section_by_group.get(sponsor.sponsor_group_id, ungrouped)
            section["organizations"].append(sponsor)
        return sections + [ungrouped]


class PublicExhibitorBrowsingMixin:
    """The exhibitors a visitor browses, or an organizer previews, and the filters narrowing them."""

    @cached_property
    def filter_form(self):
        return PublicExhibitorFilterForm(data=self.request.GET, event=self.request.event)

    @cached_property
    def preview_unpublished(self):
        """Organizers may look at the page as it will be once everything approved is published."""
        if self.request.GET.get("preview") != "1":
            return False
        user = self.request.user
        return user.is_authenticated and user.has_event_permission(
            self.request.event.organizer, self.request.event, "can_change_event_settings", request=self.request
        )

    def public_exhibitors(self):
        return public_exhibitors_queryset(self.request.event, include_unpublished=self.preview_unpublished)

    def navigation_query(self, *, filtered=True):
        """Query string that keeps the preview, and optionally the list's filters, on links between exhibitors."""
        params = {"preview": "1"} if self.preview_unpublished else {}
        if filtered:
            params.update(
                (name, self.request.GET[name]) for name in self.filter_form.fields if self.request.GET.get(name)
            )
        return urlencode(params)


class PublicExhibitorListView(PublicExhibitorBrowsingMixin, ListView):
    model = ExhibitorInfo
    template_name = "exhibitors/public_list.html"
    context_object_name = "exhibitors"

    def get_queryset(self):
        return self.filter_form.filter_qs(self.public_exhibitors())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["event"] = self.request.event
        context["filter_form"] = self.filter_form
        context["preview_unpublished"] = self.preview_unpublished
        context["navigation_query"] = self.navigation_query()
        context["social_image"] = self.request.event.visible_header_image_url
        layout_settings = ExhibitorSettings.objects.filter(event=self.request.event).first()
        context["layout_url"] = layout_settings.visible_layout_url if layout_settings else ""
        context["layout_caption"] = layout_settings.layout_caption if layout_settings else ""
        context["show_layout"] = bool(context["layout_url"]) and self.request.GET.get("view") == "layout"
        layout_params = self.request.GET.copy()
        layout_params["view"] = "layout"
        list_params = self.request.GET.copy()
        list_params.pop("view", None)
        context["layout_view_url"] = f"{self.request.path}?{layout_params.urlencode()}"
        context["list_view_url"] = (
            f"{self.request.path}?{list_params.urlencode()}" if list_params else self.request.path
        )
        add_external_image_csp_sources(
            self.request,
            [
                image_url
                for image_url in (
                    context["layout_url"],
                    *(
                        exhibitor_image
                        for exhibitor in context["exhibitors"]
                        for exhibitor_image in (exhibitor.visible_banner_url, exhibitor.visible_logo_url)
                    ),
                )
                if image_url
            ],
        )
        return context


class PublicExhibitorDetailView(PublicExhibitorBrowsingMixin, DetailView):
    model = ExhibitorInfo
    template_name = "exhibitors/public_detail.html"
    context_object_name = "exhibitor"

    def get_queryset(self):
        return self.public_exhibitors()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Previous/Next walk the list the visitor came from, with its filters and, in a preview, unpublished ones.
        # A filter this page no longer matches (say, after a rename) falls back to every exhibitor, not a 404.
        exhibitors = list(self.filter_form.filter_qs(self.public_exhibitors()))
        in_filter = self.object in exhibitors
        if not in_filter:
            exhibitors = list(self.public_exhibitors())
        context["event"] = self.request.event
        context["preview_unpublished"] = self.preview_unpublished
        context["navigation_query"] = self.navigation_query(filtered=in_filter)
        context["social_image"] = self.object.visible_banner_url or self.object.visible_logo_url
        if len(exhibitors) > 1:
            current_index = next(index for index, exhibitor in enumerate(exhibitors) if exhibitor.pk == self.object.pk)
            context["previous_exhibitor"] = exhibitors[current_index - 1]
            context["next_exhibitor"] = exhibitors[(current_index + 1) % len(exhibitors)]
        else:
            context["previous_exhibitor"] = None
            context["next_exhibitor"] = None

        context["social_links"] = [serialize_social_link(link) for link in self.object.social_links.all()]
        context["extra_links"] = list(self.object.extra_links.all())
        context["video_embed"] = build_exhibitor_video_embed(self.object.video_url or "")
        context["slides_document_url"] = self.object.visible_slides_url
        context["related_sessions"] = public_exhibitor_sessions(self.object, self.request.user)

        add_external_image_csp_sources(
            self.request,
            [
                image_url
                for image_url in (
                    self.object.visible_banner_url,
                    self.object.visible_logo_url,
                )
                if image_url
            ],
        )
        return context


class PublicCallView(PublicCallEnabledMixin, TemplateView):
    """The call for exhibitors, and the sponsorship and exhibition packages on sale below it."""

    template_name = "exhibitors/public_call.html"
    hide_after_deadline = True
    enforce_private = True

    @cached_property
    def waiting_invite(self):
        from .waitinglist import active_invite_for_code

        return active_invite_for_code(self.request.event, self.request.GET.get("waiting_invite"))

    @cached_property
    def packages(self):
        if "web" not in self.get_exhibition_settings().sales_channels:
            return []
        return shop_products(self.request.event, waiting_invite=self.waiting_invite)

    def page_is_visible(self, settings):
        return bool(self.packages) or self.call_is_visible(settings)

    def get(self, request, *args, **kwargs):
        if self.waiting_invite and self.get_exhibition_settings().web_sales_open:
            from .shop import ShopIndexView

            return ShopIndexView.as_view()(request, *args, **kwargs)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["event"] = self.request.event
        settings = self.get_exhibition_settings()
        context["settings"] = settings
        context["show_call"] = self.call_is_visible(settings)
        context["call_is_open"] = self.is_call_open(settings)
        context["private_call_access"] = settings.call_private and self.has_private_call_access(settings)
        currency = get_exhibition_currency(self.request.event)
        context["exhibition_currency"] = currency
        cart = self.request.session.get(checkout_session_key(self.request.event), {})
        if cart.get("products") and cart.get("currency") != currency:
            # A currency change invalidates the old quote, including values
            # restored into the product selector when returning to this page.
            cart = {}
        context["sale_status"] = settings.presale_status()
        context["sale_open"] = settings.web_sales_open
        context["has_packages"] = bool(self.packages)
        context["products_by_category"] = (
            group_by_category(self.packages)
            if settings.web_sales_open or settings.show_products_outside_presale_period
            else []
        )
        context["cart_has_products"] = bool(cart.get("products"))
        cart_products = list(cart.get("products") or [])
        cart_variations = list(cart.get("variations") or [])
        if len(cart_variations) < len(cart_products):
            cart_variations.extend([None] * (len(cart_products) - len(cart_variations)))
        cart_prices = list(cart.get("prices") or [])
        selected_prices = {}
        for pk, variation_id, raw_price in zip(cart_products, cart_variations, cart_prices, strict=False):
            if raw_price in (None, ""):
                continue
            try:
                selected_prices[(pk, variation_id)] = Decimal(str(raw_price))
            except (InvalidOperation, ValueError):
                continue
        selected_products = Counter(
            pk for pk, variation_id in zip(cart_products, cart_variations, strict=False) if not variation_id
        )
        selected_variations = Counter(pk for pk in cart_variations if pk)
        for product in self.packages:
            product.selected_count = selected_products.get(product.pk, 0)
            product.initial_price = selected_prices.get((product.pk, None), product.effective_min_price)
            if product.free_price:
                product.display_original_price = product.original_price_for_display(product.initial_price)
            for variation in getattr(product, "shop_variations", []):
                variation.selected_count = selected_variations.get(variation.pk, 0)
                variation.initial_price = selected_prices.get((product.pk, variation.pk), variation.effective_min_price)
                if product.free_price and variation.sales_state == "active":
                    variation.display_original_price = product.original_price_for_display(
                        variation.initial_price, variation
                    )
            product.has_selected_variation = any(
                variation.selected_count for variation in getattr(product, "shop_variations", [])
            )
        context["waiting_invite"] = self.waiting_invite
        if self.request.user.is_authenticated:
            context["user_requests"] = ExhibitionRequest.objects.filter(
                event=self.request.event,
                user=self.request.user,
            )
        else:
            context.update(call_auth_urls(self.request.event))
        return context


class PublicCallSecretView(PublicCallView):
    enforce_private = False

    def grant_secret_access(self, request, secret):
        settings = self.get_exhibition_settings()
        if not settings.call_enabled or not settings.call_private or not secret or secret != settings.call_secret:
            raise Http404()
        request.session[call_access_session_key(request.event)] = secret
        return settings

    def dispatch(self, request, *args, **kwargs):
        self.grant_secret_access(request, kwargs.get("secret"))
        return super().dispatch(request, *args, **kwargs)


class UserRequestListView(PublicCallEnabledMixin, PublicEventLoginRequiredMixin, ListView):
    model = ExhibitionRequest
    template_name = "exhibitors/public_request_list.html"
    context_object_name = "exhibition_requests"
    enforce_private = True
    require_call_enabled = False

    def can_access_private_call(self, settings):
        if super().can_access_private_call(settings):
            return True
        user = self.request.user
        if not user.is_authenticated:
            return False
        return ExhibitionRequest.objects.filter(event=self.request.event, user=user).exists()

    def get_queryset(self):
        return ExhibitionRequest.objects.filter(
            event=self.request.event,
            user=self.request.user,
        ).order_by("-updated", "-created")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        settings = self.get_exhibition_settings()
        context["settings"] = settings
        context["call_is_open"] = self.is_call_open(settings)
        for exhibition_request in context["exhibition_requests"]:
            exhibition_request.submitter_can_edit = exhibition_request.editable and (
                not exhibition_request.requires_open_call_to_edit or context["call_is_open"]
            )
        return context


def formset_has_entries(formset):
    """True when a link formset holds at least one row that is filled in and not deleted."""
    if formset is None:
        return True
    for form in formset.forms:
        cleaned_data = getattr(form, "cleaned_data", None)
        if not cleaned_data or cleaned_data.get("DELETE"):
            continue
        if any(value for name, value in cleaned_data.items() if name != "DELETE"):
            return True
    return False


class RequestLinkFormsetMixin:
    social_formset_prefix = "social_links"
    extra_formset_prefix = "extra_links"

    def get_request_field_settings(self):
        settings = ExhibitorSettings.objects.get_or_create(event=self.request.event)[0]
        return settings.normalized_request_field_settings

    def request_field_is_active(self, key):
        return self.get_request_field_settings()[key]["active"]

    def request_field_is_required(self, key):
        return self.get_request_field_settings()[key]["required"]

    def get_formset_instance(self):
        obj = getattr(self, "object", None)
        if obj is not None:
            return obj
        return ExhibitionRequest(event=self.request.event, user=self.request.user)

    def get_social_formset(self):
        return ExhibitionRequestSocialLinkFormSet(
            data=self.request.POST if self.request.method == "POST" else None,
            instance=self.get_formset_instance(),
            prefix=self.social_formset_prefix,
        )

    def get_extra_link_formset(self):
        return ExhibitionRequestExtraLinkFormSet(
            data=self.request.POST if self.request.method == "POST" else None,
            instance=self.get_formset_instance(),
            prefix=self.extra_formset_prefix,
        )

    def post_with_formsets(self):
        form = self.get_form()
        self.social_media_formset = self.get_social_formset() if self.request_field_is_active("social_links") else None
        self.extra_links_formset = (
            self.get_extra_link_formset() if self.request_field_is_active("extra_links") else None
        )

        form_valid = form.is_valid()
        social_valid = self.social_media_formset is None or self.social_media_formset.is_valid()
        extra_valid = self.extra_links_formset is None or self.extra_links_formset.is_valid()
        valid = form_valid and social_valid and extra_valid

        is_draft = self.request.POST.get("action") == "draft" and not (
            hasattr(self, "state_is_locked") and self.state_is_locked()
        )

        if (
            not is_draft
            and self.request_field_is_required("social_links")
            and not formset_has_entries(self.social_media_formset)
        ):
            self.social_media_formset._non_form_errors = self.social_media_formset.error_class(
                [_("Add at least one social media link.")]
            )
            valid = False
        if (
            not is_draft
            and self.request_field_is_required("extra_links")
            and not formset_has_entries(self.extra_links_formset)
        ):
            self.extra_links_formset._non_form_errors = self.extra_links_formset.error_class(
                [_("Add at least one extra link.")]
            )
            valid = False

        if valid:
            return self.form_valid(form)
        return self.form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        allow_blob_image_previews(self.request)
        context["social_media_formset"] = kwargs.get(
            "social_media_formset",
            getattr(self, "social_media_formset", None) or self.get_social_formset(),
        )
        context["extra_links_formset"] = kwargs.get(
            "extra_links_formset",
            getattr(self, "extra_links_formset", None) or self.get_extra_link_formset(),
        )
        context["social_link_prefixes"] = social_link_prefixes()
        context["settings"] = self.get_exhibition_settings()
        context.setdefault("can_edit", True)
        return context

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return self.render_to_response(self.get_context_data(form=form))

    def save_link_formsets(self):
        if self.social_media_formset is not None:
            self.social_media_formset.instance = self.object
            self.social_media_formset.save()
        if self.extra_links_formset is not None:
            self.extra_links_formset.instance = self.object
            self.extra_links_formset.save()


class UserRequestCreateView(
    RequestLinkFormsetMixin,
    PublicCallEnabledMixin,
    PublicEventLoginRequiredMixin,
    CreateView,
):
    model = ExhibitionRequest
    form_class = ExhibitionRequestForm
    template_name = "exhibitors/public_request_form.html"

    def dispatch(self, request, *args, **kwargs):
        settings = ExhibitorSettings.objects.get_or_create(event=request.event)[0]
        if not settings.call_enabled:
            raise Http404()
        if settings.call_private and not self.has_private_call_access(settings):
            raise Http404()
        if not self.is_call_open(settings):
            if settings.call_hide_after_deadline:
                raise Http404()
            messages.error(request, _("The call for exhibitors is closed."))
            return redirect("plugins:exhibition:public_call", **event_kwargs(request.event))
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        kwargs["draft_save"] = self.request.POST.get("action") == "draft"
        return kwargs

    def post(self, request, *args, **kwargs):
        self.object = None
        return self.post_with_formsets()

    @transaction.atomic
    def form_valid(self, form):
        form.instance.event = self.request.event
        form.instance.user = self.request.user
        if self.request.POST.get("action") == "draft":
            form.instance.state = ExhibitionRequestState.DRAFT
            form.instance.submitted = None
        else:
            form.instance.state = ExhibitionRequestState.SUBMITTED
            form.instance.submitted = timezone.now()
        response = super().form_valid(form)
        self.save_link_formsets()
        if form.instance.state == ExhibitionRequestState.SUBMITTED:
            send_request_confirmation(self.request.event, self.object, self.request.user)
            send_request_organizer_notification(
                self.request.event,
                self.object,
                "submitted",
            )
        messages.success(self.request, _("Your request has been saved."))
        return response

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:request.user_list",
            kwargs=event_kwargs(self.request.event),
        )


class UserRequestEditView(
    RequestLinkFormsetMixin,
    PublicCallEnabledMixin,
    PublicEventLoginRequiredMixin,
    UpdateView,
):
    model = ExhibitionRequest
    form_class = ExhibitionRequestForm
    template_name = "exhibitors/public_request_form.html"
    slug_field = "code"
    slug_url_kwarg = "code"
    require_call_enabled = False

    def get_queryset(self):
        return ExhibitionRequest.objects.filter(
            event=self.request.event,
            user=self.request.user,
        ).prefetch_related("answers", "answers__options")

    def can_edit(self):
        if not self.object.editable:
            return False
        if not self.object.requires_open_call_to_edit:
            return True
        return self.is_call_open(self.get_exhibition_settings())

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        kwargs["read_only"] = not self.can_edit()
        kwargs["draft_save"] = self.request.POST.get("action") == "draft" and not self.state_is_locked()
        return kwargs

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.can_edit():
            messages.error(request, _("This request can no longer be edited."))
            return redirect(self.get_success_url())
        return self.post_with_formsets()

    def state_is_locked(self):
        return self.object.is_accepted

    @transaction.atomic
    def form_valid(self, form):
        previous_state = self.object.lock_current_state()
        if not self.state_is_locked():
            if self.request.POST.get("action") == "draft":
                form.instance.state = ExhibitionRequestState.DRAFT
                form.instance.submitted = None
            else:
                form.instance.state = ExhibitionRequestState.SUBMITTED
                form.instance.submitted = form.instance.submitted or timezone.now()
        else:
            form.instance.profile_edited_at = timezone.now()
            if not form.instance.accepted_profile_snapshot:
                baseline = ExhibitionRequest.objects.get(pk=form.instance.pk)
                form.instance.accepted_profile_snapshot = baseline.submitter_profile_values()
        response = super().form_valid(form)
        self.save_link_formsets()
        if (
            form.instance.state == ExhibitionRequestState.SUBMITTED
            and previous_state != ExhibitionRequestState.SUBMITTED
        ):
            send_request_confirmation(self.request.event, self.object, self.request.user)
            send_request_organizer_notification(
                self.request.event,
                self.object,
                "submitted",
            )
        if form.changed_data:
            self.object.log_action(
                LOG_REQUEST_CHANGED,
                data={"changed": form.changed_data, "by": "submitter"},
                user=self.request.user,
            )
        if self.object.approved_exhibitor_id:
            sync_exhibitor_from_request(self.object, requestor=self.request.user)
        messages.success(self.request, _("Your changes have been saved."))
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["can_edit"] = self.can_edit()
        context["state_locked"] = self.state_is_locked()
        context["already_submitted"] = self.object.state == ExhibitionRequestState.SUBMITTED
        return context

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:request.user_list",
            kwargs=event_kwargs(self.request.event),
        )


class UserRequestConfirmView(PublicCallEnabledMixin, PublicEventLoginRequiredMixin, DetailView):
    model = ExhibitionRequest
    template_name = "exhibitors/public_request_confirm.html"
    context_object_name = "exhibition_request"
    slug_field = "code"
    slug_url_kwarg = "code"
    require_call_enabled = False

    def get_queryset(self):
        return ExhibitionRequest.objects.filter(
            event=self.request.event,
            user=self.request.user,
        )

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.state == ExhibitionRequestState.CONFIRMED:
            messages.success(request, _("Your participation was already confirmed."))
            return redirect(self.get_success_url())
        if not self.object.can_be_confirmed:
            messages.error(request, _("This request can not be confirmed."))
            return redirect(self.get_success_url())
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.can_be_confirmed and self.object.confirm(requestor=request.user):
            messages.success(request, _("Thank you, your participation is confirmed."))
        elif self.object.state == ExhibitionRequestState.CONFIRMED:
            messages.success(request, _("Your participation was already confirmed."))
        else:
            messages.error(request, _("This request can not be confirmed."))
        return redirect(self.get_success_url())

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:request.user_list",
            kwargs=event_kwargs(self.request.event),
        )


class UserRequestWithdrawView(PublicCallEnabledMixin, PublicEventLoginRequiredMixin, DetailView):
    model = ExhibitionRequest
    template_name = "exhibitors/public_request_withdraw.html"
    context_object_name = "exhibition_request"
    slug_field = "code"
    slug_url_kwarg = "code"

    def get_queryset(self):
        return ExhibitionRequest.objects.filter(
            event=self.request.event,
            user=self.request.user,
        )

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.object.can_be_withdrawn:
            messages.error(request, _("This request can no longer be withdrawn."))
            return redirect(self.get_success_url())
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.can_be_withdrawn:
            self.object.withdraw(requestor=request.user)
            send_request_organizer_notification(
                request.event,
                self.object,
                "withdrawn",
            )
            messages.success(request, _("Your request has been withdrawn."))
        else:
            messages.error(request, _("This request can no longer be withdrawn."))
        return redirect(self.get_success_url())

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:request.user_list",
            kwargs=event_kwargs(self.request.event),
        )


class UserRequestReinstateView(PublicCallEnabledMixin, PublicEventLoginRequiredMixin, DetailView):
    model = ExhibitionRequest
    template_name = "exhibitors/public_request_reinstate.html"
    context_object_name = "exhibition_request"
    slug_field = "code"
    slug_url_kwarg = "code"

    def get_queryset(self):
        return ExhibitionRequest.objects.filter(
            event=self.request.event,
            user=self.request.user,
        )

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.object.can_be_reinstated:
            messages.error(request, _("This request can no longer be reinstated."))
            return redirect(self.get_success_url())
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.can_be_reinstated:
            self.object.reopen(requestor=request.user)
            send_request_organizer_notification(
                request.event,
                self.object,
                "reinstated",
            )
            messages.success(request, _("Your request has been reinstated and is pending review again."))
        else:
            messages.error(request, _("This request can no longer be reinstated."))
        return redirect(self.get_success_url())

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:request.user_list",
            kwargs=event_kwargs(self.request.event),
        )


class ExhibitorLinkFormsetMixin:
    social_formset_prefix = "social_links"
    extra_formset_prefix = "extra_links"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.exhibition_event
        return kwargs

    @property
    def exhibition_event(self):
        return self.request.event

    def get_request_field_settings(self):
        settings = ExhibitorSettings.objects.get_or_create(event=self.exhibition_event)[0]
        return settings.normalized_request_field_settings

    def request_field_is_active(self, key):
        return self.get_request_field_settings()[key]["active"]

    def request_field_is_required(self, key):
        return self.get_request_field_settings()[key]["required"]

    def get_formset_instance(self):
        obj = getattr(self, "object", None)
        return obj if obj is not None else ExhibitorInfo(event=self.exhibition_event)

    def get_social_formset(self):
        return ExhibitorSocialLinkFormSet(
            data=self.request.POST if self.request.method == "POST" else None,
            instance=self.get_formset_instance(),
            prefix=self.social_formset_prefix,
        )

    def get_extra_link_formset(self):
        return ExhibitorExtraLinkFormSet(
            data=self.request.POST if self.request.method == "POST" else None,
            instance=self.get_formset_instance(),
            prefix=self.extra_formset_prefix,
        )

    def post_with_formsets(self):
        form = self.get_form()
        self.social_media_formset = self.get_social_formset() if self.request_field_is_active("social_links") else None
        self.extra_links_formset = (
            self.get_extra_link_formset() if self.request_field_is_active("extra_links") else None
        )

        valid = (
            form.is_valid()
            and (self.social_media_formset is None or self.social_media_formset.is_valid())
            and (self.extra_links_formset is None or self.extra_links_formset.is_valid())
        )

        if (
            valid
            and self.request_field_is_required("social_links")
            and not formset_has_entries(self.social_media_formset)
        ):
            self.social_media_formset._non_form_errors = self.social_media_formset.error_class(
                [_("Add at least one social media link.")]
            )
            valid = False
        if (
            valid
            and self.request_field_is_required("extra_links")
            and not formset_has_entries(self.extra_links_formset)
        ):
            self.extra_links_formset._non_form_errors = self.extra_links_formset.error_class(
                [_("Add at least one extra link.")]
            )
            valid = False

        if valid:
            return self.form_valid(form)
        return self.form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        allow_blob_image_previews(self.request)
        show_social_links = self.request_field_is_active("social_links")
        show_extra_links = self.request_field_is_active("extra_links")
        context["social_media_formset"] = kwargs.get(
            "social_media_formset",
            getattr(self, "social_media_formset", self.get_social_formset() if show_social_links else None),
        )
        context["extra_links_formset"] = kwargs.get(
            "extra_links_formset",
            getattr(self, "extra_links_formset", self.get_extra_link_formset() if show_extra_links else None),
        )
        context["social_link_prefixes"] = social_link_prefixes()
        return context

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return self.render_to_response(self.get_context_data(form=form))

    def save_link_formsets(self):
        for formset in (self.social_media_formset, self.extra_links_formset):
            if formset is None:
                continue
            formset.instance = self.object
            formset.save()

    def _snapshot_persisted_files(self, form):
        if form.instance and form.instance.pk:
            return ExhibitorInfo.objects.filter(pk=form.instance.pk).values(*form.file_fields).first() or {}
        return {field_name: None for field_name in form.file_fields}

    def _restore_files_after_conflict(self, form, persisted_files):
        reupload_labels = []
        for field_name in form.file_fields:
            if field_name not in form.fields:
                continue
            persisted_name = persisted_files.get(field_name) or None
            current_name = getattr(getattr(form.instance, field_name, None), "name", None) or None
            uploaded = bool(form.files.get(form.add_prefix(field_name)))

            if current_name and current_name != persisted_name:
                is_referenced = (
                    ExhibitorInfo.objects.filter(**{field_name: current_name}).exists()
                    or ExhibitionRequest.objects.filter(**{field_name: current_name}).exists()
                )
                if not is_referenced:
                    try:
                        default_storage.delete(current_name)
                    except Exception:
                        logging.getLogger(__name__).warning(
                            "Could not clean up unpersisted upload %s after booth conflict",
                            current_name,
                            exc_info=True,
                        )

            setattr(form.instance, field_name, persisted_name)
            if uploaded:
                reupload_labels.append(str(form.fields[field_name].label or field_name))
                form.add_error(field_name, _("Please select this file again."))

        if reupload_labels:
            messages.warning(
                self.request,
                _("The booth number conflict prevented saving. Please select these files again: %(files)s.")
                % {"files": ", ".join(reupload_labels)},
            )


class SponsorGroupFrontPageToggleView(EventPermissionRequiredMixin, View):
    permission = "can_change_settings"

    def post(self, request, *args, **kwargs):
        group = get_object_or_404(SponsorGroup, pk=kwargs["pk"], event=request.event)
        group.show_on_front_page = not group.show_on_front_page
        group.save(update_fields=["show_on_front_page"])
        return JsonResponse({"show_on_front_page": group.show_on_front_page})


class SponsorGroupDeleteView(EventPermissionRequiredMixin, DeleteView):
    http_method_names = ["get", "post", "head", "options"]
    model = SponsorGroup
    permission = "can_change_settings"
    template_name = "exhibitors/sponsor_group_delete.html"

    def get_queryset(self):
        return SponsorGroup.objects.filter(event=self.request.event)

    def deletion_blocker(self):
        """Why the group cannot be deleted yet, or ``None`` when nothing still depends on it."""
        if self.object.organizations.exists():
            return _("This sponsor group cannot be deleted while it is assigned to organizations.")
        if self.object.email_drafts.exists():
            return _(
                "This sponsor group cannot be deleted while email drafts are addressed to it. "
                "Edit or discard those drafts first."
            )
        return None

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        blocker = self.deletion_blocker()
        if blocker:
            messages.error(request, blocker)
            return redirect(self.get_success_url())
        return response

    @transaction.atomic
    def form_valid(self, form):
        self.object = self.get_queryset().select_for_update().get(pk=self.object.pk)
        blocker = self.deletion_blocker()
        if blocker:
            messages.error(self.request, blocker)
            return redirect(self.get_success_url())

        self.object.log_action(
            LOG_GROUP_DELETED,
            data={"name": self.object.localized_name},
            user=self.request.user,
        )
        messages.success(self.request, _("Sponsor group deleted."))
        return super().form_valid(form)

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:settings.sponsors",
            kwargs=event_kwargs(self.request.event),
        )


class SponsorGroupReorderView(EventPermissionRequiredMixin, View):
    permission = "can_change_settings"

    def post(self, request, *args, **kwargs):
        try:
            group_ids = json.loads(request.body.decode("utf-8")).get("group_ids", [])
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({"detail": _("Invalid request body.")}, status=400)

        if not isinstance(group_ids, list):
            return JsonResponse({"detail": _("Invalid sponsor group IDs.")}, status=400)

        try:
            group_ids = [int(group_id) for group_id in group_ids]
        except (TypeError, ValueError):
            return JsonResponse({"detail": _("Invalid sponsor group IDs.")}, status=400)

        if len(group_ids) != len(set(group_ids)):
            return JsonResponse(
                {"detail": _("Sponsor group IDs must be unique.")},
                status=400,
            )

        groups = list(SponsorGroup.objects.filter(event=request.event).order_by("level", "pk"))
        known_group_ids = [group.pk for group in groups]
        if len(group_ids) != len(known_group_ids) or set(group_ids) != set(known_group_ids):
            return JsonResponse(
                {"detail": _("Reorder request must include each sponsor group exactly once.")},
                status=400,
            )

        group_lookup = {group.pk: group for group in groups}
        ordered_groups = [group_lookup[group_id] for group_id in group_ids]

        with transaction.atomic():
            for index, group in enumerate(ordered_groups, start=1):
                group.level = index
            SponsorGroup.objects.bulk_update(ordered_groups, ["level"])

        return JsonResponse({"levels": [{"id": group.pk, "level": group.level} for group in ordered_groups]})


class PositionReorderMixin(EventPermissionRequiredMixin, View):
    """Store the order posted by ``dragsort.js`` in the position field of every object in scope."""

    permission = "can_change_event_settings"
    position_field = None

    def get_scope_queryset(self, request):
        raise NotImplementedError

    def post(self, request, *args, **kwargs):
        order_param = (request.POST.get("order") or "").strip()
        if not order_param:
            return HttpResponse(status=400)

        try:
            ids = [int(token) for token in order_param.split(",") if token.strip()]
        except ValueError:
            return HttpResponse(status=400)
        if not ids or len(ids) != len(set(ids)):
            return HttpResponse(status=400)

        queryset = self.get_scope_queryset(request)
        objects_by_id = {obj.pk: obj for obj in queryset}
        if set(ids) != set(objects_by_id):
            return HttpResponse(status=400)

        ordered = [objects_by_id[value] for value in ids]
        with transaction.atomic():
            for index, obj in enumerate(ordered):
                setattr(obj, self.position_field, index)
            queryset.model.objects.bulk_update(ordered, [self.position_field])

        return HttpResponse(status=204)


class ExhibitorReorderView(PositionReorderMixin):
    position_field = "exhibitor_position"

    def get_scope_queryset(self, request):
        return ExhibitorInfo.objects.filter(event=request.event, is_exhibitor=True)


class SponsorReorderView(PositionReorderMixin):
    position_field = "sponsor_position"

    def get_scope_queryset(self, request):
        group_id = request.GET.get("group_id")
        queryset = ExhibitorInfo.objects.filter(event=request.event, is_sponsor=True)
        if group_id in (None, "", "none"):
            return queryset.filter(sponsor_group__isnull=True)
        try:
            group_id = int(group_id)
        except (TypeError, ValueError):
            return queryset.none()
        return queryset.filter(sponsor_group_id=group_id)


class RequestListView(EventPermissionRequiredMixin, FilteredListMixin, ListView):
    model = ExhibitionRequest
    permission = ("can_change_event_settings", "can_change_exhibition_proposals", "is_exhibition_reviewer")
    template_name = "exhibitors/request_list.html"
    context_object_name = "exhibition_requests"
    selection_field = "code"

    @cached_property
    def hide_applicant_emails(self):
        return should_hide_applicant_emails(self.request.user, self.request.event, request=self.request)

    def build_filter_form(self):
        return RequestFilterForm(data=self.request.GET, hide_emails=self.hide_applicant_emails)

    def get_queryset(self):
        queryset = (
            ExhibitionRequest.objects.filter(event=self.request.event)
            .select_related("user", "sponsor_group", "approved_exhibitor")
            .order_by("-updated", "-created", "-pk")
        )
        return self.apply_filters(queryset)

    def can_manage(self):
        return self.request.user.has_event_permission(
            self.request.event.organizer,
            self.request.event,
            ("can_change_event_settings", "can_change_exhibition_proposals"),
            request=self.request,
        )

    def get(self, request, *args, **kwargs):
        if request.GET.get("download") == "yes":
            if not self.can_manage():
                raise PermissionDenied()
            return self.download()
        return super().get(request, *args, **kwargs)

    def download(self):
        export_format = self.request.GET.get("_format", EXPORT_FORMAT_XLSX)
        if export_format not in EXPORT_FORMATS:
            return HttpResponseBadRequest(_("Unsupported export format."))
        queryset = self.get_queryset()
        selected_codes = self.request.GET.getlist("code")
        if selected_codes:
            queryset = queryset.filter(code__in=selected_codes)
        exporter = RequestsExporter(self.request, queryset, hide_emails=self.hide_applicant_emails)
        return export_download_response(exporter, export_format)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["hide_applicant_emails"] = self.hide_applicant_emails
        can_manage = self.can_manage()
        context["can_manage"] = can_manage
        if can_manage:
            for exhibition_request in context["exhibition_requests"]:
                exhibition_request.review_actions = exhibition_request.available_review_actions()
                exhibition_request.bulk_actions = exhibition_request.available_bulk_actions()
        return context


def _is_booth_number_unique_violation(exc):
    """Return True only for the exhibitor booth-number uniqueness constraint."""
    cause = getattr(exc, "__cause__", None)
    diag = getattr(cause, "diag", None)
    if diag is not None:
        return getattr(diag, "constraint_name", None) == "exhibition_event_booth_number_uniq"
    return "exhibition_event_booth_number_uniq" in str(exc)


def _is_deadlock_error(exc):
    """Return True only for PostgreSQL deadlock detected (SQLSTATE 40P01)."""
    cause = getattr(exc, "__cause__", None)
    return getattr(cause, "sqlstate", None) == "40P01" or getattr(cause, "pgcode", None) == "40P01"


class RequestDetailView(EventPermissionRequiredMixin, UpdateView):
    model = ExhibitionRequest
    permission = ("can_change_event_settings", "can_change_exhibition_proposals", "is_exhibition_reviewer")
    template_name = "exhibitors/request_detail.html"
    context_object_name = "exhibition_request"
    slug_field = "code"
    slug_url_kwarg = "code"

    def can_manage(self):
        return self.request.user.has_event_permission(
            self.request.event.organizer,
            self.request.event,
            ("can_change_event_settings", "can_change_exhibition_proposals"),
            request=self.request,
        )

    def can_edit_exhibitor(self):
        return self.request.user.has_event_permission(
            self.request.event.organizer,
            self.request.event,
            "can_change_event_settings",
            request=self.request,
        )

    def can_review(self):
        return self.can_manage() and self.object.state == ExhibitionRequestState.SUBMITTED

    def get_form_class(self):
        if self.can_review():
            return ExhibitionRequestReviewForm
        return ExhibitionRequestReviewNotesForm

    def get_queryset(self):
        return (
            ExhibitionRequest.objects.filter(event=self.request.event)
            .select_related("user", "sponsor_group", "approved_exhibitor")
            .prefetch_related(
                "answers",
                "answers__options",
                "answers__question",
                "social_links",
                "extra_links",
            )
        )

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        if self.can_review():
            kwargs["review_action"] = self.request.POST.get("action", "save")
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["answers"] = self.object.answers.select_related("question").prefetch_related("options")
        context["profile_changes"] = self.object.profile_field_changes() if self.object.edited_after_acceptance else []
        context["can_manage"] = self.can_manage()
        context["can_review"] = self.can_review()
        context["can_edit_exhibitor"] = self.can_edit_exhibitor()
        context["hide_applicant_emails"] = should_hide_applicant_emails(
            self.request.user, self.request.event, request=self.request
        )
        context["can_email"] = bool(mail_helpers.request_recipient(self.object))
        context["emails"] = self.object.emails.order_by("-created")
        return context

    @transaction.atomic
    def form_valid(self, form):
        try:
            with transaction.atomic():
                self.object = form.save()
                if form.changed_data:
                    self.object.log_action(
                        LOG_REQUEST_CHANGED,
                        data={"changed": form.changed_data},
                        user=self.request.user,
                    )
                action = self.request.POST.get("action", "save")
                if action in REQUEST_REVIEW_ACTIONS:
                    if not self.can_manage():
                        raise PermissionDenied()
                    if not self.object.can_apply_action(action):
                        messages.error(self.request, _("This request can no longer be changed to that state."))
                        return redirect(self.get_success_url())
                    return self.perform_review_action(action)

                messages.success(self.request, _("Review details saved."))
                return redirect(self.get_success_url())
        except IntegrityError as exc:
            if not _is_booth_number_unique_violation(exc):
                raise
            self.object.refresh_from_db()
            messages.error(
                self.request,
                _("Could not approve request because the booth number is already in use by another exhibitor."),
            )
            return redirect(self.get_success_url())

    def perform_review_action(self, action):
        requestor = self.request.user
        if action == "approve":
            exhibitor = self.object.approve(requestor=requestor)
            messages.success(
                self.request,
                _("Request approved and organization profile created. An acceptance email was placed in the outbox."),
            )
            if self.can_edit_exhibitor():
                return redirect(
                    "plugins:exhibition:edit",
                    **event_kwargs(self.request.event),
                    pk=exhibitor.pk,
                )
        elif action == "reject":
            self.object.reject(requestor=requestor)
            messages.success(self.request, _("Request rejected. A rejection email was placed in the outbox."))
        elif action == "confirm":
            if self.object.confirm(requestor=requestor):
                messages.success(self.request, _("Request confirmed on behalf of the applicant."))
            else:
                messages.error(self.request, _("This request can no longer be changed to that state."))
        elif action == "unconfirm":
            if self.object.unconfirm(requestor=requestor):
                messages.success(self.request, _("Request moved back to accepted and awaits confirmation again."))
            else:
                messages.error(self.request, _("This request can no longer be changed to that state."))
        elif action == "withdraw":
            self.object.withdraw(requestor=requestor)
            messages.success(self.request, _("Request withdrawn."))
        elif action == "reopen":
            self.object.reopen(requestor=requestor)
            messages.success(self.request, _("Request reopened for review."))
        return redirect(self.get_success_url())

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:request.detail",
            kwargs={**event_kwargs(self.request.event), "code": self.object.code},
        )


class RequestActionView(EventPermissionRequiredMixin, View):
    permission = ("can_change_event_settings", "can_change_exhibition_proposals")
    valid_actions = set(REQUEST_REVIEW_ACTIONS)

    MAX_DEADLOCK_RETRIES = 3

    def get_requests(self, request, select_all, codes):
        """Every request matching the active filters when selecting across pages, else the checked rows."""
        queryset = ExhibitionRequest.objects.filter(event=request.event).select_related("approved_exhibitor")
        if not select_all:
            return queryset.filter(code__in=codes).order_by("booth_number", "pk")
        filter_form = RequestFilterForm(
            data=request.POST,
            hide_emails=should_hide_applicant_emails(request.user, request.event, request=request),
        )
        if filter_form.is_valid():
            queryset = filter_form.filter_qs(queryset)
        return queryset.order_by("booth_number", "pk")

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        codes = request.POST.getlist("exhibition_request")
        select_all = request.POST.get("all") == "1"
        if action not in self.valid_actions or not (codes or select_all):
            return self.respond(request, False, _("No valid action was selected."), [], 0)

        for attempt in range(self.MAX_DEADLOCK_RETRIES):
            exhibition_requests = self.get_requests(request, select_all, codes)
            results = []
            changed = 0
            skipped = 0
            try:
                with transaction.atomic():
                    for exhibition_request in exhibition_requests:
                        if not exhibition_request.can_apply_action(action):
                            skipped += 1
                            continue
                        if not self.apply_action(exhibition_request, action):
                            skipped += 1
                            continue
                        changed += 1
                        if select_all:
                            continue
                        results.append(
                            {
                                "code": exhibition_request.code,
                                "state": exhibition_request.state,
                                "state_display": exhibition_request.get_state_display(),
                                "actions": exhibition_request.available_review_actions(),
                                "bulk_actions": exhibition_request.available_bulk_actions(),
                            }
                        )
                break
            except OperationalError as exc:
                if not _is_deadlock_error(exc) or attempt == self.MAX_DEADLOCK_RETRIES - 1:
                    raise
                time.sleep(0.01 * (attempt + 1))

        return self.respond(
            request,
            True,
            self.build_message(action, changed, skipped),
            results,
            skipped,
            reload=select_all and changed > 0,
        )

    def apply_action(self, exhibition_request, action):
        """Apply the action; ``False`` when a confirmation lost a race or approval hits a duplicate booth."""
        if action == "approve":
            try:
                with transaction.atomic():
                    exhibition_request.approve(requestor=self.request.user)
            except IntegrityError as exc:
                if not _is_booth_number_unique_violation(exc):
                    raise
                exhibition_request.refresh_from_db()
                return False
        elif action == "reject":
            exhibition_request.reject(requestor=self.request.user)
        elif action == "confirm":
            return exhibition_request.confirm(requestor=self.request.user)
        elif action == "unconfirm":
            return exhibition_request.unconfirm(requestor=self.request.user)
        elif action == "withdraw":
            exhibition_request.withdraw(requestor=self.request.user)
        elif action == "reopen":
            exhibition_request.reopen(requestor=self.request.user)
        return True

    def build_message(self, action, count, skipped):
        if count:
            templates = {
                "approve": ngettext("%(count)d request was approved.", "%(count)d requests were approved.", count),
                "confirm": ngettext("%(count)d request was confirmed.", "%(count)d requests were confirmed.", count),
                "unconfirm": ngettext(
                    "%(count)d request was moved back to accepted.",
                    "%(count)d requests were moved back to accepted.",
                    count,
                ),
                "reject": ngettext("%(count)d request was rejected.", "%(count)d requests were rejected.", count),
                "withdraw": ngettext("%(count)d request was withdrawn.", "%(count)d requests were withdrawn.", count),
                "reopen": ngettext("%(count)d request was reopened.", "%(count)d requests were reopened.", count),
            }
            message = templates[action] % {"count": count}
        else:
            message = _("No requests were updated.")
        if skipped:
            skipped_message = ngettext(
                "%(skipped)d was skipped because it was already processed.",
                "%(skipped)d were skipped because they were already processed.",
                skipped,
            ) % {"skipped": skipped}
            message = f"{message} {skipped_message}"
        return message

    def respond(self, request, ok, message, results, skipped, reload=False):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse(
                {"ok": ok, "message": str(message), "results": results, "skipped": skipped, "reload": reload},
                status=200 if ok else 400,
            )
        if ok:
            messages.success(request, message)
        else:
            messages.error(request, message)
        return redirect("plugins:exhibition:request.list", **event_kwargs(request.event))


class ExhibitionProductMixin(EventPermissionRequiredMixin):
    """Exhibition products belong to the exhibition setup, so they need the same permission as the rest of it."""

    permission = "can_change_event_settings"

    def get_queryset(self):
        return ExhibitionProduct.objects.filter(event=self.request.event).select_related("category").in_sales_order()

    def get_success_url(self):
        return list_return_url(
            self.request, reverse("plugins:exhibition:products", kwargs=event_kwargs(self.request.event))
        )


class ExhibitionProductListView(ExhibitionProductMixin, ClampedPaginationMixin, ListView):
    template_name = "exhibitors/products.html"
    context_object_name = "products"

    def get_queryset(self):
        active_variations = ExhibitionProductVariation.objects.filter(product=OuterRef("pk"), active=True)
        return super().get_queryset().annotate(has_active_variations=Exists(active_variations))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["reorder_enabled"] = not context["is_paginated"]
        context["payment_method_missing"] = paid_products_lack_payment_method(self.request.event)
        has_product_booth_quota = Exists(ExhibitionQuota.objects.filter(booth_capacity=True, products=OuterRef("pk")))
        active_variations = ExhibitionProductVariation.objects.filter(product=OuterRef("pk"), active=True)
        uncovered_active_variation = ExhibitionProductVariation.objects.filter(
            product=OuterRef("pk"), active=True
        ).filter(~Exists(ExhibitionQuota.objects.filter(booth_capacity=True, variations=OuterRef("pk"))))
        context["booth_products_without_quota"] = (
            ExhibitionProduct.objects.filter(event=self.request.event, active=True, includes_booth=True)
            .filter(~has_product_booth_quota)
            .filter(~Exists(active_variations) | Exists(uncovered_active_variation))
            .count()
        )
        context["payment_settings_url"] = reverse(
            "control:event.settings.payment", kwargs=event_kwargs(self.request.event)
        )
        return context


class ExhibitionProductReorderView(PositionReorderMixin):
    position_field = "position"

    def get_scope_queryset(self, request):
        queryset = ExhibitionProduct.objects.filter(event=request.event)
        category_id = request.GET.get("category_id")
        if category_id in (None, "", "none"):
            return queryset.filter(category__isnull=True)
        try:
            category_id = int(category_id)
        except (TypeError, ValueError):
            return queryset.none()
        return queryset.filter(category_id=category_id)


class ExhibitionProductFormMixin(ExhibitionProductMixin):
    @contextmanager
    def product_save_transaction(self, form):
        uploaded = isinstance(form.cleaned_data.get("picture"), UploadedFile)
        saved = False
        try:
            with transaction.atomic():
                yield
            saved = True
        finally:
            picture = form.instance.picture
            if not saved and uploaded and picture and picture._committed:
                picture.storage.delete(picture.name)

    model = ExhibitionProduct
    form_class = ExhibitionProductForm
    template_name = "exhibitors/product_form.html"

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return self.render_to_response(self.get_context_data(form=form))

    @cached_property
    def addons_formset(self):
        formset_cls = inlineformset_factory(
            ExhibitionProduct,
            ExhibitionProductAddOn,
            form=ExhibitionProductAddOnForm,
            formset=ExhibitionProductAddOnsFormSet,
            can_order=True,
            can_delete=True,
            extra=0,
        )
        return formset_cls(
            self.request.POST if self.request.method == "POST" else None,
            queryset=(
                ExhibitionProductAddOn.objects.filter(base_product=self.object)
                if getattr(self, "object", None) and self.object.pk
                else ExhibitionProductAddOn.objects.none()
            ),
            event=self.request.event,
            prefix="addons",
        )

    @cached_property
    def variations_formset(self):
        formset_cls = inlineformset_factory(
            ExhibitionProduct,
            ExhibitionProductVariation,
            form=ExhibitionProductVariationForm,
            formset=ExhibitionProductVariationsFormSet,
            can_order=True,
            can_delete=True,
            extra=0,
        )
        return formset_cls(
            self.request.POST if self.request.method == "POST" else None,
            queryset=(
                ExhibitionProductVariation.objects.filter(product=self.object)
                if getattr(self, "object", None) and self.object.pk
                else ExhibitionProductVariation.objects.none()
            ),
            event=self.request.event,
            prefix="variations",
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["addons_formset"] = self.addons_formset
        ctx["variations_formset"] = self.variations_formset
        return ctx

    def _remaining_active_variation_exists(self):
        product = getattr(self, "object", None)
        if "variations-TOTAL_FORMS" not in self.request.POST:
            return bool(product and product.pk and product.has_variations)
        if any(var_form.cleaned_data.get("active") for var_form in self.variations_formset.ordered_forms):
            return True
        if not (product and product.pk):
            return False
        handled_pks = {
            var_form.instance.pk
            for var_form in (self.variations_formset.ordered_forms + self.variations_formset.deleted_forms)
            if var_form.instance.pk
        }
        return product.variations.filter(active=True).exclude(pk__in=handled_pks).exists()

    def _lock_and_check_addon_variations(self, form):
        category = form.cleaned_data.get("category")
        locked_category = (
            ExhibitionProductCategory.objects.select_for_update().filter(pk=category.pk).first() if category else None
        )
        if getattr(self, "object", None) and self.object.pk:
            ExhibitionProduct.objects.select_for_update().filter(pk=self.object.pk).first()
        if locked_category and locked_category.is_addon and self._remaining_active_variation_exists():
            form.add_error("category", _("Add-on products cannot have active variations."))
            return False
        return True

    def is_valid(self, form):
        if not form.is_valid():
            return False

        category = form.cleaned_data.get("category")
        becoming_addon = bool(category and category.is_addon)
        formsets_ok = True

        if "variations-TOTAL_FORMS" in self.request.POST and not self.variations_formset.is_valid():
            formsets_ok = False
        if formsets_ok and becoming_addon and self._remaining_active_variation_exists():
            messages.error(
                self.request,
                _("Add-on products cannot have active variations."),
            )
            formsets_ok = False

        if "addons-TOTAL_FORMS" in self.request.POST:
            if not self.addons_formset.is_valid():
                formsets_ok = False
            elif becoming_addon and self.addons_formset.ordered_forms:
                messages.error(
                    self.request,
                    _("You cannot add add-ons to a product that is only available as an add-on itself."),
                )
                formsets_ok = False
        else:
            # Formset omitted from POST: existing DB rules would stay attached to an add-on product.
            product = getattr(self, "object", None)
            if becoming_addon and product and product.pk and product.addons.exists():
                messages.error(
                    self.request,
                    _("You cannot add add-ons to a product that is only available as an add-on itself."),
                )
                formsets_ok = False
        return formsets_ok

    def save_variations(self):
        if "variations-TOTAL_FORMS" not in self.request.POST:
            return
        for form in self.variations_formset.deleted_forms:
            if not form.instance.pk:
                continue
            form.instance.delete()
            form.instance.pk = None
        for i, form in enumerate(self.variations_formset.ordered_forms):
            form.instance.position = i
            form.instance.product = self.object
            form.save()

    def save_addons(self):
        if "addons-TOTAL_FORMS" in self.request.POST:
            for form in self.addons_formset.deleted_forms:
                if not form.instance.pk:
                    continue
                form.instance.delete()
                form.instance.pk = None

            ordered_forms = list(self.addons_formset.ordered_forms)
            # Move category-changing rules onto temporary categories first so a
            # swap cannot collide with a sibling that still holds the target.
            # Cart selections key off rule_id, so existing primary keys must stay.
            # Compare against the DB value — form validation may already have
            # written the new category onto form.instance in memory.
            temp_categories = []
            try:
                for form in ordered_forms:
                    instance = form.instance
                    if not instance.pk:
                        continue
                    new_category = form.cleaned_data.get("addon_category")
                    if not new_category:
                        continue
                    db_category_id = (
                        ExhibitionProductAddOn.objects.filter(pk=instance.pk)
                        .values_list("addon_category_id", flat=True)
                        .first()
                    )
                    if db_category_id == new_category.pk:
                        continue
                    temp = ExhibitionProductCategory.objects.create(
                        event=self.request.event,
                        name={"en": f".addon-swap-{uuid.uuid4().hex}"},
                        is_addon=True,
                    )
                    temp_categories.append(temp)
                    ExhibitionProductAddOn.objects.filter(pk=instance.pk).update(addon_category=temp)

                for i, form in enumerate(ordered_forms):
                    form.instance.position = i
                    form.instance.base_product = self.object
                    new_category = form.cleaned_data.get("addon_category")
                    if new_category:
                        form.instance.addon_category = new_category
                    form.save()
            finally:
                for temp in temp_categories:
                    temp.delete()

        self.clear_orphaned_addons()

    def clear_orphaned_addons(self):
        """Drop add-on rules if this product is itself only available as an add-on."""
        category = self.object.category
        if category is None or not category.is_addon:
            return
        orphaned = list(self.object.addons.values_list("pk", flat=True))
        if not orphaned:
            return
        self.object.addons.all().delete()
        self.object.log_action(
            LOG_PRODUCT_CHANGED,
            data={"cleared_addons": orphaned, "reason": "product_moved_to_addon_category"},
            user=self.request.user,
        )


class ExhibitionProductCreateView(ExhibitionProductFormMixin, CreateView):
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        # Serialize product/inline variation validation and writes with currency changes.
        lock_exhibition_currency(request.event)
        self.object = None
        form = self.get_form()
        if self.is_valid(form):
            return self.form_valid(form)
        return self.form_invalid(form)

    def form_valid(self, form):
        form.instance.event = self.request.event
        blocked = False
        with self.product_save_transaction(form):
            if not self._lock_and_check_addon_variations(form):
                blocked = True
            else:
                response = super().form_valid(form)
                self.save_variations()
                self.save_addons()
                self.object.log_action(
                    LOG_PRODUCT_ADDED,
                    data={"name": self.object.localized_name},
                    user=self.request.user,
                )
        if blocked:
            return self.form_invalid(form)
        messages.success(self.request, _("Your changes have been saved."))
        return response


class ExhibitionProductEditView(ExhibitionProductFormMixin, UpdateView):
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        # Serialize product/inline variation validation and writes with currency changes.
        lock_exhibition_currency(request.event)
        self.object = self.get_object()
        form = self.get_form()
        if self.is_valid(form):
            return self.form_valid(form)
        return self.form_invalid(form)

    def form_valid(self, form):
        blocked = False
        try:
            with self.product_save_transaction(form):
                if not self._lock_and_check_addon_variations(form):
                    blocked = True
                else:
                    response = super().form_valid(form)
                    self.save_variations()
                    self.save_addons()
                    if form.has_changed():
                        self.object.log_action(
                            LOG_PRODUCT_CHANGED,
                            data={"changed": form.changed_data},
                            user=self.request.user,
                        )
        except RestrictedError:
            self.object = self.get_object()
            self.__dict__.pop("variations_formset", None)
            form.add_error(
                None,
                _(
                    "A variation cannot be deleted because it has already been ordered. "
                    "Please set it as inactive instead."
                ),
            )
            return self.form_invalid(form)
        if blocked:
            return self.form_invalid(form)
        messages.success(self.request, _("Your changes have been saved."))
        return response


class ExhibitionProductDeleteView(ExhibitionProductMixin, DeleteView):
    model = ExhibitionProduct
    template_name = "exhibitors/product_delete.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["has_orders"] = self.object.order_positions.exists()
        return context

    def form_valid(self, form):
        if self.object.order_positions.exists():
            messages.error(
                self.request,
                _("This product has been ordered, so it cannot be deleted. You can deactivate it instead."),
            )
            return redirect(self.get_success_url())
        self.object.log_action(
            LOG_PRODUCT_DELETED,
            data={"name": self.object.localized_name},
            user=self.request.user,
        )
        return super().form_valid(form)


class ExhibitionProductCategoryMixin(EventPermissionRequiredMixin):
    """Product categories belong to the exhibition setup, like the products themselves."""

    permission = "can_change_event_settings"

    def get_queryset(self):
        return ExhibitionProductCategory.objects.filter(event=self.request.event)

    def get_success_url(self):
        return reverse("plugins:exhibition:products.categories", kwargs=event_kwargs(self.request.event))


class ExhibitionProductCategoryListView(ExhibitionProductCategoryMixin, ListView):
    template_name = "exhibitors/product_categories.html"
    context_object_name = "categories"

    def get_queryset(self):
        return super().get_queryset().annotate(product_count=Count("products"))


class ExhibitionProductCategoryFormMixin(ExhibitionProductCategoryMixin):
    model = ExhibitionProductCategory
    form_class = ExhibitionProductCategoryForm
    template_name = "exhibitors/product_category_form.html"

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return super().form_invalid(form)


class ExhibitionProductCategoryCreateView(ExhibitionProductCategoryFormMixin, CreateView):
    def form_valid(self, form):
        form.instance.event = self.request.event
        with transaction.atomic():
            response = super().form_valid(form)
            self.object.log_action(
                LOG_PRODUCT_CATEGORY_ADDED,
                data={"name": self.object.localized_name},
                user=self.request.user,
            )
        messages.success(self.request, _("Your changes have been saved."))
        return response


class ExhibitionProductCategoryEditView(ExhibitionProductCategoryFormMixin, UpdateView):
    def form_valid(self, form):
        blocked = False
        with transaction.atomic():
            locked = ExhibitionProductCategory.objects.select_for_update().get(pk=self.object.pk)
            if (
                form.cleaned_data.get("is_addon")
                and ExhibitionProductVariation.objects.filter(product__category=locked, active=True).exists()
            ):
                blocked = True
                form.add_error(
                    "is_addon",
                    _("Categories containing products with active variations cannot be marked as add-on categories."),
                )
            else:
                response = super().form_valid(form)
                if form.has_changed():
                    self.object.log_action(
                        LOG_PRODUCT_CATEGORY_CHANGED,
                        data={"changed": form.changed_data},
                        user=self.request.user,
                    )
        if blocked:
            return self.form_invalid(form)
        messages.success(self.request, _("Your changes have been saved."))
        return response


class ExhibitionProductCategoryDeleteView(ExhibitionProductCategoryMixin, DeleteView):
    model = ExhibitionProductCategory
    template_name = "exhibitors/product_category_delete.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["product_count"] = self.object.products.count()
        return context

    def form_valid(self, form):
        if self.object.is_addon and self.object.products.exists():
            messages.error(
                self.request,
                _(
                    "You cannot delete an add-on category that still contains products. "
                    "Move or delete those products first."
                ),
            )
            return redirect(self.get_success_url())
        self.object.log_action(
            LOG_PRODUCT_CATEGORY_DELETED,
            data={"name": self.object.localized_name, "uncategorised_products": self.object.products.count()},
            user=self.request.user,
        )
        return super().form_valid(form)


class ExhibitionProductCategoryReorderView(PositionReorderMixin):
    position_field = "position"

    def get_scope_queryset(self, request):
        return ExhibitionProductCategory.objects.filter(event=request.event)


class ExhibitionQuotaMixin(EventPermissionRequiredMixin):
    """Quotas belong to the exhibition setup, like the products they limit."""

    permission = "can_change_event_settings"

    def get_queryset(self):
        return ExhibitionQuota.objects.filter(event=self.request.event)

    def get_success_url(self):
        return reverse("plugins:exhibition:products.quotas", kwargs=event_kwargs(self.request.event))


class ExhibitionQuotaListView(ExhibitionQuotaMixin, ListView):
    template_name = "exhibitors/quotas.html"
    context_object_name = "quotas"

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .with_usage()
            .prefetch_related(
                Prefetch("products", queryset=ExhibitionProduct.objects.in_sales_order()),
                Prefetch(
                    "variations",
                    queryset=ExhibitionProductVariation.objects.select_related("product").order_by(
                        F("product__category__position").asc(nulls_last=True),
                        "product__category_id",
                        "product__position",
                        "product_id",
                        "position",
                        "id",
                    ),
                ),
            )
        )


class ExhibitionQuotaFormMixin(ExhibitionQuotaMixin):
    model = ExhibitionQuota
    form_class = ExhibitionQuotaForm
    template_name = "exhibitors/quota_form.html"

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return super().form_invalid(form)


class ExhibitionQuotaCreateView(ExhibitionQuotaFormMixin, CreateView):
    def form_valid(self, form):
        form.instance.event = self.request.event
        with transaction.atomic():
            response = super().form_valid(form)
            self.object.log_action(LOG_QUOTA_ADDED, data={"name": self.object.name}, user=self.request.user)
        messages.success(self.request, _("Your changes have been saved."))
        return response


class ExhibitionQuotaEditView(ExhibitionQuotaFormMixin, UpdateView):
    def form_valid(self, form):
        with transaction.atomic():
            response = super().form_valid(form)
            if form.has_changed():
                self.object.log_action(
                    LOG_QUOTA_CHANGED,
                    data={"changed": form.changed_data},
                    user=self.request.user,
                )
        messages.success(self.request, _("Your changes have been saved."))
        return response


class ExhibitionQuotaDeleteView(ExhibitionQuotaMixin, DeleteView):
    model = ExhibitionQuota
    template_name = "exhibitors/quota_delete.html"

    def form_valid(self, form):
        self.object.log_action(LOG_QUOTA_DELETED, data={"name": self.object.name}, user=self.request.user)
        return super().form_valid(form)


class ExhibitionOrderMixin(EventPermissionRequiredMixin):
    """Exhibition orders are visible to the same teams that can see the ticket orders."""

    permission = ("can_change_event_settings", "can_view_orders")

    def get_queryset(self):
        return ExhibitionOrder.objects.filter(event=self.request.event).prefetch_related(
            Prefetch("positions", queryset=ExhibitionOrderPosition.objects.select_related("product"))
        )

    @cached_property
    def order(self):
        return get_object_or_404(self.get_queryset(), code=self.kwargs["code"])

    def get_order_url(self):
        return reverse(
            "plugins:exhibition:orders.detail",
            kwargs={**event_kwargs(self.request.event), "code": self.order.code},
        )

    def can_change_orders(self):
        return self.request.user.has_event_permission(
            self.request.event.organizer,
            self.request.event,
            ("can_change_event_settings", "can_change_orders"),
            request=self.request,
        )


class ExhibitionOrderListView(ExhibitionOrderMixin, FilteredListMixin, ListView):
    template_name = "exhibitors/orders.html"
    context_object_name = "orders"

    def build_filter_form(self):
        return OrderFilterForm(data=self.request.GET, event=self.request.event)

    def get_queryset(self):
        return self.apply_filters(super().get_queryset())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["can_change_orders"] = self.can_change_orders()
        context["can_create_orders"] = (
            context["can_change_orders"] and exhibition_general_settings(self.request.event).organizer_sales_enabled
        )
        names = payment_method_names(self.request.event)
        for order in context["orders"]:
            order.payment_method_name = names.get(order.payment_provider, order.payment_provider)
        return context


class ExhibitionOrderDetailView(ExhibitionOrderMixin, TemplateView):
    template_name = "exhibitors/order_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["order"] = self.order
        context["positions"] = self.order.nested_positions()
        context["organizations"] = self.order.linked_organizations
        context["can_change_orders"] = self.can_change_orders()
        context["payment_method_name"] = payment_method_names(self.request.event).get(
            self.order.payment_provider, self.order.payment_provider
        )
        context["answers"] = (
            self.order.answers.select_related("question")
            .prefetch_related("options")
            .order_by("question__position", "question_id")
        )
        context["stripe_review_attempt"] = self.order.stripe_checkouts.filter(
            state=ExhibitionStripeCheckoutState.REVIEW
        ).first()
        context["buyer_url"] = order_public_url(self.order)
        context["refund_summary"] = refund_summary(self.order)
        context["refunds"] = self.order.refunds.all()
        return context


class ExhibitionOrderInvoiceView(ExhibitionOrderMixin, View):
    """Where an organizer downloads the invoice of a paid order."""

    def get(self, request, *args, **kwargs):
        if not self.order.can_download_invoice:
            messages.error(request, _("An invoice is available once the order has been paid."))
            return redirect(self.get_order_url())
        return invoice_response(self.order)


class ExhibitionOrderActionMixin(ExhibitionOrderMixin):
    permission = ("can_change_event_settings", "can_change_orders")


class ExhibitionOrderApproveView(ExhibitionOrderActionMixin, View):
    def post(self, request, *args, **kwargs):
        if not self.order.can_be_approved:
            messages.error(request, _("This order is not awaiting approval."))
            return redirect(self.get_order_url())
        try:
            self.order.approve(user=request.user)
        except ExhibitionOrderStateError:
            messages.error(request, _("This order is not awaiting approval."))
            return redirect(self.get_order_url())
        except ExhibitionQuotaExceeded:
            messages.error(
                request,
                _(
                    "This free order cannot be confirmed because its products have sold out. "
                    "Free up room in their quotas first."
                ),
            )
            return redirect(self.get_order_url())
        if self.order.status == ExhibitionOrderStatus.PAID:
            send_order_email(self.order, user=request.user)
            messages.success(request, _("The order has been approved and confirmed."))
        else:
            send_order_email(self.order, user=request.user, role=mail_helpers.ORDER_APPROVED)
            messages.success(request, _("The order has been approved. The buyer can now complete payment."))
        return redirect(self.get_order_url())


class ExhibitionOrderDenyView(ExhibitionOrderActionMixin, View):
    def post(self, request, *args, **kwargs):
        if not self.order.can_be_denied:
            messages.error(request, _("This order is not awaiting approval."))
            return redirect(self.get_order_url())
        try:
            self.order.deny(user=request.user)
        except ExhibitionOrderStateError:
            messages.error(request, _("This order is not awaiting approval."))
            return redirect(self.get_order_url())
        send_order_email(self.order, user=request.user, role=mail_helpers.ORDER_DENIED)
        messages.success(request, _("The order has been denied and cancelled."))
        return redirect(self.get_order_url())


class ExhibitionOrderCreateView(ExhibitionOrderActionMixin, TemplateView):
    """Organisers book an order themselves: first the products, then the order form and the payment status."""

    template_name = "exhibitors/order_create.html"

    def get_products_form(self):
        if self.request.method == "POST":
            data = self.request.POST
        else:
            data = self.request.GET if ExhibitionOrderProductsForm.is_submitted(self.request.GET) else None
        return ExhibitionOrderProductsForm(data=data, event=self.request.event)

    @staticmethod
    def product_lines(line_items):
        """The chosen ``(product, variation)`` pairs once each, in order, with how many of each were chosen."""
        return list(Counter(line_items).items())

    def get_details_forms(self, products, data=None, files=None):
        order_form = ExhibitionOrderForm(data=data, files=files, event=self.request.event, products=products)
        for name, field in order_form.question_fields():
            field.required = False
        booking_form = ExhibitionOrderBookingForm(data=data, event=self.request.event)
        return order_form, booking_form

    def get(self, request, *args, **kwargs):
        if not exhibition_general_settings(request.event).organizer_sales_enabled:
            raise PermissionDenied(_("Organizer-created exhibition orders are disabled."))
        products_form = self.get_products_form()
        context = self.get_context_data(products_form=products_form)
        if products_form.is_bound and products_form.is_valid():
            products = list(products_form.cleaned_data["line_products"])
            variations = list(products_form.cleaned_data["line_variations"])
            context["products"] = products
            context["line_items"] = list(zip(products, variations, strict=True))
            context["product_lines"] = self.product_lines(context["line_items"])
            context["order_form"], context["booking_form"] = self.get_details_forms(products)
            context["prices_form"] = ExhibitionOrderPricesForm(event=request.event, line_items=context["line_items"])
        return self.render_to_response(context)

    def post(self, request, *args, **kwargs):
        if not exhibition_general_settings(request.event).organizer_sales_enabled:
            raise PermissionDenied(_("Organizer-created exhibition orders are disabled."))
        products_form = self.get_products_form()
        if not products_form.is_valid():
            field_errors = [
                f"{products_form.fields[name].label}: {error}" if name in products_form.fields else error
                for name, errors in products_form.errors.items()
                for error in errors
            ]
            for error in field_errors or [_("Please select at least one product.")]:
                messages.error(request, error)
            return redirect("plugins:exhibition:orders.add", **event_kwargs(request.event))
        products = list(products_form.cleaned_data["line_products"])
        variations = list(products_form.cleaned_data["line_variations"])
        order_form, booking_form = self.get_details_forms(products, request.POST, request.FILES)
        prices_form = ExhibitionOrderPricesForm(
            request.POST, event=request.event, line_items=list(zip(products, variations, strict=True))
        )
        context = self.get_context_data(
            products_form=products_form,
            products=products,
            line_items=list(zip(products, variations, strict=True)),
            product_lines=self.product_lines(list(zip(products, variations, strict=True))),
            order_form=order_form,
            booking_form=booking_form,
            prices_form=prices_form,
        )
        order_valid = order_form.is_valid()
        booking_valid = booking_form.is_valid()
        prices_valid = prices_form.is_valid()
        if not (order_valid and booking_valid and prices_valid):
            if "currency" in prices_form.errors:
                prices_form.refresh_currency_for_retry(prices_form.current_currency)
            return self.render_to_response(context)
        try:
            order = place_exhibition_order(
                request.event,
                products,
                variations=variations,
                prices=prices_form.prices,
                **order_form.order_details(),
                order_form=order_form,
                payment_provider=booking_form.cleaned_data["payment_provider"],
                user=request.user,
                check_availability=False,
                paid=booking_form.paid,
                payment_reference=booking_form.cleaned_data["payment_reference"],
                expected_currency=prices_form.cleaned_data["currency"],
            )
        except ExhibitionQuotaExceeded:
            messages.error(request, _("One of the products is sold out. Free up room in its quotas first."))
            return self.render_to_response(context)
        except ExhibitionOrderError:
            current_currency = get_exhibition_currency(request.event)
            if current_currency != prices_form.current_currency:
                prices_form.add_error(
                    "currency", _("The exhibition currency has changed. Please review your selection.")
                )
                prices_form.refresh_currency_for_retry(current_currency)
            messages.error(request, _("The order could not be created."))
            return self.render_to_response(context)
        if booking_form.cleaned_data["send_email"]:
            send_order_email(order, user=request.user)
        messages.success(request, _("The order has been created."))
        return redirect("plugins:exhibition:orders.detail", **event_kwargs(request.event), code=order.code)


class ExhibitionOrderMarkPaidView(ExhibitionOrderActionMixin, FormView):
    form_class = ExhibitionOrderMarkPaidForm
    template_name = "exhibitors/order_mark_paid.html"

    def get(self, request, *args, **kwargs):
        if not self.order.can_be_marked_paid:
            messages.error(request, _("This order cannot be marked as paid in its current state."))
            return redirect(self.get_order_url())
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["order"] = self.order
        return context

    def form_valid(self, form):
        try:
            self.order.mark_paid(reference=form.cleaned_data["payment_reference"], user=self.request.user)
        except ExhibitionOrderStateError:
            messages.error(self.request, _("This order cannot be marked as paid in its current state."))
        except ExhibitionQuotaExceeded:
            messages.error(
                self.request,
                _(
                    "This order has expired and its products have sold out since. Free up room in their quotas "
                    "before marking it as paid."
                ),
            )
        else:
            if form.cleaned_data["send_email"]:
                send_order_email(self.order, user=self.request.user)
            messages.success(self.request, _("The order has been marked as paid."))
        return redirect(self.get_order_url())


class ExhibitionOrderStripeCancelView(ExhibitionOrderActionMixin, View):
    """Release an unpaid Stripe checkout before manual payment or cancelling the order."""

    def post(self, request, *args, **kwargs):
        from .stripe_payments import reconcile_order_checkout

        reconcile_order_checkout(
            self.order,
            cancel=True,
            review_user=request.user,
            review_session_id=request.POST.get("stripe_session_id", "").strip(),
        )
        if self.order.has_unresolved_stripe_checkout:
            messages.warning(request, _("Stripe payment is not closed yet. Check the Stripe payment status."))
        elif self.order.status == ExhibitionOrderStatus.PAID:
            messages.success(request, _("Stripe payment has been received."))
        else:
            messages.success(request, _("Stripe checkout is no longer payable."))
        return redirect(self.get_order_url())


class ExhibitionOrderResendView(ExhibitionOrderActionMixin, View):
    """Send the buyer the current order email again, with the link to their order page."""

    def post(self, request, *args, **kwargs):
        if self.order.status == ExhibitionOrderStatus.CANCELLED:
            messages.error(request, _("This order has been cancelled."))
        else:
            send_order_email(self.order, user=request.user)
            messages.success(request, _("The email has been queued to be sent."))
        return redirect(self.get_order_url())


class ExhibitionOrderCancelView(ExhibitionOrderActionMixin, TemplateView):
    template_name = "exhibitors/order_cancel.html"

    def get(self, request, *args, **kwargs):
        if not self.order.can_be_cancelled:
            if self.order.has_unresolved_stripe_checkout:
                messages.warning(request, _("Close the existing Stripe checkout before cancelling the order."))
            else:
                messages.error(request, _("This order has already been cancelled."))
            return redirect(self.get_order_url())
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["order"] = self.order
        context["refund_summary"] = refund_summary(self.order)
        return context

    def post(self, request, *args, **kwargs):
        try:
            self.order.cancel(user=request.user)
        except ExhibitionOrderStateError:
            self.order.refresh_from_db()
            if self.order.has_unresolved_stripe_checkout:
                messages.warning(request, _("Close the existing Stripe checkout before cancelling the order."))
            else:
                messages.error(request, _("This order has already been cancelled."))
        else:
            messages.success(request, _("The order has been cancelled."))
        return redirect(self.get_order_url())


class ExhibitionQuestionListView(EventPermissionRequiredMixin, ListView):
    model = ExhibitionQuestion
    permission = "can_change_settings"
    template_name = "exhibitors/call_questions.html"
    context_object_name = "questions"

    def get_queryset(self):
        return ExhibitionQuestion.objects.filter(event=self.request.event).annotate(answer_count=Count("answers"))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        settings = ExhibitorSettings.objects.get_or_create(event=self.request.event)[0]
        field_settings = settings.normalized_request_field_settings
        answer_counts = self.get_default_field_answer_counts()
        field_definitions = {field["key"]: field for field in REQUEST_DEFAULT_FIELDS}

        rows = []
        for key in REQUEST_DEFAULT_FIELD_KEYS:
            definition = field_definitions[key]
            rows.append(
                {
                    "sort_position": field_settings[key]["position"],
                    "sort_kind": 0,
                    "dragsort_id": key,
                    "input_prefix": key,
                    "label": field_settings[key]["label"],
                    "active": field_settings[key]["active"],
                    "required": field_settings[key]["required"],
                    "supports_required": definition.get("supports_required", True),
                    "active_locked": definition.get("active_locked", False),
                    "required_locked": definition.get("required_locked", False),
                    "lock_notice": definition.get("lock_notice", ""),
                    "answer_count": answer_counts.get(key, 0),
                    "is_custom": False,
                }
            )
        for question in context["questions"]:
            rows.append(
                {
                    "sort_position": question.position,
                    "sort_kind": 1,
                    "dragsort_id": question.pk,
                    "input_prefix": f"question_{question.pk}",
                    "label": question.localized_question,
                    "active": question.active,
                    "required": question.required,
                    "supports_required": True,
                    "active_locked": False,
                    "required_locked": False,
                    "lock_notice": "",
                    "answer_count": question.answer_count,
                    "is_custom": True,
                    "pk": question.pk,
                }
            )
        rows.sort(key=lambda row: (row["sort_position"], row["sort_kind"]))
        context["request_fields"] = rows
        return context

    def get_default_field_answer_counts(self):
        exhibition_requests = ExhibitionRequest.objects.filter(event=self.request.event).exclude(
            state=ExhibitionRequestState.DRAFT
        )
        file_has_value = {
            "slides": (Q(slides__isnull=False) & ~Q(slides="")) | (Q(slides_url__isnull=False) & ~Q(slides_url="")),
            "logo": Q(logo__isnull=False) & ~Q(logo=""),
            "banner": Q(banner__isnull=False) & ~Q(banner=""),
        }
        text_fields = (
            "description",
            "email",
            "url",
            "contact_url",
            "video_url",
            "booth_name",
            "notes",
        )
        counts = {
            "name": exhibition_requests.count(),
            "social_links": exhibition_requests.filter(social_links__isnull=False).distinct().count(),
            "extra_links": exhibition_requests.filter(extra_links__isnull=False).distinct().count(),
        }
        counts.update({key: exhibition_requests.filter(condition).count() for key, condition in file_has_value.items()})
        counts.update(
            {
                field: exhibition_requests.exclude(**{f"{field}__isnull": True}).exclude(**{field: ""}).count()
                for field in text_fields
            }
        )
        return counts

    def post(self, request, *args, **kwargs):
        settings = ExhibitorSettings.objects.get_or_create(event=request.event)[0]

        order_param = request.POST.get("order")
        if order_param:
            self.save_field_order(settings, order_param)
            return HttpResponse(status=204)

        request_field_settings = settings.normalized_request_field_settings

        for field in REQUEST_DEFAULT_FIELDS:
            key = field["key"]
            is_active = field.get("active_locked") or request.POST.get(f"{key}_active") == "on"
            request_field_settings[key]["active"] = is_active
            request_field_settings[key]["required"] = is_active and (
                field.get("required_locked")
                or (field.get("supports_required", True) and request.POST.get(f"{key}_required") == "required")
            )
            if field.get("supports_required") is False:
                request_field_settings[key]["required"] = False

        settings.request_field_settings = storable_request_field_settings(request_field_settings)
        settings.save(update_fields=["request_field_settings"])

        questions = list(ExhibitionQuestion.objects.filter(event=request.event))
        for question in questions:
            question.active = request.POST.get(f"question_{question.pk}_active") == "on"
            question.required = request.POST.get(f"question_{question.pk}_required") == "required"
        if questions:
            ExhibitionQuestion.objects.bulk_update(questions, ["active", "required"])

        messages.success(request, _("Exhibitor form settings have been saved."))
        return redirect("plugins:exhibition:call.questions", **event_kwargs(request.event))

    def save_field_order(self, settings, order_str):
        request_field_settings = settings.normalized_request_field_settings
        orderable_key_set = set(REQUEST_DEFAULT_FIELD_KEYS)
        questions = {question.pk: question for question in ExhibitionQuestion.objects.filter(event=settings.event)}
        seen_keys = set()
        seen_question_pks = set()
        reordered_questions = []
        position = 0
        for token in (raw_token.strip() for raw_token in order_str.split(",")):
            if token in orderable_key_set and token not in seen_keys:
                seen_keys.add(token)
                request_field_settings[token]["position"] = position
                position += 1
            elif token.isdigit() and int(token) in questions and int(token) not in seen_question_pks:
                question = questions[int(token)]
                question.position = position
                seen_question_pks.add(question.pk)
                reordered_questions.append(question)
                position += 1
        for key in REQUEST_DEFAULT_FIELD_KEYS:
            if key not in seen_keys:
                request_field_settings[key]["position"] = position
                position += 1
        remaining_questions = sorted(
            (question for pk, question in questions.items() if pk not in seen_question_pks),
            key=lambda question: (question.position, question.pk),
        )
        for question in remaining_questions:
            question.position = position
            reordered_questions.append(question)
            position += 1
        settings.request_field_settings = storable_request_field_settings(request_field_settings)
        settings.save(update_fields=["request_field_settings"])
        if reordered_questions:
            ExhibitionQuestion.objects.bulk_update(reordered_questions, ["position"])


class ExhibitionQuestionOptionFormSetMixin:
    option_formset_prefix = "options"
    option_formset_class = ExhibitionQuestionOptionFormSet
    option_model = ExhibitionQuestionOption

    @cached_property
    def option_formset(self):
        requires_option = (
            self.request.POST.get("variant") in QUESTION_OPTION_VARIANTS
            if self.request.method == "POST"
            else self.object is not None and self.object.variant in QUESTION_OPTION_VARIANTS
        )
        return self.option_formset_class(
            self.request.POST if self.request.method == "POST" else None,
            queryset=self.object.options.all() if self.object else self.option_model.objects.none(),
            event=self.request.event,
            prefix=self.option_formset_prefix,
            requires_option=requires_option,
        )

    def save_option_formset(self):
        if self.object.variant not in QUESTION_OPTION_VARIANTS:
            self.object.options.all().delete()
            return

        deleted_forms = self.option_formset.deleted_forms
        for option_form in deleted_forms:
            if option_form.instance.pk is not None:
                option_form.instance.delete()

        ordered_forms = self.option_formset.ordered_forms + [
            option_form
            for option_form in self.option_formset.extra_forms
            if option_form not in self.option_formset.ordered_forms and option_form not in deleted_forms
        ]
        option_forms = [
            option_form
            for option_form in ordered_forms
            if option_form not in deleted_forms and option_form.cleaned_data.get("answer")
        ]
        for position, option_form in enumerate(option_forms):
            option = option_form.save(commit=False)
            option.question = self.object
            option.position = position
            option.save()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["option_formset"] = self.option_formset
        return context


class ExhibitionQuestionCreateView(EventPermissionRequiredMixin, ExhibitionQuestionOptionFormSetMixin, CreateView):
    model = ExhibitionQuestion
    form_class = ExhibitionQuestionForm
    permission = "can_change_settings"
    template_name = "exhibitors/call_question_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        return kwargs

    def form_valid(self, form):
        if not self.option_formset.is_valid():
            return self.form_invalid(form)
        with transaction.atomic():
            response = super().form_valid(form)
            self.save_option_formset()
            self.object.log_action(
                LOG_QUESTION_ADDED,
                data={"question": self.object.localized_question},
                user=self.request.user,
            )
        return response

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return super().form_invalid(form)

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:call.questions",
            kwargs=event_kwargs(self.request.event),
        )


class ExhibitionQuestionEditView(EventPermissionRequiredMixin, ExhibitionQuestionOptionFormSetMixin, UpdateView):
    model = ExhibitionQuestion
    form_class = ExhibitionQuestionForm
    permission = "can_change_settings"
    template_name = "exhibitors/call_question_form.html"

    def get_queryset(self):
        return ExhibitionQuestion.objects.filter(event=self.request.event)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        return kwargs

    def form_valid(self, form):
        if not self.option_formset.is_valid():
            return self.form_invalid(form)
        with transaction.atomic():
            response = super().form_valid(form)
            self.save_option_formset()
            self.object.log_action(
                LOG_QUESTION_CHANGED,
                data={"changed": form.changed_data},
                user=self.request.user,
            )
        return response

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:call.questions",
            kwargs=event_kwargs(self.request.event),
        )


class ExhibitionQuestionDeleteView(EventPermissionRequiredMixin, DeleteView):
    model = ExhibitionQuestion
    permission = "can_change_settings"
    template_name = "exhibitors/call_question_delete.html"

    def get_queryset(self):
        return ExhibitionQuestion.objects.filter(event=self.request.event)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Deleting the field drops the condition with it, so these stop being conditional.
        context["dependent_questions"] = list(self.object.dependent_questions.all())
        return context

    def form_valid(self, form):
        self.object.log_action(
            LOG_QUESTION_DELETED,
            data={"question": self.object.localized_question},
            user=self.request.user,
        )
        return super().form_valid(form)

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:call.questions",
            kwargs=event_kwargs(self.request.event),
        )


class ExhibitionOrderFormView(EventPermissionRequiredMixin, TemplateView):
    """The questions buyers answer when they order, laid out like the exhibitor form page."""

    permission = "can_change_event_settings"
    template_name = "exhibitors/order_form.html"

    @cached_property
    def exhibitor_settings(self):
        return ExhibitorSettings.objects.get_or_create(event=self.request.event)[0]

    def get_questions(self):
        return ExhibitionOrderQuestion.objects.filter(event=self.request.event)

    def get_customer_answer_counts(self):
        return ExhibitionOrder.objects.filter(event=self.request.event).aggregate(
            **{key: Count("pk", filter=~Q(**{key: ""})) for key in ORDER_DEFAULT_FIELD_KEYS}
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        answer_counts = self.get_customer_answer_counts()
        rows = [
            {
                **field,
                "sort_position": field["position"],
                "sort_kind": 0,
                "dragsort_id": field["key"],
                "input_prefix": field["key"],
                "answer_count": answer_counts[field["key"]],
                "is_custom": False,
            }
            for field in self.exhibitor_settings.normalized_order_field_settings
        ]
        questions = (
            self.get_questions()
            .annotate(answer_count=Count("answers", distinct=True))
            .prefetch_related(Prefetch("products", queryset=ExhibitionProduct.objects.in_sales_order()))
        )
        for question in questions:
            rows.append(
                {
                    "sort_position": question.position,
                    "sort_kind": 1,
                    "dragsort_id": question.pk,
                    "input_prefix": f"question_{question.pk}",
                    "label": question.localized_question,
                    "active": question.active,
                    "required": question.required,
                    "active_locked": False,
                    "required_locked": False,
                    "lock_notice": "",
                    "answer_count": question.answer_count,
                    "is_custom": True,
                    "pk": question.pk,
                    "has_dependency": bool(question.dependency_question_id),
                    "products": list(question.products.all()),
                }
            )
        rows.sort(key=lambda row: (row["sort_position"], row["sort_kind"]))
        context["order_fields"] = rows
        return context

    def store_customer_fields(self, fields):
        self.exhibitor_settings.order_field_settings = {
            field["key"]: {"active": field["active"], "required": field["required"], "position": field["position"]}
            for field in fields
        }
        self.exhibitor_settings.save(update_fields=["order_field_settings"])

    def post(self, request, *args, **kwargs):
        order_param = request.POST.get("order")
        if order_param:
            self.save_order(order_param)
            return HttpResponse(status=204)

        fields = self.exhibitor_settings.normalized_order_field_settings
        for field in fields:
            key = field["key"]
            field["active"] = field["active_locked"] or request.POST.get(f"{key}_active") == "on"
            field["required"] = field["active"] and (
                field["required_locked"] or request.POST.get(f"{key}_required") == "required"
            )
        questions = list(self.get_questions())
        for question in questions:
            question.active = request.POST.get(f"question_{question.pk}_active") == "on"
            question.required = request.POST.get(f"question_{question.pk}_required") == "required"
        with transaction.atomic():
            self.store_customer_fields(fields)
            if questions:
                ExhibitionOrderQuestion.objects.bulk_update(questions, ["active", "required"])
            request.event.log_action(LOG_ORDER_FORM_CHANGED, user=request.user)

        messages.success(request, _("Your changes have been saved."))
        return redirect("plugins:exhibition:products.order_form", **event_kwargs(request.event))

    def save_order(self, order_param):
        """Store a drag-and-drop order of customer and custom fields; fields left out keep their order after them."""
        fields = {field["key"]: field for field in self.exhibitor_settings.normalized_order_field_settings}
        questions = {question.pk: question for question in self.get_questions()}
        ordered = []
        for token in (raw_token.strip() for raw_token in order_param.split(",")):
            if token in fields:
                item = fields.pop(token)
            elif token.isdigit() and int(token) in questions:
                item = questions.pop(int(token))
            else:
                continue
            ordered.append(item)
        remaining = [(field["position"], 0, field) for field in fields.values()]
        remaining += [(question.position, 1, question) for question in questions.values()]
        ordered += [item for position, kind, item in sorted(remaining, key=lambda entry: entry[:2])]
        reordered_questions = []
        for position, item in enumerate(ordered):
            if isinstance(item, ExhibitionOrderQuestion):
                item.position = position
                reordered_questions.append(item)
            else:
                item["position"] = position
        with transaction.atomic():
            self.store_customer_fields([item for item in ordered if isinstance(item, dict)])
            if reordered_questions:
                ExhibitionOrderQuestion.objects.bulk_update(reordered_questions, ["position"])


class ExhibitionOrderQuestionMixin(EventPermissionRequiredMixin):
    permission = "can_change_event_settings"

    def get_queryset(self):
        return ExhibitionOrderQuestion.objects.filter(event=self.request.event)

    def get_success_url(self):
        return reverse("plugins:exhibition:products.order_form", kwargs=event_kwargs(self.request.event))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cancel_url"] = self.get_success_url()
        return context


class ExhibitionOrderQuestionFormMixin(ExhibitionOrderQuestionMixin, ExhibitionQuestionOptionFormSetMixin):
    model = ExhibitionOrderQuestion
    form_class = ExhibitionOrderQuestionForm
    template_name = "exhibitors/call_question_form.html"
    option_formset_class = ExhibitionOrderQuestionOptionFormSet
    option_model = ExhibitionOrderQuestionOption

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return super().form_invalid(form)


class ExhibitionOrderQuestionCreateView(ExhibitionOrderQuestionFormMixin, CreateView):
    def form_valid(self, form):
        if not self.option_formset.is_valid():
            return self.form_invalid(form)
        with transaction.atomic():
            response = super().form_valid(form)
            self.save_option_formset()
            self.object.log_action(
                LOG_ORDER_QUESTION_ADDED,
                data={"question": self.object.localized_question},
                user=self.request.user,
            )
        return response


class ExhibitionOrderQuestionEditView(ExhibitionOrderQuestionFormMixin, UpdateView):
    def form_valid(self, form):
        if not self.option_formset.is_valid():
            return self.form_invalid(form)
        with transaction.atomic():
            response = super().form_valid(form)
            self.save_option_formset()
            self.object.log_action(
                LOG_ORDER_QUESTION_CHANGED,
                data={"changed": form.changed_data},
                user=self.request.user,
            )
        return response


class ExhibitionOrderQuestionDeleteView(ExhibitionOrderQuestionMixin, DeleteView):
    model = ExhibitionOrderQuestion
    template_name = "exhibitors/order_question_delete.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["has_answers"] = self.object.answers.exists()
        context["dependent_questions"] = list(self.object.dependent_questions.all())
        return context

    def form_valid(self, form):
        if self.object.answers.exists():
            messages.error(
                self.request,
                _("Buyers have answered this field, so it cannot be deleted. You can deactivate it instead."),
            )
            return redirect(self.get_success_url())
        self.object.log_action(
            LOG_ORDER_QUESTION_DELETED,
            data={"question": self.object.localized_question},
            user=self.request.user,
        )
        return super().form_valid(form)


class DefaultFieldMixin(EventPermissionRequiredMixin):
    permission = "can_change_settings"

    def dispatch(self, request, *args, **kwargs):
        if kwargs.get("key") not in REQUEST_DEFAULT_FIELD_KEYS:
            raise Http404(_("The requested form field does not exist."))
        return super().dispatch(request, *args, **kwargs)

    def get_exhibition_settings(self):
        return ExhibitorSettings.objects.get_or_create(event=self.request.event)[0]

    def get_field_setting(self):
        return self.get_exhibition_settings().normalized_request_field_settings[self.kwargs["key"]]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["field_setting"] = self.get_field_setting()
        return context

    def get_success_url(self):
        return reverse(
            "plugins:exhibition:call.questions",
            kwargs=event_kwargs(self.request.event),
        )


class ExhibitionDefaultFieldEditView(DefaultFieldMixin, FormView):
    form_class = ExhibitionDefaultFieldForm
    template_name = "exhibitors/call_default_field_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        field_setting = self.get_field_setting()
        kwargs["field_setting"] = field_setting
        kwargs.setdefault("initial", {}).update(
            {
                "label": field_setting["custom_label"] or "",
                "help_text": field_setting["custom_help_text"] or "",
            }
        )
        return kwargs

    def form_valid(self, form):
        settings = self.get_exhibition_settings()
        request_field_settings = settings.normalized_request_field_settings
        key = self.kwargs["key"]
        request_field_settings[key]["custom_label"] = form.cleaned_data["label"].strip() or None
        request_field_settings[key]["custom_help_text"] = form.cleaned_data["help_text"].strip() or None
        settings.request_field_settings = storable_request_field_settings(request_field_settings)
        settings.save(update_fields=["request_field_settings"])
        messages.success(self.request, _("Your changes have been saved."))
        return redirect(self.get_success_url())

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return super().form_invalid(form)


class ExhibitionDefaultFieldResetView(DefaultFieldMixin, TemplateView):
    template_name = "exhibitors/call_default_field_reset.html"

    def post(self, request, *args, **kwargs):
        settings = self.get_exhibition_settings()
        request_field_settings = settings.normalized_request_field_settings
        key = kwargs["key"]
        request_field_settings[key]["custom_label"] = None
        request_field_settings[key]["custom_help_text"] = None
        settings.request_field_settings = storable_request_field_settings(request_field_settings)
        settings.save(update_fields=["request_field_settings"])
        messages.success(request, _("The field has been reset to its default."))
        return redirect(self.get_success_url())


class ExhibitorCreateView(ExhibitorLinkFormsetMixin, EventPermissionRequiredMixin, CreateView):
    model = ExhibitorInfo
    form_class = ExhibitorInfoForm
    template_name = "exhibitors/add.html"
    permission = "can_change_event_settings"
    organization_type = None

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["organization_type"] = self.organization_type
        return kwargs

    def post(self, request, *args, **kwargs):
        self.object = None
        return self.post_with_formsets()

    @transaction.atomic
    def form_valid(self, form):
        form.instance.event = self.request.event
        persisted_files = self._snapshot_persisted_files(form)
        try:
            with transaction.atomic():
                response = super().form_valid(form)
                self.save_link_formsets()
                self.object.log_action(
                    LOG_ORGANIZATION_ADDED,
                    data={"name": localize_event_text(self.object.name), "booth_number": self.object.booth_number},
                    user=self.request.user,
                )
                if access_newly_granted(form.instance):
                    grant_lead_scanning_access(self.request, self.object)
                queue_profile_invitation(self.request.event, self.object)
                return response
        except IntegrityError as exc:
            if not _is_booth_number_unique_violation(exc):
                raise
            self._restore_files_after_conflict(form, persisted_files)
            form.add_error("booth_number", _("This booth number is already in use."))
            return self.form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["action"] = "create"
        context["organization_type"] = self.organization_type
        context["page_title"] = {
            "sponsor": _("Add a Sponsor"),
            "exhibitor": _("Add an Exhibitor"),
        }.get(self.organization_type, _("Add an Exhibitor or Sponsor"))
        return context

    def get_success_url(self):
        return organization_list_url(self.request.event, self.organization_type)


class ExhibitorEditView(ExhibitorLinkFormsetMixin, EventPermissionRequiredMixin, UpdateView):
    model = ExhibitorInfo
    form_class = ExhibitorInfoForm
    template_name = "exhibitors/add.html"
    permission = "can_change_event_settings"

    def get_queryset(self):
        return ExhibitorInfo.objects.filter(event=self.request.event)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self.post_with_formsets()

    def get_initial(self):
        initial = super().get_initial()
        obj = self.get_object()
        initial["lead_scanning_enabled"] = obj.lead_scanning_enabled
        return initial

    @transaction.atomic
    def form_valid(self, form):
        previous = (
            ExhibitorInfo.objects.filter(pk=self.object.pk)
            .values("lead_scanning_enabled", "allow_voucher_access")
            .first()
        ) or {}
        persisted_files = self._snapshot_persisted_files(form)

        try:
            with transaction.atomic():
                response = super().form_valid(form)
                self.save_link_formsets()
                profile_changes = [key for key in form.changed_data if not key.startswith("question_")]
                question_changes = [
                    int(key.split("_", 1)[1]) for key in form.changed_data if key.startswith("question_")
                ]
                if profile_changes:
                    self.object.log_action(
                        LOG_ORGANIZATION_CHANGED,
                        data={"changed": profile_changes},
                        user=self.request.user,
                    )
                if question_changes and form.linked_request:
                    form.linked_request.log_action(
                        LOG_REQUEST_CHANGED,
                        data={"changed_questions": question_changes},
                        user=self.request.user,
                    )
                if access_newly_granted(form.instance, previous):
                    grant_lead_scanning_access(self.request, self.object)
                return response
        except IntegrityError as exc:
            if not _is_booth_number_unique_violation(exc):
                raise
            self._restore_files_after_conflict(form, persisted_files)
            form.add_error("booth_number", _("This booth number is already in use."))
            return self.form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["action"] = "edit"
        context["page_title"] = {
            "sponsor": _("Edit Sponsor"),
            "exhibitor": _("Edit Exhibitor"),
            "both": _("Edit Exhibitor & Sponsor"),
        }.get(organization_type_of(self.object), _("Edit Exhibitor or Sponsor"))
        context["cancel_url"] = self.get_success_url()
        context["exhibition_orders"] = ExhibitionOrder.objects.for_organization(self.object).prefetch_related(
            Prefetch("positions", queryset=ExhibitionOrderPosition.objects.select_related("product")),
            Prefetch(
                "answers",
                queryset=ExhibitionOrderAnswer.objects.select_related("question")
                .prefetch_related("options")
                .order_by("question__position", "question_id"),
            ),
        )
        return context

    def get_success_url(self):
        return organization_list_return_url(self.request, self.object)


class ExhibitorDeleteView(EventPermissionRequiredMixin, DeleteView):
    model = ExhibitorInfo
    template_name = "exhibitors/delete.html"
    permission = ("can_change_event_settings",)

    def get_queryset(self):
        return ExhibitorInfo.objects.filter(event=self.request.event)

    def form_valid(self, form):
        self.object.log_action(
            LOG_ORGANIZATION_DELETED,
            data={"name": localize_event_text(self.object.name), "booth_number": self.object.booth_number},
            user=self.request.user,
        )
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        organization_type = organization_type_of(self.object)
        context["page_title"] = {
            "sponsor": _("Delete Sponsor"),
            "exhibitor": _("Delete Exhibitor"),
            "both": _("Delete Exhibitor & Sponsor"),
        }.get(organization_type, _("Delete Exhibitor or Sponsor"))
        context["cancel_url"] = self.get_success_url()
        returnable, deletable, kept = split_vouchers_for_deletion(self.object)
        context["vouchers_returned"] = len(returnable)
        context["vouchers_deleted"] = len(deletable)
        context["vouchers_kept"] = len(kept)
        context["voucher_emails_discarded"] = pending_voucher_emails(self.object).count()
        return context

    def get_success_url(self) -> str:
        return organization_list_return_url(self.request, self.object)


class ExhibitorCopyKeyView(EventPermissionRequiredMixin, View):
    permission = ("can_change_event_settings",)

    def get(self, request, *args, **kwargs):
        exhibitor = get_object_or_404(ExhibitorInfo, pk=kwargs["pk"], event=request.event)
        response = JsonResponse({"key": exhibitor.key})
        response["Cache-Control"] = "no-store"
        return response


class ExhibitorVoucherManageView(EventPermissionRequiredMixin, DetailView):
    model = ExhibitorInfo
    template_name = "exhibitors/vouchers.html"
    permission = ("can_change_event_settings",)
    context_object_name = "exhibitor"

    def get_queryset(self):
        return ExhibitorInfo.objects.filter(event=self.request.event)

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if request.GET.get("download") == "yes":
            return self.download_csv()
        return self.render_to_response(self.get_context_data())

    def voucher_links(self):
        return ExhibitorVoucher.objects.filter(exhibitor=self.object).select_related("voucher", "voucher__product")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        defaults = resolve_voucher_defaults(self.object)
        context.setdefault("form", ExhibitorVoucherBatchForm(initial={"count": defaults["count"]}))
        context["cancel_url"] = organization_list_return_url(self.request, self.object)
        context["vouchers"] = self.voucher_links()
        context["pool_tag"] = defaults["pool_tag"]
        context["pool_remaining"] = pool_remaining(self.request.event, defaults["pool_tag"])
        emails = ExhibitionEmailQueue.objects.filter(exhibitor=self.object, role=mail_helpers.VOUCHERS)
        context["voucher_sent_at"] = emails.filter(sent_at__isnull=False).aggregate(last=Max("sent_at"))["last"]
        context["voucher_pending"] = emails.filter(sent_at__isnull=True).exists()
        return context

    def download_csv(self):
        vouchers = [link.voucher for link in self.voucher_links()]
        payload = build_voucher_csv(self.request.event, vouchers)
        response = HttpResponse(payload.encode("utf-8"), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{VOUCHER_CSV_FILENAME}"'
        response["Cache-Control"] = "no-store"
        return response

    def get_success_url(self):
        return with_list_state(
            self.request,
            reverse("plugins:exhibition:vouchers", kwargs={**event_kwargs(self.request.event), "pk": self.object.pk}),
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        action = request.POST.get("action")
        if action == "delete":
            return self.remove_voucher(request)
        if action == "send":
            return self.send_vouchers(request)
        return self.create_vouchers(request)

    @transaction.atomic
    def remove_voucher(self, request):
        """Return a voucher to the pool by unlinking it; the code itself stays in Tickets."""
        link = get_object_or_404(
            ExhibitorVoucher.objects.select_for_update(),
            pk=request.POST.get("voucher"),
            exhibitor=self.object,
        )
        if link.voucher.redeemed:
            messages.error(request, _("This voucher has already been redeemed and cannot be returned."))
            return redirect(self.get_success_url())
        if voucher_was_emailed(link):
            messages.error(
                request,
                _(
                    "This code was already included in a voucher email to this organization, so it cannot be "
                    "returned to the pool. Delete it under Tickets → Vouchers instead."
                ),
            )
            return redirect(self.get_success_url())
        link.delete()
        messages.success(request, _("Voucher returned to the pool."))
        return redirect(self.get_success_url())

    @transaction.atomic
    def create_vouchers(self, request):
        form = ExhibitorVoucherBatchForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        count = form.cleaned_data["count"]
        if not count:
            form.add_error("count", _("Enter how many vouchers to take from the pool."))
            return self.render_to_response(self.get_context_data(form=form))
        if not self.claim_vouchers(count):
            form.add_error("count", self.pool_short_message(count))
            return self.render_to_response(self.get_context_data(form=form))
        messages.success(
            request,
            ngettext(
                "%(count)d voucher taken from the pool.",
                "%(count)d vouchers taken from the pool.",
                count,
            )
            % {"count": count},
        )
        return redirect(self.get_success_url())

    def claim_vouchers(self, count):
        defaults = resolve_voucher_defaults(self.object)
        return claim_pool_vouchers(self.object, count, pool_tag=defaults["pool_tag"])

    def pool_short_message(self, count):
        defaults = resolve_voucher_defaults(self.object)
        if not defaults["pool_tag"]:
            return _("No voucher pool is selected yet. Choose one under Settings → Vouchers.")
        remaining = pool_remaining(self.request.event, defaults["pool_tag"])
        return _("The pool only has %(remaining)d voucher(s) left, so %(count)d cannot be taken.") % {
            "remaining": remaining,
            "count": count,
        }

    @transaction.atomic
    def send_vouchers(self, request):
        """Take any requested vouchers from the pool, then outbox an email with every unused code."""
        form = ExhibitorVoucherBatchForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        count = form.cleaned_data["count"] or 0
        _email, vouchers, reason = mail_helpers.queue_unsent_voucher_email(
            request.event, self.object, requestor=request.user, extra=count
        )
        if reason == mail_helpers.VOUCHER_SKIP_NO_EMAIL:
            messages.error(request, _("No email address is on file, so vouchers cannot be emailed."))
            return redirect(self.get_success_url())
        if reason == mail_helpers.VOUCHER_SKIP_IN_OUTBOX:
            messages.error(
                request,
                _(
                    "A voucher email for this organization is already waiting in the outbox. "
                    "Send or delete it there before preparing another one."
                ),
            )
            return redirect(self.get_success_url())
        if reason == mail_helpers.VOUCHER_SKIP_POOL_EMPTY:
            form.add_error("count", self.pool_short_message(count))
            return self.render_to_response(self.get_context_data(form=form))
        if reason == mail_helpers.VOUCHER_SKIP_ALL_CLAIMED:
            form.add_error(
                "count",
                _(
                    "Every voucher this organization holds has already been claimed. "
                    "Take more from the pool to email new ones."
                ),
            )
            return self.render_to_response(self.get_context_data(form=form))
        if reason:
            form.add_error("count", _("This organization holds no vouchers yet, so there is nothing to email."))
            return self.render_to_response(self.get_context_data(form=form))
        messages.success(
            request,
            ngettext(
                "An email with %(count)d voucher code was placed in the outbox.",
                "An email with %(count)d voucher codes was placed in the outbox.",
                len(vouchers),
            )
            % {"count": len(vouchers)},
        )
        return redirect(self.get_success_url())


class ExhibitorPublishView(EventPermissionRequiredMixin, View):
    """Publish or unpublish organizations, one at a time or in bulk, from the organizer list."""

    permission = ("can_change_event_settings",)
    organization_type = None

    def list_url(self):
        query = self.request.GET.urlencode()
        url = organization_list_url(self.request.event, self.organization_type)
        return f"{url}?{query}" if query else url

    def scoped_queryset(self):
        queryset = ExhibitorInfo.objects.filter(event=self.request.event)
        if self.organization_type == "sponsor":
            return queryset.filter(is_sponsor=True)
        if self.organization_type == "exhibitor":
            return queryset.filter(is_exhibitor=True)
        return queryset

    def selected(self):
        pks = self.request.POST.getlist("selected")
        return self.scoped_queryset().filter(pk__in=pks) if pks else self.scoped_queryset().none()

    def unpublished_approved(self):
        """Approved organizations still waiting to be revealed."""
        return self.scoped_queryset().filter(active=True, published=False)

    def apply(self, queryset, published, requestor):
        """Write the flag against the current database state, so a concurrent withdrawal still wins.

        Returns the changed organizations and the exhibitors left unpublished for lack of a logo.
        """
        with transaction.atomic():
            rows = queryset.select_for_update().filter(published=not published)
            if published:
                rows = rows.filter(active=True)
            changed, blocked = [], []
            for organization in rows:
                if published and organization.missing_public_images:
                    blocked.append(organization)
                else:
                    changed.append(organization)
            if not changed:
                return [], blocked
            ExhibitorInfo.objects.filter(pk__in=[o.pk for o in changed]).update(published=published)
            action = LOG_ORGANIZATION_PUBLISHED if published else LOG_ORGANIZATION_UNPUBLISHED
            for organization in changed:
                organization.published = published
                organization.log_action(action, user=requestor)
        return changed, blocked

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        if action == "publish_all":
            return self.publish_all(request)
        if action in ("publish", "unpublish"):
            return self.publish_selected(request, published=action == "publish")
        messages.error(request, _("That action is not available."))
        return redirect(self.list_url())

    def publish_all(self, request):
        if not request.POST.get("confirmed"):
            waiting = list(self.unpublished_approved())
            return TemplateResponse(
                request,
                "exhibitors/publish_confirm.html",
                {
                    "organization_type": self.organization_type,
                    "waiting": [o for o in waiting if not o.missing_public_images],
                    "missing_images": [o for o in waiting if o.missing_public_images],
                    "waiting_ids": ",".join(str(o.pk) for o in waiting if not o.missing_public_images),
                    "list_url": self.list_url(),
                    "query_string": request.GET.urlencode(),
                },
            )
        # Publish only what the confirmation page listed; apply() re-checks each row under the lock.
        confirmed = self.scoped_queryset().filter(pk__in=self.confirmed_ids())
        published, blocked = self.apply(confirmed, True, request.user)
        self.report_blocked(request, blocked)
        if published:
            messages.success(request, self.published_message(len(published)))
        elif not blocked:
            messages.info(
                request,
                _(
                    "None of the confirmed organizations can be published any more. "
                    "Open the preview again to see the current list."
                ),
            )
        return redirect(self.list_url())

    def confirmed_ids(self):
        """IDs the confirmation page listed, sent as one field to stay under Django's POST field limit."""
        values = self.request.POST.get("organizations", "").split(",")
        ids = (int(value) for value in values if value.isascii() and value.isdigit() and len(value) <= 19)
        return [pk for pk in ids if pk < 2**63]

    def publish_selected(self, request, *, published):
        changed, blocked = self.apply(self.selected(), published, request.user)
        self.report_blocked(request, blocked)
        if changed:
            message = self.published_message if published else self.unpublished_message
            messages.success(request, message(len(changed)))
        elif not blocked:
            messages.info(request, _("Nothing changed: the selected organizations already had that status."))
        return redirect(self.list_url())

    @staticmethod
    def report_blocked(request, blocked):
        if not blocked:
            return
        messages.warning(
            request,
            ngettext(
                "%(count)d exhibitor could not be published because it is missing a logo.",
                "%(count)d exhibitors could not be published because they are missing a logo.",
                len(blocked),
            )
            % {"count": len(blocked)},
        )

    @staticmethod
    def published_message(count):
        return ngettext(
            "%(count)d organization is now visible on the public website.",
            "%(count)d organizations are now visible on the public website.",
            count,
        ) % {"count": count}

    @staticmethod
    def unpublished_message(count):
        return ngettext(
            "%(count)d organization was removed from the public website.",
            "%(count)d organizations were removed from the public website.",
            count,
        ) % {"count": count}


class ExhibitorVoucherBulkSendView(EventPermissionRequiredMixin, View):
    """Queue voucher emails for the organizations selected in the list, after confirmation."""

    permission = ("can_change_event_settings",)
    organization_type = None

    def selected_pks(self):
        return self.request.POST.getlist("selected")

    def target_queryset(self):
        queryset = ExhibitorInfo.objects.filter(event=self.request.event, pk__in=self.selected_pks()).prefetch_related(
            "source_requests__user"
        )
        if self.organization_type == "sponsor":
            queryset = queryset.filter(is_sponsor=True).order_by("sponsor_position", "name", "pk")
        elif self.organization_type == "exhibitor":
            queryset = queryset.filter(is_exhibitor=True).order_by("exhibitor_position", "name", "pk")
        else:
            queryset = queryset.order_by("name", "pk")
        return queryset

    def list_url(self):
        return organization_list_url(self.request.event, self.organization_type)

    def preview(self, exhibitors):
        """Split the list into who will be emailed and who cannot be, without claiming anything.

        Anyone holding no vouchers is still sendable when their pool can cover their share; the
        pool is drawn down as we go, so the preview reflects what the whole run would consume.
        """
        event_settings = event_exhibitor_settings(self.request.event)
        waiting = mail_helpers.organizations_with_voucher_email_in_outbox(exhibitors)
        remaining = {}
        sendable, no_email, no_vouchers, pool_short, all_claimed, in_outbox = [], [], [], [], [], []
        for exhibitor in exhibitors:
            if not exhibitor.recipient_email:
                no_email.append(exhibitor)
                continue
            if exhibitor.pk in waiting:
                in_outbox.append(exhibitor)
                continue
            existing = mail_helpers.exhibitor_vouchers(exhibitor)
            if existing:
                unused = mail_helpers.unclaimed_vouchers(exhibitor, existing)
                if not unused:
                    all_claimed.append(exhibitor)
                    continue
                exhibitor.voucher_total, exhibitor.voucher_new = len(unused), 0
                sendable.append(exhibitor)
                continue
            defaults = resolve_voucher_defaults(exhibitor, event_settings=event_settings)
            planned, pool_tag = defaults["count"], defaults["pool_tag"]
            if not planned:
                no_vouchers.append(exhibitor)
                continue
            if pool_tag not in remaining:
                remaining[pool_tag] = pool_remaining(self.request.event, pool_tag)
            if remaining[pool_tag] < planned:
                pool_short.append(exhibitor)
                continue
            remaining[pool_tag] -= planned
            exhibitor.voucher_total = exhibitor.voucher_new = planned
            sendable.append(exhibitor)
        return sendable, no_email, no_vouchers, pool_short, all_claimed, in_outbox

    def post(self, request, *args, **kwargs):
        if not self.selected_pks():
            messages.info(request, self.nothing_selected_message())
            return redirect(self.list_url())
        exhibitors = list(self.target_queryset())
        sendable, no_email, no_vouchers, pool_short, all_claimed, in_outbox = self.preview(exhibitors)

        if not request.POST.get("confirmed"):
            return render(
                request,
                "exhibitors/voucher_bulk_send.html",
                {
                    "organization_type": self.organization_type,
                    "sendable": sendable,
                    "no_email": no_email,
                    "no_vouchers": no_vouchers,
                    "pool_short": pool_short,
                    "all_claimed": all_claimed,
                    "in_outbox": in_outbox,
                    "selected": self.selected_pks(),
                    "list_url": self.list_url(),
                    "query_string": request.GET.urlencode(),
                },
            )

        skipped = {}
        if sendable:
            queued, skipped = self.queue_all(sendable, requestor=request.user)
            messages.success(
                request,
                ngettext(
                    "%(count)d voucher email was placed in the outbox.",
                    "%(count)d voucher emails were placed in the outbox.",
                    len(queued),
                )
                % {"count": len(queued)},
            )
        else:
            messages.info(request, _("There is nobody to send vouchers to in this selection."))
        self.report_skipped(
            no_email=len(no_email) + len(skipped.get(mail_helpers.VOUCHER_SKIP_NO_EMAIL, [])),
            no_vouchers=len(no_vouchers) + len(skipped.get(mail_helpers.VOUCHER_SKIP_NO_VOUCHERS, [])),
            pool_short=len(pool_short) + len(skipped.get(mail_helpers.VOUCHER_SKIP_POOL_EMPTY, [])),
            all_claimed=len(all_claimed) + len(skipped.get(mail_helpers.VOUCHER_SKIP_ALL_CLAIMED, [])),
            in_outbox=len(in_outbox) + len(skipped.get(mail_helpers.VOUCHER_SKIP_IN_OUTBOX, [])),
        )
        return redirect(self.list_url())

    def report_skipped(self, *, no_email, no_vouchers, pool_short, all_claimed, in_outbox):
        if no_email:
            messages.warning(self.request, self.skipped_no_email_message(no_email))
        if no_vouchers:
            messages.warning(self.request, self.skipped_no_vouchers_message(no_vouchers))
        if pool_short:
            messages.warning(
                self.request,
                ngettext(
                    "%(count)d was skipped because no unassigned codes were available from their pool.",
                    "%(count)d were skipped because no unassigned codes were available from their pool.",
                    pool_short,
                )
                % {"count": pool_short},
            )
        if all_claimed:
            messages.info(
                self.request,
                ngettext(
                    "%(count)d was skipped because all of their vouchers have already been claimed.",
                    "%(count)d were skipped because all of their vouchers have already been claimed.",
                    all_claimed,
                )
                % {"count": all_claimed},
            )
        if in_outbox:
            messages.info(
                self.request,
                ngettext(
                    "%(count)d was skipped because a voucher email for it is already waiting in the outbox.",
                    "%(count)d were skipped because a voucher email for them is already waiting in the outbox.",
                    in_outbox,
                )
                % {"count": in_outbox},
            )

    def queue_all(self, sendable, *, requestor):
        # No transaction around the batch: each organization commits on its own and frees its lock.
        return mail_helpers.queue_voucher_emails(self.request.event, sendable, requestor=requestor, issue_missing=True)

    def nothing_selected_message(self):
        if self.organization_type == "sponsor":
            return _("Select the sponsors you want to send vouchers to first.")
        return _("Select the exhibitors you want to send vouchers to first.")

    def skipped_no_email_message(self, count):
        if self.organization_type == "sponsor":
            text = ngettext(
                "%(count)d sponsor was skipped because it has no email address.",
                "%(count)d sponsors were skipped because they have no email address.",
                count,
            )
        else:
            text = ngettext(
                "%(count)d exhibitor was skipped because it has no email address.",
                "%(count)d exhibitors were skipped because they have no email address.",
                count,
            )
        return text % {"count": count}

    def skipped_no_vouchers_message(self, count):
        if self.organization_type == "sponsor":
            text = ngettext(
                "%(count)d sponsor was skipped because their voucher count is set to 0.",
                "%(count)d sponsors were skipped because their voucher count is set to 0.",
                count,
            )
        else:
            text = ngettext(
                "%(count)d exhibitor was skipped because their voucher count is set to 0.",
                "%(count)d exhibitors were skipped because their voucher count is set to 0.",
                count,
            )
        return text % {"count": count}


class ExhibitorDeviceManageView(EventPermissionRequiredMixin, DetailView):
    model = ExhibitorInfo
    template_name = "exhibitors/devices.html"
    permission = ("can_change_event_settings",)
    context_object_name = "exhibitor"

    def get_queryset(self):
        return ExhibitorInfo.objects.filter(event=self.request.event, is_exhibitor=True)

    def can_provision(self):
        return self.request.user.has_organizer_permission(
            self.request.event.organizer, "can_change_organizer_settings", request=self.request
        )

    def device_links(self):
        return ExhibitorDevice.objects.filter(exhibitor=self.object).select_related("device")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault("form", ExhibitorDeviceProvisionForm())
        context["device_links"] = self.device_links()
        context["can_provision"] = self.can_provision()
        context["cancel_url"] = organization_list_return_url(self.request, self.object)
        return context

    def get_success_url(self):
        return with_list_state(
            self.request,
            reverse("plugins:exhibition:devices", kwargs={**event_kwargs(self.request.event), "pk": self.object.pk}),
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.can_provision():
            raise PermissionDenied()
        if request.POST.get("action") == "reset":
            return self.reset_tokens(request)
        return self.provision_devices(request)

    @transaction.atomic
    def provision_devices(self, request):
        form = ExhibitorDeviceProvisionForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        count = form.cleaned_data["count"]
        exhibitor = self.get_queryset().select_for_update().get(pk=self.object.pk)
        provision_exhibitor_devices(exhibitor, count, user=request.user)
        messages.success(
            request,
            ngettext("%(count)d device added.", "%(count)d devices added.", count) % {"count": count},
        )
        if exhibitor.lead_scanning_enabled:
            queue_exhibitor_access_mail(request, exhibitor)
        return redirect(self.get_success_url())

    @transaction.atomic
    def reset_tokens(self, request):
        disconnected = reset_exhibitor_device_setup(self.object, user=request.user)
        if disconnected:
            messages.warning(
                request,
                ngettext(
                    "New setup tokens generated. %(count)d device that was already scanning is now disconnected "
                    "and must be set up again.",
                    "New setup tokens generated. %(count)d devices that were already scanning are now disconnected "
                    "and must be set up again.",
                    len(disconnected),
                )
                % {"count": len(disconnected)},
            )
        else:
            messages.success(request, _("New setup tokens generated."))
        if self.object.lead_scanning_enabled:
            queue_exhibitor_access_mail(request, self.object)
        return redirect(self.get_success_url())


EMAIL_MANAGE_PERMISSION = (
    "can_change_event_settings",
    "can_change_exhibition_proposals",
    "is_exhibition_reviewer",
)


class EmailComposeRecipientsView(EventPermissionRequiredMixin, View):
    """The organizations the compose filters in the query string reach, resolved as sending would."""

    permission = EMAIL_MANAGE_PERMISSION

    def get(self, request, *args, **kwargs):
        show_emails = not should_hide_applicant_emails(request.user, request.event, request=request)
        form = ExhibitionComposeForm(data=request.GET, event=request.event, show_emails=show_emails, saving_draft=True)
        if not form.is_valid():
            return JsonResponse({"error": str(_("These filters are not valid."))}, status=400)
        exhibition_requests, profiles = form.recipients()
        entries = [
            (localize_event_text(item.name) or str(item.name), mail_helpers.request_recipient(item))
            for item in exhibition_requests
        ]
        entries += [(localize_event_text(item.name) or str(item.name), item.recipient_email) for item in profiles]
        entries.sort(key=lambda entry: entry[0].lower())
        recipients = [{"name": name, "email": email if show_emails else ""} for name, email in entries]
        return JsonResponse({"count": len(recipients), "recipients": recipients})


class EmailComposeView(EventPermissionRequiredMixin, FormView):
    """Compose a broadcast email to a filtered group of applicants, or to one applicant via ``?request=<code>``.

    ``?draft=<pk>`` reopens a saved draft; queuing it removes the draft.
    """

    permission = EMAIL_MANAGE_PERMISSION
    template_name = "exhibitors/email_compose.html"
    form_class = ExhibitionComposeForm

    @cached_property
    def draft(self):
        pk = self.request.GET.get("draft")
        if not pk:
            return None
        return get_object_or_404(ExhibitionEmailDraft, event=self.request.event, pk=pk)

    @property
    def saving_draft(self):
        return self.request.method == "POST" and "_draft" in self.request.POST

    @cached_property
    def single_request(self):
        if self.draft is not None:
            return self.draft.exhibition_request
        code = self.request.GET.get("request")
        if not code:
            return None
        exhibition_request = get_object_or_404(
            ExhibitionRequest.objects.select_related("user"), event=self.request.event, code=code
        )
        if not mail_helpers.request_recipient(exhibition_request):
            raise Http404()
        return exhibition_request

    def single_request_url(self):
        return reverse(
            "plugins:exhibition:request.detail",
            kwargs={**event_kwargs(self.request.event), "code": self.single_request.code},
        )

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        kwargs["single_recipient"] = self.single_request is not None
        kwargs["show_emails"] = not should_hide_applicant_emails(
            self.request.user, self.request.event, request=self.request
        )
        kwargs["saving_draft"] = self.saving_draft
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        if self.draft is not None:
            initial.update(self.draft.form_initial())
        elif self.single_request is not None:
            initial["subject"], initial["body"] = mail_helpers.get_email_template(
                self.request.event, mail_helpers.REQUEST_MESSAGE
            )
        template_pk = self.request.GET.get("template")
        if template_pk:
            template = ExhibitionCustomEmailTemplate.objects.filter(event=self.request.event, pk=template_pk).first()
            if template:
                initial["subject"] = template.subject
                initial["body"] = template.body
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["custom_templates"] = ExhibitionCustomEmailTemplate.objects.filter(event=self.request.event)
        context["locales"] = self.request.event.settings.locales
        context["draft"] = self.draft
        if self.single_request is not None:
            context["single_request"] = self.single_request
            context["single_recipient"] = request_email_recipient(self.request, self.single_request)
        return context

    def draft_already_queued(self):
        messages.info(self.request, _("This draft has already been sent or placed in the outbox."))
        return redirect("plugins:exhibition:email.outbox", **event_kwargs(self.request.event))

    def save_draft(self, form):
        with transaction.atomic():
            if self.draft is None:
                draft = ExhibitionEmailDraft(event=self.request.event, exhibition_request=self.single_request)
            else:
                # Saving the stale instance after a concurrent send deleted it would insert the draft again.
                draft = ExhibitionEmailDraft.objects.select_for_update().filter(pk=self.draft.pk).first()
                if draft is None:
                    return self.draft_already_queued()
            previous_attachment_id = draft.attachment_id
            draft.fill_from_form(form.cleaned_data)
            if draft.attachment_id != previous_attachment_id:
                mail_helpers.keep_attachment(draft.attachment)
            draft.save()
            if previous_attachment_id != draft.attachment_id:
                mail_helpers.release_attachment(previous_attachment_id)
        messages.success(self.request, _("The draft has been saved."))
        return redirect(self.drafts_url())

    def drafts_url(self):
        return list_return_url(
            self.request, reverse("plugins:exhibition:email.drafts", kwargs=event_kwargs(self.request.event))
        )

    def queue_emails(self, form, scheduled_at, send_now):
        """Queue the composed email, consuming the draft it came from so that draft is queued only once.

        Returns ``None`` when the draft was already queued by another request.
        """
        if self.single_request is not None:
            exhibition_requests, profiles = [self.single_request], []
        else:
            exhibition_requests, profiles = form.recipients()
        self.dropped = []
        with transaction.atomic():
            draft = None
            if self.draft is not None:
                # A second submission of the same draft waits on this lock, then finds the draft gone.
                draft = ExhibitionEmailDraft.objects.select_for_update().filter(pk=self.draft.pk).first()
                if draft is None:
                    return None
            created = mail_helpers.queue_compose_emails(
                self.request.event,
                exhibition_requests,
                form.cleaned_data["subject"],
                form.cleaned_data["body"],
                exhibitors=profiles,
                scheduled_at=scheduled_at,
                send_now=send_now,
                requestor=self.request.user,
                role=self.compose_role(form),
                dropped=self.dropped,
                attachment=form.cleaned_data.get("attachment") or None,
            )
            if (created or self.dropped) and draft is not None:
                draft.delete()
        return created

    def compose_role(self, form):
        """Tag emails for a group that is checked again at send time; picked organizations are not re-checked."""
        if self.single_request is not None or form.cleaned_data.get("organizations"):
            return ""
        return mail_helpers.compose_role(
            form.cleaned_data.get("states"),
            form.cleaned_data.get("organization_type"),
            form.cleaned_data.get("sponsor_group"),
        )

    def form_valid(self, form):
        from .tasks import send_scheduled_email

        if self.saving_draft:
            return self.save_draft(form)

        event = self.request.event
        scheduled_at = form.cleaned_data.get("scheduled_at")
        send_now = "_send" in self.request.POST and not scheduled_at

        created = self.queue_emails(form, scheduled_at, send_now)
        if created is None:
            return self.draft_already_queued()
        if not created and not self.dropped:
            messages.warning(self.request, _("No applicants matched the selected filters."))
            return self.form_invalid(form)

        if scheduled_at:
            for queued in created:
                send_scheduled_email.apply_async(args=[event.pk, queued.pk], eta=scheduled_at)

        if self.single_request is not None:
            return self.single_request_done(created[0], scheduled_at)

        count = len(created)
        if scheduled_at:
            messages.success(
                self.request,
                ngettext("%(count)d email has been scheduled.", "%(count)d emails have been scheduled.", count)
                % {"count": count},
            )
            return redirect("plugins:exhibition:email.outbox", **event_kwargs(event))
        if send_now:
            report_sent_emails(
                self.request,
                len(created),
                len(self.dropped),
                _("No emails were sent."),
            )
            return redirect("plugins:exhibition:email.sent", **event_kwargs(event))
        messages.success(
            self.request,
            ngettext(
                "%(count)d email has been placed in the outbox.",
                "%(count)d emails have been placed in the outbox.",
                count,
            )
            % {"count": count},
        )
        return redirect("plugins:exhibition:email.outbox", **event_kwargs(event))

    def single_request_done(self, queued, scheduled_at):
        """Note the email on the applicant's request and return to its review page."""
        self.single_request.log_action(
            LOG_REQUEST_EMAILED,
            user=self.request.user,
            data={
                "subject": queued.subject,
                "to": queued.to_email,
                "sent": bool(queued.sent_at),
                "scheduled": bool(scheduled_at),
            },
        )
        if scheduled_at:
            messages.success(self.request, _("The email has been scheduled."))
        elif queued.sent_at:
            messages.success(self.request, _("The email has been sent."))
        else:
            messages.success(self.request, _("The email has been placed in the outbox."))
        return redirect(self.single_request_url())

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return super().form_invalid(form)


def request_email_recipient(request, exhibition_request):
    """Recipient address as the current user may see it, hidden for reviewers who cannot see emails."""
    if should_hide_applicant_emails(request.user, request.event, request=request):
        return None
    return mail_helpers.request_recipient(exhibition_request)


class ApplicantEmailVisibilityMixin:
    """Hide recipient addresses from reviewers whose teams may not see applicant emails."""

    @cached_property
    def hide_applicant_emails(self):
        return should_hide_applicant_emails(self.request.user, self.request.event, request=self.request)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["hide_applicant_emails"] = self.hide_applicant_emails
        return context


VOUCHER_REMINDER_LABEL = _("Vouchers not all used")


def send_queued_emails(rows, requestor):
    """Send ``rows``; returns how many went out and how many were dropped for leaving their group."""
    sent = skipped = 0
    for row in rows:
        if row.send(requestor=requestor):
            sent += 1
        elif row.pk is None:
            skipped += 1
    return sent, skipped


def report_sent_emails(request, sent, skipped, nothing_message):
    """Tell the organizer what a send did, using ``nothing_message`` when no row was sent or dropped."""
    if sent:
        messages.success(
            request,
            ngettext("%(count)d email has been sent.", "%(count)d emails have been sent.", sent) % {"count": sent},
        )
    if skipped:
        messages.warning(
            request,
            ngettext(
                "%(count)d email was not sent: its recipient no longer belongs to the group it was written for.",
                "%(count)d emails were not sent: their recipients no longer belong to the group they were written for.",
                skipped,
            )
            % {"count": skipped},
        )
    if not sent and not skipped:
        messages.info(request, nothing_message)


def group_email_entries(emails):
    """Collapse rows that share a compose batch into one entry per message."""
    entries = []
    by_batch = {}
    for email in emails:
        if email.batch is None:
            entries.append(
                {
                    "pk": email.pk,
                    "subject": email.subject,
                    "recipients": [email.to_email],
                    "created": email.created,
                    "sent_at": email.sent_at,
                    "scheduled_at": email.scheduled_at,
                    "is_batch": False,
                    "has_attachment": bool(email.attachment_id),
                }
            )
            continue
        key = str(email.batch)
        entry = by_batch.get(key)
        if entry is None:
            entry = {
                "pk": email.pk,
                "subject": email.subject,
                "recipients": [],
                "created": email.created,
                "sent_at": email.sent_at,
                "scheduled_at": email.scheduled_at,
                "is_batch": True,
                "group_label": VOUCHER_REMINDER_LABEL if mail_helpers.is_voucher_reminder(email.role) else "",
                "has_attachment": bool(email.attachment_id),
            }
            by_batch[key] = entry
            entries.append(entry)
        entry["recipients"].append(email.to_email)
    return entries


class EmailListMixin(ApplicantEmailVisibilityMixin, FilteredListMixin):
    """Shared search, ordering and batch-aware pagination for the outbox and sent lists."""

    context_object_name = "emails"
    date_field = "created"
    partial_template_name = None

    def base_queryset(self):
        raise NotImplementedError

    def build_filter_form(self):
        return EmailFilterForm(
            data=self.request.GET, date_field=self.date_field, hide_emails=self.hide_applicant_emails
        )

    def batch_representatives(self, base, matched):
        """One row per message: the lowest-numbered row of each batch, plus every unbatched row."""
        batches = matched.filter(batch__isnull=False).order_by().values("batch")
        representatives = base.filter(batch__in=batches).order_by().values("batch").annotate(first=Min("pk"))
        return base.filter(
            Q(pk__in=matched.filter(batch__isnull=True).order_by().values("pk"))
            | Q(pk__in=representatives.values("first"))
        )

    def get_queryset(self):
        base = self.base_queryset()
        queryset = self.batch_representatives(base, self.apply_filters(base))
        if self.filter_form.is_valid() and self.filter_form.cleaned_data.get("ordering"):
            return self.filter_form.apply_ordering(queryset)
        return queryset.order_by("-" + self.date_field, "-pk")

    def expand_batches(self, representatives):
        """Restore every recipient row of the batches shown on the current page."""
        rows = list(representatives)
        batches = [row.batch for row in rows if row.batch]
        if not batches:
            return rows
        siblings = {}
        for email in self.base_queryset().filter(batch__in=batches).order_by("pk"):
            siblings.setdefault(email.batch, []).append(email)
        expanded = []
        for row in rows:
            expanded.extend(siblings.get(row.batch, [row]) if row.batch else [row])
        return expanded

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["entries"] = group_email_entries(self.expand_batches(context["emails"]))
        context["date_field"] = self.date_field
        context["query_string"] = self.request.GET.urlencode()
        return context

    def get_template_names(self):
        if self.request.headers.get("x-requested-with") == "XMLHttpRequest":
            return [self.partial_template_name]
        return [self.template_name]


def bulk_email_selection_limit():
    """Most rows a bulk email request can carry, or ``None`` when Django sets no cap.

    Each selected row is its own POST field, and Django rejects a request with
    more than ``DATA_UPLOAD_MAX_NUMBER_FIELDS`` of them. The discard confirmation
    re-posts the selection alongside the CSRF token, ``op`` and ``confirmed``.
    """
    limit = django_settings.DATA_UPLOAD_MAX_NUMBER_FIELDS
    return None if limit is None else limit - 3


class EmailOutboxListView(EmailListMixin, EventPermissionRequiredMixin, ListView):
    """Unsent queued emails awaiting organiser review."""

    model = ExhibitionEmailQueue
    permission = EMAIL_MANAGE_PERMISSION
    template_name = "exhibitors/email_outbox.html"
    partial_template_name = "exhibitors/_email_outbox_body.html"
    date_field = "created"
    selection_field = "pk"

    def base_queryset(self):
        return ExhibitionEmailQueue.objects.filter(event=self.request.event, sent_at__isnull=True)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["selection_limit"] = bulk_email_selection_limit()
        return context


class EmailSentListView(EmailListMixin, EventPermissionRequiredMixin, ListView):
    """Read-only list of already-sent emails."""

    model = ExhibitionEmailQueue
    permission = EMAIL_MANAGE_PERMISSION
    template_name = "exhibitors/email_sent.html"
    partial_template_name = "exhibitors/_email_sent_body.html"
    date_field = "sent_at"

    def base_queryset(self):
        return ExhibitionEmailQueue.objects.filter(event=self.request.event, sent_at__isnull=False)


class EmailDraftListView(EventPermissionRequiredMixin, ClampedPaginationMixin, ListView):
    """Composed emails saved for later. They stay here, unsent, until queued from the compose screen."""

    permission = EMAIL_MANAGE_PERMISSION
    template_name = "exhibitors/email_drafts.html"
    context_object_name = "drafts"

    def get_queryset(self):
        return ExhibitionEmailDraft.objects.filter(event=self.request.event).select_related(
            "exhibition_request", "sponsor_group"
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Drafts with the same audience share one recipient lookup per page.
        counts = {}
        for draft in context["drafts"]:
            selection = (
                draft.exhibition_request_id,
                tuple(sorted(draft.organizations or ())),
                tuple(sorted(draft.states or ())),
                draft.organization_type,
                draft.sponsor_group_id,
            )
            if selection not in counts:
                counts[selection] = draft.recipient_count()
            draft.recipient_total = counts[selection]
            picked = draft.exhibition_request_id or draft.organizations
            reminder = not picked and mail_helpers.VOUCHERS_NOT_ALL_USED in (draft.states or ())
            draft.group_label = VOUCHER_REMINDER_LABEL if reminder else ""
        return context


def outbox_return_url(request):
    """The outbox page a row action came from, without a finished bulk run's ``?bulk=done``."""
    url, _sep, query = list_return_url(
        request, reverse("plugins:exhibition:email.outbox", kwargs=event_kwargs(request.event))
    ).partition("?")
    params = QueryDict(query, mutable=True)
    params.pop("bulk", None)
    return f"{url}?{params.urlencode()}" if params else url


class EmailDraftDeleteView(EventPermissionRequiredMixin, DeleteView):
    """Discard a saved draft."""

    model = ExhibitionEmailDraft
    permission = EMAIL_MANAGE_PERMISSION
    template_name = "exhibitors/email_draft_delete.html"
    context_object_name = "draft"

    def get_queryset(self):
        return ExhibitionEmailDraft.objects.filter(event=self.request.event)

    def drafts_url(self):
        return list_return_url(
            self.request, reverse("plugins:exhibition:email.drafts", kwargs=event_kwargs(self.request.event))
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cancel_url"] = self.drafts_url()
        return context

    def get_success_url(self):
        messages.success(self.request, _("The draft has been discarded."))
        return self.drafts_url()


class EmailEditView(ApplicantEmailVisibilityMixin, EventPermissionRequiredMixin, UpdateView):
    """Preview and edit a queued (unsent) email before sending, or view a sent email."""

    model = ExhibitionEmailQueue
    form_class = ExhibitionEmailQueueForm
    permission = EMAIL_MANAGE_PERMISSION
    template_name = "exhibitors/email_edit.html"
    context_object_name = "email"

    def get_queryset(self):
        return ExhibitionEmailQueue.objects.filter(event=self.request.event)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        kwargs["hide_recipient"] = self.hide_applicant_emails
        return kwargs

    def batch_queryset(self):
        qs = ExhibitionEmailQueue.objects.filter(event=self.request.event, batch=self.object.batch)
        if self.object.sent_at is not None:
            qs = qs.filter(sent_at__isnull=False)
        return qs

    def editable_batch_queryset(self):
        return self.batch_queryset().filter(sent_at__isnull=True)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.object.batch:
            context["recipients"] = list(self.batch_queryset().values_list("to_email", flat=True))
        else:
            context["recipients"] = [self.object.to_email]
        context["is_sent"] = self.object.sent_at is not None
        return context

    def reschedule(self, rows, scheduled_at):
        from .tasks import send_scheduled_email

        if not scheduled_at:
            return
        for row in rows:
            send_scheduled_email.apply_async(args=[self.request.event.pk, row.pk], eta=scheduled_at)

    def form_valid(self, form):
        self.object = form.save(commit=False)
        subject = form.cleaned_data["subject"]
        body = form.cleaned_data["body"]
        scheduled_at = form.cleaned_data["scheduled_at"]
        attachment = form.cleaned_data.get("attachment") or None
        reschedule = "scheduled_at" in form.changed_data

        if self.object.batch:
            with transaction.atomic():
                rows = list(self.editable_batch_queryset().select_for_update())
                if not rows:
                    return self.already_handled()
                previous_ids = {row.attachment_id for row in rows}
                self.keep_new_attachment(previous_ids, attachment)
                ExhibitionEmailQueue.objects.filter(pk__in=[row.pk for row in rows]).update(
                    subject=subject, body=body, scheduled_at=scheduled_at, attachment=attachment
                )
                self.release_replaced_attachments(previous_ids, attachment)
            if "_send" in self.request.POST:
                for row in rows:
                    row.subject = subject
                    row.body = body
                    row.attachment = attachment
                sent, skipped = send_queued_emails(rows, self.request.user)
                if sent == len(rows):
                    messages.success(self.request, _("The emails have been saved and sent."))
                else:
                    report_sent_emails(self.request, sent, skipped, _("No emails were sent."))
            else:
                if reschedule:
                    self.reschedule(rows, scheduled_at)
                messages.success(self.request, _("The emails have been saved."))
            return redirect(self.get_success_url())

        with transaction.atomic():
            locked = (
                ExhibitionEmailQueue.objects.select_for_update().filter(pk=self.object.pk, sent_at__isnull=True).first()
            )
            if locked is None:
                return self.already_handled()
            previous_ids = {locked.attachment_id}
            self.keep_new_attachment(previous_ids, attachment)
            changed = [name for name in ("to_email", "subject", "body", "scheduled_at") if name in form.cleaned_data]
            for name in changed:
                setattr(locked, name, form.cleaned_data[name])
            locked.attachment = attachment
            locked.save(update_fields=[*changed, "attachment", "updated"])
            self.release_replaced_attachments(previous_ids, attachment)
            self.object = locked
        if "_send" in self.request.POST:
            if not self.object.send(requestor=self.request.user) and self.object.pk is None:
                messages.warning(
                    self.request,
                    _("The email was not sent: its recipient no longer belongs to the group it was written for."),
                )
            else:
                messages.success(self.request, _("The email has been saved and sent."))
        else:
            if reschedule:
                self.reschedule([self.object], scheduled_at)
            messages.success(self.request, _("The email has been saved."))
        return redirect(self.get_success_url())

    def already_handled(self):
        """Stop an edit whose email was sent or discarded while the organizer was editing it."""
        messages.warning(self.request, _("This email was already sent or discarded, so your changes were not saved."))
        return redirect(self.get_success_url())

    @staticmethod
    def keep_new_attachment(previous_ids, attachment):
        """Keep a newly chosen file; an unchanged one, such as a voucher CSV, keeps its own expiry."""
        if attachment is not None and attachment.pk not in previous_ids:
            mail_helpers.keep_attachment(attachment)

    @staticmethod
    def release_replaced_attachments(previous_ids, attachment):
        for previous_id in previous_ids - {getattr(attachment, "pk", None)}:
            mail_helpers.release_attachment(previous_id)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.sent_at is not None:
            messages.error(self.request, _("Cannot edit a sent email."))
            return redirect(self.get_success_url())
        return super().post(request, *args, **kwargs)

    def get_success_url(self):
        if ExhibitionEmailQueue.objects.filter(pk=self.object.pk, sent_at__isnull=False).exists():
            return reverse("plugins:exhibition:email.sent", kwargs=event_kwargs(self.request.event))
        return outbox_return_url(self.request)


class EmailSendView(EventPermissionRequiredMixin, View):
    """Send a queued email (or the whole batch it belongs to)."""

    permission = EMAIL_MANAGE_PERMISSION

    def post(self, request, *args, **kwargs):
        email = get_object_or_404(ExhibitionEmailQueue, pk=kwargs["pk"], event=request.event, sent_at__isnull=True)
        if email.batch:
            rows = ExhibitionEmailQueue.objects.filter(event=request.event, batch=email.batch, sent_at__isnull=True)
        else:
            rows = [email]
        sent, skipped = send_queued_emails(rows, request.user)
        report_sent_emails(request, sent, skipped, _("No emails were sent."))
        return redirect(outbox_return_url(request))


class EmailDeleteView(ApplicantEmailVisibilityMixin, EventPermissionRequiredMixin, DeleteView):
    """Discard a queued email (or the whole batch it belongs to)."""

    model = ExhibitionEmailQueue
    permission = EMAIL_MANAGE_PERMISSION
    template_name = "exhibitors/email_delete.html"
    context_object_name = "email"

    def get_queryset(self):
        return ExhibitionEmailQueue.objects.filter(event=self.request.event, sent_at__isnull=True)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.object.batch:
            context["recipients"] = list(
                self.get_queryset().filter(batch=self.object.batch).values_list("to_email", flat=True)
            )
        else:
            context["recipients"] = [self.object.to_email]
        context["cancel_url"] = outbox_return_url(self.request)
        return context

    def form_valid(self, form):
        self.object = self.get_object()
        success_url = self.get_success_url()
        if self.object.batch:
            self.get_queryset().filter(batch=self.object.batch).delete()
        else:
            self.object.delete()
        return redirect(success_url)

    def get_success_url(self):
        messages.success(self.request, _("The email has been discarded."))
        return outbox_return_url(self.request)


class EmailBulkActionView(EventPermissionRequiredMixin, View):
    """Send or discard several queued emails at once (selected rows or all)."""

    permission = EMAIL_MANAGE_PERMISSION

    def outbox_redirect(self, request, done=False):
        """Back to the outbox. ``?bulk=done`` tells the page its selection was consumed.

        Only set it once rows have actually been sent or discarded, so a cancelled
        confirmation or a request that did nothing leaves the selection to retry.
        """
        query_params = request.GET.copy()
        query_params.pop("select_all_pages", None)
        if done:
            query_params["bulk"] = "done"
        else:
            query_params.pop("bulk", None)
        query_string = query_params.urlencode()
        url = reverse("plugins:exhibition:email.outbox", kwargs=event_kwargs(request.event))
        if query_string:
            url = f"{url}?{query_string}"
        return redirect(url)

    def target_rows(self, request, scope):
        base = ExhibitionEmailQueue.objects.filter(event=request.event, sent_at__isnull=True)
        if scope == "all":
            if request.GET.get("select_all_pages") == "true" or request.POST.get("select_all_pages") == "true":
                filter_form = EmailFilterForm(
                    data=request.GET,
                    date_field="created",
                    hide_emails=should_hide_applicant_emails(request.user, request.event, request=request),
                )
                if filter_form.is_valid():
                    return filter_form.filter_qs(base)
                return base.none()
            return base
        selected = request.POST.getlist("selected")
        if not selected:
            return base.none()
        batches = [batch for batch in base.filter(pk__in=selected).values_list("batch", flat=True) if batch]
        return base.filter(Q(pk__in=selected) | Q(batch__in=batches))

    def post(self, request, *args, **kwargs):
        op = request.POST.get("op", "")
        action = "send" if op.startswith("send") else "discard" if op.startswith("discard") else None
        is_select_all = request.GET.get("select_all_pages") == "true" or request.POST.get("select_all_pages") == "true"
        scope = "all" if (op.endswith("_all") or (is_select_all and action is not None)) else "selected"

        if action is None:
            return self.outbox_redirect(request)

        rows = self.target_rows(request, scope)

        if action == "send":
            sent, skipped = send_queued_emails(rows, request.user)
            report_sent_emails(request, sent, skipped, _("No emails were selected."))
            return self.outbox_redirect(request, done=bool(sent or skipped))

        if request.POST.get("confirmed"):
            count = rows.count()
            rows.delete()
            if count:
                messages.success(
                    request,
                    ngettext("%(count)d email has been discarded.", "%(count)d emails have been discarded.", count)
                    % {"count": count},
                )
            else:
                messages.info(request, _("No emails were selected."))
            return self.outbox_redirect(request, done=bool(count))

        count = rows.count()
        if not count:
            messages.info(request, _("No emails were selected."))
            return self.outbox_redirect(request)

        query_params = request.GET.copy()
        query_params.pop("select_all_pages", None)
        return render(
            request,
            "exhibitors/email_bulk_discard.html",
            {
                "count": count,
                "scope": scope,
                "op": op,
                "is_select_all": is_select_all,
                "selected": request.POST.getlist("selected"),
                "query_string": request.GET.urlencode(),
                "cancel_query_string": query_params.urlencode(),
            },
        )


class EmailTemplatesView(EventPermissionRequiredMixin, TemplateView):
    """Edit the lifecycle email templates and organizer-defined custom templates."""

    permission = "can_change_event_settings"
    template_name = "exhibitors/email_templates.html"

    def get_form(self, data=None):
        return ExhibitionMailTemplatesForm(data=data, obj=self.request.event)

    def get_custom_panels(self, data=None):
        templates = ExhibitionCustomEmailTemplate.objects.filter(event=self.request.event)
        panels = []
        for template in templates:
            form = ExhibitionCustomEmailTemplateForm(
                data,
                instance=template,
                prefix=f"custom_{template.pk}",
                event=self.request.event,
            )
            panels.append(
                {
                    "pk": template.pk,
                    "label": template.name,
                    "role_slug": f"custom_{template.pk}",
                    "form": form,
                }
            )
        return panels

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = kwargs.get("form") or self.get_form()
        custom_panels = kwargs.get("custom_panels")
        if custom_panels is None:
            custom_panels = self.get_custom_panels()
        context["form"] = form
        context["template_panels"] = [
            {
                "role": role,
                "label": label,
                "subject_field": form[mail_helpers.subject_settings_key(role)],
                "body_field": form[mail_helpers.body_settings_key(role)],
            }
            for role, label in (
                (mail_helpers.REQUEST_NEW, _("Request received (confirmation)")),
                (mail_helpers.REQUEST_ACCEPTED, _("Request accepted")),
                (mail_helpers.REQUEST_REJECTED, _("Request rejected")),
                (mail_helpers.REQUEST_ORGANIZER, _("Request notification (organizer)")),
                (mail_helpers.EXHIBITOR_ACCESS, _("Exhibitor lead scanning key")),
                (mail_helpers.VOUCHERS, _("Vouchers")),
                (mail_helpers.EXHIBITOR_PROFILE, _("Profile created for the exhibitor (existing account)")),
                (mail_helpers.EXHIBITOR_PROFILE_NEW_ACCOUNT, _("Profile created for the exhibitor (new account)")),
                (mail_helpers.REQUEST_MESSAGE, _("Request more information")),
                (mail_helpers.ORDER_PLACED, _("Order placed (awaiting payment)")),
                (mail_helpers.ORDER_PAID, _("Order confirmed")),
            )
        ]
        context["custom_panels"] = custom_panels
        context["locales"] = self.request.event.settings.locales
        return context

    def post(self, request, *args, **kwargs):
        form = self.get_form(data=request.POST)
        custom_panels = self.get_custom_panels(data=request.POST)
        custom_valid = all(panel["form"].is_valid() for panel in custom_panels)
        if form.is_valid() and custom_valid:
            form.save()
            for panel in custom_panels:
                panel["form"].save()
            messages.success(request, _("Email templates have been saved."))
            return redirect("plugins:exhibition:email.templates", **event_kwargs(request.event))
        return self.render_to_response(self.get_context_data(form=form, custom_panels=custom_panels))


class EmailTemplatePreviewView(EventPermissionRequiredMixin, View):
    """Render draft template text with sample placeholder values, per locale.

    Consumed by core's shared ``richtextPreview.js`` (``data-email-preview-*``
    attributes): the role is passed as a query parameter on each panel's own
    preview URL, and the body text is posted as one ``body_<locale>`` field
    per rendered locale.
    """

    permission = EMAIL_MANAGE_PERMISSION

    def post(self, request, *args, **kwargs):
        role = request.GET.get("role", "")
        custom_pk = role[len("custom_") :] if role.startswith("custom_") else None
        if role in ("compose", "custom"):
            pass
        elif custom_pk is not None:
            if not ExhibitionCustomEmailTemplate.objects.filter(event=request.event, pk=custom_pk).exists():
                return JsonResponse({"detail": _("Unknown template.")}, status=400)
        elif role in mail_helpers.TEMPLATE_ROLES:
            pass
        else:
            return JsonResponse({"detail": _("Unknown template.")}, status=400)

        placeholder_context = mail_helpers.ROLE_PLACEHOLDER_CONTEXT.get(role, mail_helpers.REQUEST_PLACEHOLDER_CONTEXT)

        from eventyay.base.i18n import language
        from eventyay.base.services.mail import expand_email_variable_chips
        from eventyay.base.templatetags.rich_text import compile_email_body

        placeholders = mail_helpers.build_preview_placeholders(request.event, placeholder_context)
        event_locales = request.event.settings.locales
        region = request.event.settings.region

        def render(text):
            try:
                expanded = text.format_map(placeholders)
            except (KeyError, IndexError, ValueError):
                expanded = text
            expanded = expand_email_variable_chips(expanded, dict(placeholders))
            return compile_email_body(expanded)

        previews = {}
        for locale in event_locales:
            body = request.POST.get(f"body_{locale}", "")
            with language(locale, region):
                previews[locale] = render(body) if body else ""
        return JsonResponse({"previews": previews})


class CustomEmailTemplateCreateView(EventPermissionRequiredMixin, CreateView):
    model = ExhibitionCustomEmailTemplate
    form_class = ExhibitionCustomEmailTemplateForm
    permission = "can_change_event_settings"
    template_name = "exhibitors/email_custom_template_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["locales"] = self.request.event.settings.locales
        return context

    def form_valid(self, form):
        form.instance.event = self.request.event
        messages.success(self.request, _("Custom template has been created."))
        return super().form_valid(form)

    def form_invalid(self, form):
        messages.error(self.request, _("We could not save your changes. See below for details."))
        return super().form_invalid(form)

    def get_success_url(self):
        return reverse("plugins:exhibition:email.templates", kwargs=event_kwargs(self.request.event))


class CustomEmailTemplateDeleteView(EventPermissionRequiredMixin, DeleteView):
    model = ExhibitionCustomEmailTemplate
    permission = "can_change_event_settings"
    template_name = "exhibitors/email_custom_template_delete.html"

    def get_queryset(self):
        return ExhibitionCustomEmailTemplate.objects.filter(event=self.request.event)

    def form_valid(self, form):
        messages.success(self.request, _("Custom template has been deleted."))
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("plugins:exhibition:email.templates", kwargs=event_kwargs(self.request.event))
