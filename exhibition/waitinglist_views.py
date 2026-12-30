"""Public join and organizer management for exhibition waiting lists."""

from decimal import Decimal

from django.contrib import messages
from django.db.models import Max, Min, Sum
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.generic import FormView, ListView, TemplateView, View
from eventyay.base.i18n import get_language_without_region
from eventyay.control.permissions import EventPermissionRequiredMixin
from eventyay.presale.views import EventViewMixin

from .forms import ExhibitionWaitingListForm, ExhibitionWaitingListSettingsForm
from .mail import send_waiting_list_joined
from .models import (
    LOG_WAITINGLIST_DELETED,
    ExhibitionProduct,
    ExhibitionWaitingListEntry,
    ExhibitionWaitingListException,
    exhibition_general_settings,
    waiting_list_sales_open,
)
from .views import ClampedPaginationMixin, list_return_url
from .waitinglist import (
    assign_automatically,
    waiting_list_enabled,
    waiting_list_settings,
)


def packages_url(event):
    return (
        reverse(
            "plugins:exhibition:public_call",
            kwargs={"organizer": event.organizer.slug, "event": event.slug},
        )
        + "#exhibition-packages"
    )


class ExhibitionWaitingListJoinView(EventViewMixin, FormView):
    template_name = "exhibitors/waitinglist_join.html"
    form_class = ExhibitionWaitingListForm

    @cached_property
    def product(self):
        try:
            return self.request.event.exhibition_products.get(pk=self.request.GET.get("product"))
        except (ExhibitionProduct.DoesNotExist, ValueError, TypeError):
            return None

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        kwargs["instance"] = ExhibitionWaitingListEntry(
            event=self.request.event,
            product=self.product,
            locale=get_language_without_region(),
        )
        return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["product"] = self.product
        ctx["event"] = self.request.event
        return ctx

    def dispatch(self, request, *args, **kwargs):
        self.request = request
        if not exhibition_general_settings(request.event).web_sales_open:
            messages.error(request, _("Exhibition products are not currently on sale."))
            return redirect(packages_url(request.event))
        if not waiting_list_enabled(request.event):
            messages.error(request, _("Waiting lists are disabled for this event."))
            return redirect(packages_url(request.event))
        if not self.product:
            messages.error(request, _("We could not identify the product you selected."))
            return redirect(packages_url(request.event))
        if not self.product.allow_waitinglist:
            messages.error(request, _("The waiting list is disabled for this product."))
            return redirect(packages_url(request.event))
        if not self.product.is_available():
            messages.error(request, _("This product is not currently on sale."))
            return redirect(packages_url(request.event))
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        remaining = self.product.remaining_capacity(count_waitinglist=True)
        if self.product.can_cover_smallest_order(remaining):
            messages.error(
                self.request,
                _("You cannot add yourself to the waiting list as this product is currently available."),
            )
            return redirect(packages_url(self.request.event))
        entry = form.save()
        send_waiting_list_joined(entry)
        messages.success(
            self.request,
            _(
                "We've added you to the waiting list. You will receive an email as soon as a "
                "package becomes available again."
            ),
        )
        return redirect(packages_url(self.request.event))


class ExhibitionWaitingListMixin(EventPermissionRequiredMixin):
    permission = "can_view_orders"

    def get_event(self):
        return self.request.event


