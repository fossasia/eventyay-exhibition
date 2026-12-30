from django.core.exceptions import FieldDoesNotExist
from django.db import transaction
from django.db.models import Prefetch
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver
from django.template.loader import get_template
from django.templatetags.static import static
from django.urls import reverse
from django.utils.html import escape, format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from django_scopes import scopes_disabled
from eventyay.base import signals as core_signals
from eventyay.base.email import SimpleFunctionalMailTextPlaceholder
from eventyay.base.signals import (
    logentry_display,
    logentry_object_link,
    periodic_task,
    register_mail_placeholders,
    register_ticketing_anonymizers,
)
from eventyay.base.templatetags.money import money_filter
from eventyay.common.signals import user_dashboard_links, user_menu_items
from eventyay.common.utils.language import localize_event_text
from eventyay.control.signals import event_dashboard_components, nav_event_common, nav_global
from eventyay.presale.signals import (
    front_page_after_content,
    header_nav_tabs,
    html_head,
)

from . import waitinglist as _waitinglist  # noqa: F401 — registers periodic waiting-list assignment
from .anonymizer import LeadAttendeeAnonymizer
from .dashboard import user_has_exhibition_orders, user_has_exhibitions
from .mail import (
    invitation_url,
    my_exhibitions_url,
    order_invoice_url,
    order_product_list,
    order_public_url,
    render_device_tokens,
    render_voucher_list,
    request_admin_url,
    request_confirmation_url,
    request_public_url,
    sample_device_tokens,
    sample_invitation_url,
    sample_voucher_list,
)
from .models import (
    LOG_CALL_SECRET_REGENERATED,
    LOG_CALL_SETTINGS_CHANGED,
    LOG_EMAIL_SENT,
    LOG_EMAIL_SKIPPED,
    LOG_GROUP_ADDED,
    LOG_GROUP_CHANGED,
    LOG_GROUP_DELETED,
    LOG_ORDER_APPROVED,
    LOG_ORDER_CANCELLED,
    LOG_ORDER_DENIED,
    LOG_ORDER_EXPIRED,
    LOG_ORDER_FORM_CHANGED,
    LOG_ORDER_PAID,
    LOG_ORDER_PAYMENT_CHANGED,
    LOG_ORDER_PLACED,
    LOG_ORDER_QUESTION_ADDED,
    LOG_ORDER_QUESTION_CHANGED,
    LOG_ORDER_QUESTION_DELETED,
    LOG_ORDER_REFUND_CANCELLED,
    LOG_ORDER_REFUND_CREATED,
    LOG_ORDER_REFUND_DONE,
    LOG_ORDER_REFUND_FAILED,
    LOG_ORDER_STRIPE_RECONCILED,
    LOG_ORGANIZATION_ADDED,
    LOG_ORGANIZATION_CHANGED,
    LOG_ORGANIZATION_CREATED,
    LOG_ORGANIZATION_DELETED,
    LOG_ORGANIZATION_ORDER_CANCELLED,
    LOG_ORGANIZATION_ORDERED,
    LOG_ORGANIZATION_PUBLISHED,
    LOG_ORGANIZATION_REACTIVATED,
    LOG_ORGANIZATION_SYNCED,
    LOG_ORGANIZATION_UNPUBLISHED,
    LOG_PREFIX,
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
    LOG_WAITINGLIST_DELETED,
    LOG_WAITINGLIST_INVITE,
    REQUEST_LOG_ACTIONS,
    ExhibitionAnswer,
    ExhibitionEmailDraft,
    ExhibitionEmailQueue,
    ExhibitionOrder,
    ExhibitionOrderQuestion,
    ExhibitionOrderQuestionOption,
    ExhibitionProduct,
    ExhibitionProductCategory,
    ExhibitionQuestion,
    ExhibitionQuestionOption,
    ExhibitionQuota,
    ExhibitionRequest,
    ExhibitionRequestState,
    ExhibitorDevice,
    ExhibitorInfo,
    ExhibitorSettings,
    ExhibitorVoucher,
    SponsorGroup,
    clear_dependencies_on,
    exhibition_general_settings,
    prune_dependency_option,
)
from .orders import expire_overdue_orders, payment_instructions
from .utils import (
    add_external_image_csp_sources,
    exhibitor_login_email,
    pending_voucher_emails,
    public_exhibitors_queryset,
    split_vouchers_for_deletion,
)


def exhibition_access(event, request):
    """``(can_view_exhibitors, can_review)`` for the requesting user, both False when anonymous."""
    if not request or not request.user.is_authenticated:
        return False, False
    can_view_exhibitors = request.user.has_event_permission(
        event.organizer,
        event,
        ("can_change_event_settings", "can_view_orders"),
        request=request,
    )
    can_review = request.user.has_event_permission(
        event.organizer,
        event,
        ("can_change_exhibition_proposals", "is_exhibition_reviewer"),
        request=request,
    )
    return can_view_exhibitors, can_review


@receiver(nav_event_common, dispatch_uid="exhibition_nav_event_common")
def exhibition_nav_event_common(sender, request=None, **kwargs):
    can_view_exhibitors, can_review = exhibition_access(sender, request)
    if not can_view_exhibitors and not can_review:
        return []
    kwargs_url = {"organizer": sender.organizer.slug, "event": sender.slug}
    route = "plugins:exhibition:dashboard" if can_view_exhibitors else "plugins:exhibition:request.list"
    match = request.resolver_match
    return [
        {
            "label": _("Exhibition"),
            "url": reverse(route, kwargs=kwargs_url),
            "icon": "building-o",
            "active": bool(match and match.namespace == "plugins:exhibition"),
        }
    ]


@receiver(event_dashboard_components, dispatch_uid="exhibition_dashboard_component")
def exhibition_dashboard_component(sender, request=None, **kwargs):
    kwargs_url = {"organizer": sender.organizer.slug, "event": sender.slug}
    can_view_exhibitors, can_review = exhibition_access(sender, request)
    if can_review and not can_view_exhibitors:
        url = reverse("plugins:exhibition:request.list", kwargs=kwargs_url)
        description = _("Screen and evaluate exhibitor and sponsor requests for the event.")
        link_label = _("Request Review Dashboard")
    else:
        url = reverse("plugins:exhibition:dashboard", kwargs=kwargs_url)
        description = _(
            "Manage exhibitors and sponsors, maintain booth details, and create organization profiles for the event."
        )
        link_label = _("Exhibitors & Sponsors Dashboard")
    return format_html(
        '<div class="panel panel-default widget-container widget-small no-padding last-column">'
        '<div class="panel-heading"><h3 class="panel-title">{}</h3></div>'
        '<div class="panel-body"><p>{}</p><p>{} <a href="{}">{}</a></p></div>'
        "</div>",
        str(_("Exhibitors & Sponsors")),
        str(description),
        str(_("Go to")),
        url,
        str(link_label),
    )


@receiver(front_page_after_content, dispatch_uid="exhibition_front_page_supporters")
def presale_supported_by(sender, request=None, **kwargs):
    sponsor_groups = list(
        SponsorGroup.objects.filter(event=sender, show_on_front_page=True).prefetch_related(
            Prefetch(
                "organizations",
                queryset=ExhibitorInfo.objects.filter(
                    event=sender, is_sponsor=True, active=True, published=True
                ).order_by("sponsor_position", "name"),
                to_attr="front_page_organizations",
            )
        )
    )
    sponsor_groups = [
        group
        for group in sponsor_groups
        if any(organization.visible_logo_url for organization in group.front_page_organizations)
    ]
    sponsor_groups.sort(key=lambda group: (group.level, group.pk))

    if not sponsor_groups:
        return ""

    add_external_image_csp_sources(
        request,
        [
            organization.visible_logo_url
            for group in sponsor_groups
            for organization in group.front_page_organizations
            if organization.visible_logo_url
        ],
    )

    template = get_template("sponsors/presale_supported_by.html")
    return template.render(
        {
            "event": sender,
            "sponsor_groups": sponsor_groups,
        },
        request=request,
    )