class ExhibitionWaitingListIndexView(ExhibitionWaitingListMixin, ClampedPaginationMixin, ListView):
    template_name = "exhibitors/waitinglist.html"
    context_object_name = "entries"
    paginate_by = 50
    permission = "can_change_event_settings"

    def get_queryset(self):
        qs = (
            ExhibitionWaitingListEntry.objects.filter(event=self.request.event)
            .select_related("product", "redeemed_order")
            .order_by("-priority", "created")
        )
        status = self.request.GET.get("status", "")
        if status == "w":
            qs = qs.filter(invite_code__isnull=True, invite_redeemed_at__isnull=True)
        elif status == "s":
            qs = qs.filter(invite_code__isnull=False, invite_redeemed_at__isnull=True)
        elif status == "r":
            qs = qs.filter(invite_redeemed_at__isnull=False)
        product = self.request.GET.get("product")
        if product:
            qs = qs.filter(product_id=product)
        return qs

    def get_sales_estimate(self):
        total = ExhibitionWaitingListEntry.objects.filter(
            event=self.request.event,
            invite_code__isnull=True,
            invite_redeemed_at__isnull=True,
        ).aggregate(s=Sum("product__price"))["s"]
        return total or Decimal("0.00")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        status = self.request.GET.get("status", "")
        selected_product = self.request.GET.get("product", "")
        ctx["status"] = status
        ctx["selected_product"] = selected_product
        ctx["filtered"] = bool(status in ("w", "s", "r") or selected_product)
        ctx["wl_settings"] = waiting_list_settings(self.request.event)
        ctx["settings_form"] = ExhibitionWaitingListSettingsForm(instance=ctx["wl_settings"])
        ctx["products"] = ExhibitionProduct.objects.filter(event=self.request.event).order_by("position", "id")
        ctx["estimate"] = self.get_sales_estimate()
        sales_open = waiting_list_sales_open(self.request.event)
        for entry in ctx["entries"]:
            remaining = entry.product.remaining_capacity(count_waitinglist=False)
            entry.availability = (
                sales_open
                and entry.product.is_available()
                and not entry.product.has_variations
                and entry.product.can_cover_smallest_order(remaining)
            )
        return ctx

    def _redirect_back(self, request):
        nxt = request.GET.get("next")
        if not nxt or not url_has_allowed_host_and_scheme(
            nxt,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            nxt = request.path
        return redirect(nxt)

    def post(self, request, *args, **kwargs):
        if not request.user.has_event_permission(
            request.event.organizer, request.event, "can_change_event_settings", request=request
        ):
            messages.error(request, _("You do not have permission to change these settings."))
            return redirect(request.path)

        action = request.POST.get("action")
        if action == "settings":
            form = ExhibitionWaitingListSettingsForm(
                request.POST,
                instance=waiting_list_settings(request.event),
            )
            if form.is_valid():
                form.save()
                messages.success(request, _("Waiting list settings saved."))
            else:
                messages.error(request, _("Please correct the errors below."))
                self.object_list = self.get_queryset()
                ctx = self.get_context_data()
                ctx["settings_form"] = form
                return self.render_to_response(ctx)
            return redirect(request.path)

        if action == "auto":
            sent = assign_automatically(request.event, user=request.user, force=True)
            messages.success(
                request,
                _("Sent {count} waiting-list invite(s).").format(count=sent),
            )
            return redirect(request.path)

        if "send" in request.POST:
            entry = get_object_or_404(ExhibitionWaitingListEntry, event=request.event, pk=request.POST.get("send"))
            try:
                entry.send_invite(user=request.user)
                messages.success(request, _("An invite has been sent to {email}.").format(email=entry.email))
            except ExhibitionWaitingListException as exc:
                messages.error(request, str(exc))
            return self._redirect_back(request)

        if "move_top" in request.POST:
            entry = get_object_or_404(ExhibitionWaitingListEntry, event=request.event, pk=request.POST.get("move_top"))
            max_prio = (
                ExhibitionWaitingListEntry.objects.filter(event=request.event).aggregate(m=Max("priority"))["m"] or 0
            )
            entry.priority = max_prio + 1
            entry.save(update_fields=["priority"])
            messages.success(request, _("The entry has been moved to the top of the list."))
            return self._redirect_back(request)

        if "move_end" in request.POST:
            entry = get_object_or_404(ExhibitionWaitingListEntry, event=request.event, pk=request.POST.get("move_end"))
            min_prio = (
                ExhibitionWaitingListEntry.objects.filter(event=request.event).aggregate(m=Min("priority"))["m"] or 0
            )
            entry.priority = min_prio - 1
            entry.save(update_fields=["priority"])
            messages.success(request, _("The entry has been moved to the end of the list."))
            return self._redirect_back(request)

        return self._redirect_back(request)


class ExhibitionWaitingListDeleteView(ExhibitionWaitingListMixin, TemplateView):
    template_name = "exhibitors/waitinglist_delete.html"
    permission = "can_change_event_settings"

    @cached_property
    def entry(self):
        return get_object_or_404(
            ExhibitionWaitingListEntry,
            event=self.request.event,
            pk=self.kwargs["pk"],
            invite_code__isnull=True,
            invite_redeemed_at__isnull=True,
        )

    def get_success_url(self):
        return list_return_url(
            self.request,
            reverse(
                "plugins:exhibition:products.waitinglist",
                kwargs={"organizer": self.request.event.organizer.slug, "event": self.request.event.slug},
            ),
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["entry"] = self.entry
        return ctx

    def post(self, request, *args, **kwargs):
        entry = self.entry
        entry.log_action(LOG_WAITINGLIST_DELETED, user=request.user)
        entry.delete()
        messages.success(request, _("The waiting list entry has been deleted."))
        return redirect(self.get_success_url())


class ExhibitionWaitingListAutoAssignView(ExhibitionWaitingListMixin, View):
    permission = "can_change_event_settings"

    def post(self, request, *args, **kwargs):
        sent = assign_automatically(request.event, user=request.user)
        messages.success(request, _("Sent {count} waiting-list invite(s).").format(count=sent))
        return redirect(
            reverse(
                "plugins:exhibition:products.waitinglist",
                kwargs={"organizer": request.event.organizer.slug, "event": request.event.slug},
            )
        )