@receiver(header_nav_tabs, dispatch_uid="exhibition_presale_nav_tab")
def exhibition_presale_nav_tab(sender, request=None, **kwargs):
    if not request:
        return ""

    links = []
    if public_exhibitors_queryset(sender).exists():
        links.append(
            format_html(
                '<a href="{}" class="header-tab {}"><i class="fa fa-building-o"></i> {}</a>',
                reverse(
                    "plugins:exhibition:public_list",
                    kwargs={
                        "organizer": sender.organizer.slug,
                        "event": sender.slug,
                    },
                ),
                "active"
                if "/exhibition/" in request.path_info
                and "/exhibition/call/" not in request.path_info
                and "/exhibition/packages/" not in request.path_info
                else "",
                _("Exhibition"),
            )
        )

    settings = ExhibitorSettings.objects.filter(
        event=sender,
        call_enabled=True,
    ).first()
    call_is_public = bool(
        settings and not settings.call_private and (settings.call_is_open or not settings.call_hide_after_deadline)
    )
    if call_is_public or (
        "web" in exhibition_general_settings(sender).sales_channels
        and ExhibitionProduct.objects.filter(event=sender).available().exists()
    ):
        call_label = (localize_event_text(settings.call_headline) if settings else "") or _("Call for Exhibitors")
        links.append(
            format_html(
                '<a href="{}" class="header-tab {}"><i class="fa fa-handshake-o"></i> {}</a>',
                reverse(
                    "plugins:exhibition:public_call",
                    kwargs={
                        "organizer": sender.organizer.slug,
                        "event": sender.slug,
                    },
                ),
                "active"
                if "/exhibition/call/" in request.path_info or "/exhibition/packages/" in request.path_info
                else "",
                call_label,
            )
        )

    return format_html_join("", "{}", ((link,) for link in links))


@receiver(html_head, dispatch_uid="exhibition_front_page_supporters_styles")
def presale_supported_by_styles(sender, request=None, **kwargs):
    return format_html(
        '<link rel="stylesheet" type="text/css" href="{}">',
        static("exhibition/css/presale-supported-by.css"),
    )


@receiver(register_mail_placeholders, dispatch_uid="exhibition_mail_placeholders")
def exhibition_mail_placeholders(sender, **kwargs):
    """Placeholders available in exhibition emails."""
    return [
        SimpleFunctionalMailTextPlaceholder(
            "event_name",
            ["event"],
            lambda event: str(event.name),
            lambda event: str(event.name),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "request_name",
            ["exhibition_request"],
            lambda exhibition_request: localize_event_text(exhibition_request.name) or str(exhibition_request.name),
            _("Acme Corp"),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "request_code",
            ["exhibition_request"],
            lambda exhibition_request: exhibition_request.code,
            "ABCD1234EFGH",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "request_type",
            ["exhibition_request"],
            lambda exhibition_request: _("Sponsor") if exhibition_request.is_sponsor else _("Exhibitor"),
            _("Exhibitor"),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "request_action",
            ["exhibition_request"],
            lambda exhibition_request: _("submitted"),
            _("submitted"),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "contact_name",
            ["exhibition_request"],
            lambda exhibition_request: (
                exhibition_request.user.get_full_name() or exhibition_request.user.email
                if exhibition_request.user_id
                else ""
            ),
            _("Jane Doe"),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "contact_email",
            ["exhibition_request"],
            lambda exhibition_request: (
                exhibition_request.email or (exhibition_request.user.email if exhibition_request.user_id else "")
            ),
            "jane@example.com",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "request_date",
            ["exhibition_request"],
            lambda exhibition_request: str(exhibition_request.updated),
            "2026-10-10 10:00",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "request_admin_url",
            ["exhibition_request"],
            request_admin_url,
            "https://example.com/orga/event/exhibition/call/requests/ABCD1234EFGH/",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "pending_request_count",
            ["event"],
            lambda event: "1",
            "1",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "request_url",
            ["exhibition_request"],
            request_public_url,
            "https://example.com/orga/event/exhibition/call/requests/ABCD1234EFGH/",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "confirmation_url",
            ["exhibition_request"],
            request_confirmation_url,
            "https://example.com/orga/event/exhibition/call/requests/ABCD1234EFGH/confirm/",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "name",
            ["exhibition_request"],
            lambda exhibition_request: (
                (exhibition_request.user.get_display_name() if exhibition_request.user_id else "") or ""
            ),
            _("Jane Doe"),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "exhibitor_name",
            ["exhibitor"],
            lambda exhibitor: localize_event_text(exhibitor.name) or str(exhibitor.name),
            _("Acme Corp"),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "invitation_link",
            ["invited_user"],
            invitation_url,
            sample_invitation_url,
        ),
        SimpleFunctionalMailTextPlaceholder(
            "login_email",
            ["exhibitor"],
            exhibitor_login_email,
            "exhibitor@example.com",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "booth_number",
            ["exhibitor"],
            lambda exhibitor: exhibitor.booth_number or str(_("not assigned yet")),
            "A-12",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "access_key",
            ["exhibitor"],
            lambda exhibitor: exhibitor.key or "",
            "a1b2c3d4",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "exhibitor_access_code",
            ["exhibitor"],
            lambda exhibitor: exhibitor.key or "",
            "a1b2c3d4",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "device_tokens",
            ["exhibitor"],
            render_device_tokens,
            sample_device_tokens,
        ),
        SimpleFunctionalMailTextPlaceholder(
            "voucher_list",
            ["exhibitor"],
            render_voucher_list,
            sample_voucher_list,
        ),
        SimpleFunctionalMailTextPlaceholder(
            "my_exhibitions_url",
            ["exhibitor"],
            my_exhibitions_url,
            my_exhibitions_url(),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "order_code",
            ["exhibition_order"],
            lambda exhibition_order: exhibition_order.code,
            "ABC12",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "order_url",
            ["exhibition_order"],
            order_public_url,
            "https://example.com/orga/event/exhibition/packages/order/ABC12/secret/",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "order_invoice_url",
            ["exhibition_order"],
            order_invoice_url,
            "https://example.com/orga/event/exhibition/packages/order/ABC12/secret/invoice/",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "order_products",
            ["exhibition_order"],
            order_product_list,
            _("- Gold sponsorship"),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "order_total",
            ["exhibition_order"],
            lambda exhibition_order: money_filter(exhibition_order.total, exhibition_order.currency),
            "€5,000.00",
        ),
        SimpleFunctionalMailTextPlaceholder(
            "order_contact_name",
            ["exhibition_order"],
            lambda exhibition_order: exhibition_order.name,
            _("Jane Doe"),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "order_organization",
            ["exhibition_order"],
            lambda exhibition_order: exhibition_order.organization_name,
            _("Acme Corp"),
        ),
        SimpleFunctionalMailTextPlaceholder(
            "order_payment_info",
            ["exhibition_order"],
            payment_instructions,
            _("Please transfer the amount to the bank account below."),
        ),
    ]


@receiver(post_delete, sender=ExhibitionProduct, dispatch_uid="exhibition_product_picture_cleanup")
def exhibition_product_picture_cleanup(sender, instance, using, **kwargs):
    from .utils import delete_product_picture

    if instance.picture:
        storage, name = instance.picture.storage, instance.picture.name
        transaction.on_commit(lambda: delete_product_picture(storage, name), using=using, robust=True)


@receiver(post_delete, sender=ExhibitionEmailQueue, dispatch_uid="exhibition_queued_email_attachment_release")
@receiver(post_delete, sender=ExhibitionEmailDraft, dispatch_uid="exhibition_email_draft_attachment_release")
def exhibition_email_attachment_release(sender, instance, **kwargs):
    """Let an uploaded attachment expire once its last draft or queued email is gone."""
    from .mail import release_attachment

    release_attachment(instance.attachment_id)


@receiver(post_delete, sender=ExhibitionQuestionOption, dispatch_uid="exhibition_option_dependency_cleanup")
def exhibition_option_dependency_cleanup(sender, instance, **kwargs):
    """Keep dependency values in step with the answer options they point at."""
    prune_dependency_option(instance)


@receiver(pre_delete, sender=ExhibitionQuestion, dispatch_uid="exhibition_question_dependency_cleanup")
def exhibition_question_dependency_cleanup(sender, instance, **kwargs):
    """Leave no dependency pointing at a field that is going away."""
    clear_dependencies_on(instance)


@receiver(post_delete, sender=ExhibitionOrderQuestionOption, dispatch_uid="exhibition_order_option_dependency_cleanup")
def exhibition_order_option_dependency_cleanup(sender, instance, **kwargs):
    prune_dependency_option(instance)


@receiver(pre_delete, sender=ExhibitionOrderQuestion, dispatch_uid="exhibition_order_question_dependency_cleanup")
def exhibition_order_question_dependency_cleanup(sender, instance, **kwargs):
    clear_dependencies_on(instance)


@receiver(pre_delete, sender=ExhibitorInfo, dispatch_uid="exhibition_exhibitor_voucher_cleanup")
def release_exhibitor_vouchers(sender, instance, **kwargs):
    """Return codes nobody received, delete emailed unredeemed ones, and keep used ones out of the pool."""
    pending = list(pending_voucher_emails(instance).select_for_update().values_list("pk", flat=True))
    ExhibitionEmailQueue.objects.filter(pk__in=pending).delete()
    returnable, deletable, _kept = split_vouchers_for_deletion(instance)
    ExhibitorVoucher.objects.filter(pk__in=[link.pk for link in returnable]).delete()
    for link in deletable:
        link.voucher.delete()


@receiver(pre_delete, sender=ExhibitorInfo, dispatch_uid="exhibition_exhibitor_device_cleanup")
def revoke_exhibitor_devices(sender, instance, **kwargs):
    for link in ExhibitorDevice.objects.filter(exhibitor=instance).select_related("device"):
        device = link.device
        device.revoked = True
        device.save(update_fields=["revoked"])


@receiver(user_menu_items, dispatch_uid="exhibition_user_menu_item")
def exhibition_user_menu_item(sender, request=None, icon_class="", **kwargs):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return ""

    if not ExhibitionRequest.objects.filter(event=sender, user=user).exists():
        return ""

    return format_html(
        '<a href="{}" class="dropdown-item" role="menuitem" tabindex="-1"><i class="fa fa-handshake-o {}"></i> {}</a>',
        reverse(
            "plugins:exhibition:request.user_list",
            kwargs={
                "organizer": sender.organizer.slug,
                "event": sender.slug,
            },
        ),
        icon_class,
        _("Exhibition requests"),
    )


LOG_ENTRY_LABELS = {
    REQUEST_LOG_ACTIONS["approve"]: _("Exhibition request approved."),
    REQUEST_LOG_ACTIONS["confirm"]: _("Exhibition request confirmed."),
    REQUEST_LOG_ACTIONS["unconfirm"]: _("Exhibition request moved back to accepted."),
    REQUEST_LOG_ACTIONS["reject"]: _("Exhibition request rejected."),
    REQUEST_LOG_ACTIONS["withdraw"]: _("Exhibition request withdrawn."),
    REQUEST_LOG_ACTIONS["reopen"]: _("Exhibition request reopened for review."),
    LOG_REQUEST_CHANGED: _("Exhibition request changed."),
    LOG_REQUEST_EMAILED: _("Email to the applicant"),
    LOG_ORGANIZATION_CREATED: _("Organization profile created from an approved request."),
    LOG_ORGANIZATION_REACTIVATED: _("Organization profile reactivated after re-approval."),
    LOG_ORGANIZATION_SYNCED: _("Organization profile updated from the submitter's changes."),
    LOG_ORGANIZATION_PUBLISHED: _("Organization profile published to the public event website."),
    LOG_ORGANIZATION_UNPUBLISHED: _("Organization profile removed from the public event website."),
    LOG_ORGANIZATION_ORDERED: _("Organization profile linked to a paid exhibition order."),
    LOG_ORGANIZATION_ORDER_CANCELLED: _("Organization profile hidden because its exhibition order was cancelled."),
    LOG_ORGANIZATION_ADDED: _("Organization profile created."),
    LOG_ORGANIZATION_CHANGED: _("Organization profile changed."),
    LOG_ORGANIZATION_DELETED: _("Organization profile deleted."),
    LOG_SETTINGS_CHANGED: _("Exhibition settings changed."),
    LOG_CALL_SETTINGS_CHANGED: _("Call for exhibitors settings changed."),
    LOG_CALL_SECRET_REGENERATED: _("Private call link regenerated."),
    LOG_GROUP_ADDED: _("Sponsor group created."),
    LOG_GROUP_CHANGED: _("Sponsor group changed."),
    LOG_GROUP_DELETED: _("Sponsor group deleted."),
    LOG_QUESTION_ADDED: _("Exhibitor form question created."),
    LOG_QUESTION_CHANGED: _("Exhibitor form question changed."),
    LOG_QUESTION_DELETED: _("Exhibitor form question deleted."),
    LOG_EMAIL_SENT: _("Email sent."),
    LOG_EMAIL_SKIPPED: _("Email not sent: the recipient no longer matches the group it was written for."),
    LOG_PRODUCT_ADDED: _("Exhibition product created."),
    LOG_PRODUCT_CHANGED: _("Exhibition product changed."),
    LOG_PRODUCT_DELETED: _("Exhibition product deleted."),
    LOG_PRODUCT_CATEGORY_ADDED: _("Exhibition product category created."),
    LOG_PRODUCT_CATEGORY_CHANGED: _("Exhibition product category changed."),
    LOG_PRODUCT_CATEGORY_DELETED: _("Exhibition product category deleted."),
    LOG_ORDER_PLACED: _("Exhibition order placed."),
    LOG_ORDER_PAID: _("Exhibition order marked as paid."),
    LOG_ORDER_APPROVED: _("Exhibition order approved."),
    LOG_ORDER_DENIED: _("Exhibition order denied."),
    LOG_ORDER_CANCELLED: _("Exhibition order cancelled."),
    LOG_ORDER_EXPIRED: _("Exhibition order expired."),
    LOG_ORDER_PAYMENT_CHANGED: _("Exhibition order payment method changed."),
    LOG_ORDER_STRIPE_RECONCILED: _("Organizer checked the original Stripe checkout."),
    LOG_ORDER_REFUND_CREATED: _("Exhibition order refund created."),
    LOG_ORDER_REFUND_DONE: _("Exhibition order refund marked as done."),
    LOG_ORDER_REFUND_CANCELLED: _("Exhibition order refund cancelled."),
    LOG_ORDER_REFUND_FAILED: _("Exhibition order refund failed at the payment provider."),
    LOG_WAITINGLIST_INVITE: _("Exhibition waiting-list invite sent."),
    LOG_WAITINGLIST_DELETED: _("Exhibition waiting-list entry deleted."),
    LOG_QUOTA_ADDED: _("Exhibition quota created."),
    LOG_QUOTA_CHANGED: _("Exhibition quota changed."),
    LOG_QUOTA_DELETED: _("Exhibition quota deleted."),
    LOG_ORDER_FORM_CHANGED: _("Exhibition order form changed."),
    LOG_ORDER_QUESTION_ADDED: _("Exhibition order form field created."),
    LOG_ORDER_QUESTION_CHANGED: _("Exhibition order form field changed."),
    LOG_ORDER_QUESTION_DELETED: _("Exhibition order form field deleted."),
}


def changed_field_labels(logentry):
    """Render the stored field names of a change entry using their model labels."""
    names = logentry.parsed_data.get("changed") or []
    if not names:
        return ""
    model = type(logentry.content_object) if logentry.content_object else None
    labels = []
    for name in names:
        label = name.replace("_", " ")
        if model is not None:
            try:
                label = str(model._meta.get_field(name).verbose_name)
            except (FieldDoesNotExist, AttributeError):
                pass
        labels.append(label)
    return _("Updated: {fields}.").format(fields=", ".join(labels))


def request_state_label(value):
    """Render a stored state slug with its translated label."""
    try:
        return ExhibitionRequestState(value).label
    except ValueError:
        return value


@receiver(signal=logentry_display, dispatch_uid="exhibition_logentry_display")
def exhibition_logentry_display(sender, logentry, **kwargs):
    if not logentry.action_type.startswith(LOG_PREFIX):
        return

    label = LOG_ENTRY_LABELS.get(logentry.action_type)
    if not label:
        return

    if logentry.action_type in REQUEST_LOG_ACTIONS.values():
        data = logentry.parsed_data
        if data.get("from") and data.get("to"):
            transition = _("State changed from {old} to {new}.").format(
                old=request_state_label(data["from"]),
                new=request_state_label(data["to"]),
            )
            return f"{label} {transition}"

    if logentry.action_type == LOG_REQUEST_EMAILED:
        data = logentry.parsed_data
        if data.get("sent"):
            return _("Email \u201c{subject}\u201d sent to the applicant.").format(subject=data.get("subject", ""))
        if data.get("scheduled"):
            return _("Email \u201c{subject}\u201d to the applicant scheduled.").format(subject=data.get("subject", ""))
        return _("Email \u201c{subject}\u201d to the applicant placed in the outbox.").format(
            subject=data.get("subject", "")
        )

    if logentry.action_type == LOG_ORGANIZATION_ORDERED and logentry.parsed_data.get("created"):
        return _("Organization profile created from paid exhibition order {code}.").format(
            code=logentry.parsed_data.get("exhibition_order", "")
        )
    if logentry.action_type == LOG_ORGANIZATION_ORDER_CANCELLED:
        return _("Organization profile hidden because exhibition order {code} was cancelled.").format(
            code=logentry.parsed_data.get("exhibition_order", "")
        )

    changed = changed_field_labels(logentry)
    if changed:
        return f"{label} {changed}"
    return label


@receiver(signal=logentry_object_link, dispatch_uid="exhibition_logentry_object_link")
def exhibition_logentry_object_link(sender, logentry, **kwargs):
    if not logentry.action_type.startswith(LOG_PREFIX):
        return

    target = logentry.content_object
    a_text = None
    a_map = None

    if isinstance(target, ExhibitionRequest):
        a_text = _("Exhibition request {val}")
        a_map = {
            "href": reverse(
                "plugins:exhibition:request.detail",
                kwargs={"organizer": sender.organizer.slug, "event": sender.slug, "code": target.code},
            ),
            "val": escape(localize_event_text(target.name) or str(target.name)),
        }
    elif isinstance(target, ExhibitorInfo):
        a_text = _("Organization profile {val}")
        a_map = {
            "href": reverse(
                "plugins:exhibition:edit",
                kwargs={"organizer": sender.organizer.slug, "event": sender.slug, "pk": target.pk},
            ),
            "val": escape(localize_event_text(target.name) or str(target.name)),
        }
    elif isinstance(target, ExhibitionQuestion):
        a_text = _("Exhibitor form question {val}")
        a_map = {
            "href": reverse(
                "plugins:exhibition:call.questions.edit",
                kwargs={"organizer": sender.organizer.slug, "event": sender.slug, "pk": target.pk},
            ),
            "val": escape(target.localized_question),
        }
    elif isinstance(target, ExhibitionProduct):
        a_text = _("Exhibition product {val}")
        a_map = {
            "href": reverse(
                "plugins:exhibition:products.edit",
                kwargs={"organizer": sender.organizer.slug, "event": sender.slug, "pk": target.pk},
            ),
            "val": escape(str(target)),
        }
    elif isinstance(target, ExhibitionProductCategory):
        a_text = _("Exhibition product category {val}")
        a_map = {
            "href": reverse(
                "plugins:exhibition:products.categories.edit",
                kwargs={"organizer": sender.organizer.slug, "event": sender.slug, "pk": target.pk},
            ),
            "val": escape(target.backend_name),
        }
    elif isinstance(target, ExhibitionOrderQuestion):
        a_text = _("Exhibition order form field {val}")
        a_map = {
            "href": reverse(
                "plugins:exhibition:products.order_form.fields.edit",
                kwargs={"organizer": sender.organizer.slug, "event": sender.slug, "pk": target.pk},
            ),
            "val": escape(target.localized_question),
        }
    elif isinstance(target, ExhibitionQuota):
        a_text = _("Exhibition quota {val}")
        a_map = {
            "href": reverse(
                "plugins:exhibition:products.quotas.edit",
                kwargs={"organizer": sender.organizer.slug, "event": sender.slug, "pk": target.pk},
            ),
            "val": escape(target.name),
        }
    elif isinstance(target, SponsorGroup):
        return _("Sponsor group {val}").format(val=escape(target.localized_name))
    elif isinstance(target, ExhibitionOrder):
        a_text = _("Exhibition order {val}")
        a_map = {
            "href": reverse(
                "plugins:exhibition:orders.detail",
                kwargs={"organizer": sender.organizer.slug, "event": sender.slug, "code": target.code},
            ),
            "val": escape(target.code),
        }

    if a_text and a_map:
        a_map["val"] = '<a href="{href}">{val}</a>'.format_map(a_map)
        return a_text.format_map(a_map)


@receiver(periodic_task, dispatch_uid="exhibition_expire_overdue_orders")
@scopes_disabled()
def expire_overdue_exhibition_orders(sender, **kwargs):
    from .stripe_payments import reconcile_pending_checkouts

    reconcile_pending_checkouts()
    expire_overdue_orders()


def exhibition_image_backfill_targets(sender, **kwargs):
    return {
        "exhibition_exhibitor_logo": (ExhibitorInfo, "logo", False),
        "exhibition_exhibitor_banner": (ExhibitorInfo, "banner", False),
        "exhibition_request_logo": (ExhibitionRequest, "logo", False),
        "exhibition_request_banner": (ExhibitionRequest, "banner", False),
        "exhibition_layout_image": (ExhibitorSettings, "layout_image", False),
        # Answers can also be PDFs or documents, so only raster images are converted.
        "exhibition_answer": (ExhibitionAnswer, "file", False, True),
    }


register_image_backfill_targets = getattr(core_signals, "register_image_backfill_targets", None)
if register_image_backfill_targets is not None:
    register_image_backfill_targets.connect(
        exhibition_image_backfill_targets, dispatch_uid="exhibition_image_backfill_targets"
    )


def is_admin_page(request):
    match = getattr(request, "resolver_match", None)
    if match is None:
        return False
    return "eventyay_admin" in match.namespaces or (match.url_name or "").startswith("admin.")


@receiver(nav_global, dispatch_uid="exhibition_nav_global")
def exhibition_nav_global(sender, request=None, **kwargs):
    """My exhibitions in the personal dashboard, next to My orders and My sessions."""
    if request is None or is_admin_page(request) or not user_has_exhibitions(request.user):
        return []
    url_name = getattr(request.resolver_match, "url_name", "") or ""
    return [
        {
            "label": _("My exhibitions"),
            "url": reverse("plugins:exhibition:my_exhibitions"),
            "active": url_name.startswith("my_exhibitions"),
            "icon": "building-o",
        }
    ]


@receiver(user_dashboard_links, dispatch_uid="exhibition_user_dashboard_link")
def exhibition_user_dashboard_link(sender, **kwargs):
    """My exhibitions in the account dropdown of the dashboard header."""
    if not user_has_exhibitions(sender.user):
        return ""
    return format_html(
        '<a class="dropdown-item" href="{}"><i class="fa fa-building-o"></i> {}</a>',
        reverse("plugins:exhibition:my_exhibitions"),
        _("My exhibitions"),
    )


@receiver(nav_global, dispatch_uid="exhibition_orders_nav_global")
def exhibition_orders_nav_global(sender, request=None, **kwargs):
    if request is None or is_admin_page(request):
        return []
    match = getattr(request, "resolver_match", None)
    if not match:
        return []
    url_name = match.url_name or ""
    if not (
        set(match.namespaces) & {"common", "eventyay_common"}
        or url_name.startswith("my_exhibitions")
        or url_name == "my_exhibition_purchases"
    ):
        return []
    if not user_has_exhibition_orders(request.user):
        return []
    return [
        {
            "label": _("My exhibition orders"),
            "url": reverse("plugins:exhibition:my_exhibition_purchases"),
            "active": url_name == "my_exhibition_purchases",
            "icon": "shopping-bag",
        }
    ]


@receiver(user_dashboard_links, dispatch_uid="exhibition_orders_user_dashboard_link")
def exhibition_orders_user_dashboard_link(sender, **kwargs):
    if not user_has_exhibition_orders(sender.user):
        return ""
    return format_html(
        '<a class="dropdown-item" href="{}"><i class="fa fa-shopping-bag"></i> {}</a>',
        reverse("plugins:exhibition:my_exhibition_purchases"),
        _("My exhibition orders"),
    )


@receiver(user_menu_items, dispatch_uid="exhibition_orders_user_menu_item")
def exhibition_orders_user_menu_item(sender, request=None, icon_class="", **kwargs):
    if not user_has_exhibition_orders(getattr(request, "user", None), event=sender):
        return ""
    return format_html(
        '<a href="{}?event={}" class="dropdown-item" role="menuitem" tabindex="-1">'
        '<i class="fa fa-shopping-bag {}"></i> {}</a>',
        reverse("plugins:exhibition:my_exhibition_purchases"),
        sender.pk,
        icon_class,
        _("My exhibition orders"),
    )


@receiver(register_ticketing_anonymizers, dispatch_uid="exhibition_anonymizer_leads")
def register_lead_anonymizer(sender, **kwargs):
    return LeadAttendeeAnonymizer
