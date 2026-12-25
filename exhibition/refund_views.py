from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views.generic import FormView, TemplateView

from .models import ExhibitionRefundMethod, ExhibitionRefundState
from .refund_forms import ExhibitionRefundDoneForm, ExhibitionRefundForm
from .refunds import (
    ExhibitionRefundError,
    cancel_pending_refund,
    complete_external_refund,
    refund_summary,
    start_refund,
)
from .stripe_refunds import check_stripe_refund
from .views import ExhibitionOrderActionMixin


class ExhibitionOrderRefundView(ExhibitionOrderActionMixin, FormView):
    """Start a full or partial manually settled refund, independently of Ticket refund settings."""

    template_name = "exhibitors/refund_start.html"
    form_class = ExhibitionRefundForm

    @cached_property
    def summary(self):
        return refund_summary(self.order)

    def get(self, request, *args, **kwargs):
        if not self.summary["available"]:
            messages.error(request, _("There is no refundable payment remaining on this order."))
            return redirect(self.get_order_url())
        return super().get(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs.update(
            order=self.order, available=self.summary["available"], cancel=self.request.GET.get("cancel") == "1"
        )
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(order=self.order, refund_summary=self.summary)
        return context

    def form_valid(self, form):
        cleaned = form.cleaned_data
        try:
            refund = start_refund(
                self.order,
                request_id=cleaned["request_id"],
                mode=cleaned["mode"],
                amount=cleaned.get("partial_amount"),
                expected_available=cleaned["expected_available"],
                method=cleaned["method"],
                cancel_order=cleaned["action"] == "cancel",
                comment=cleaned["comment"],
                user=self.request.user,
            )
        except ExhibitionRefundError as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        if refund.method == ExhibitionRefundMethod.STRIPE:
            _check_provider(self.request, refund)
        else:
            messages.success(
                self.request,
                _("The manual refund has been recorded. Mark it as done once the money has been returned."),
            )
        return redirect(self.get_order_url())


class ExhibitionRefundActionMixin(ExhibitionOrderActionMixin):
    @cached_property
    def refund(self):
        return get_object_or_404(self.order.refunds.all(), pk=self.kwargs["refund"])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(order=self.order, refund=self.refund)
        return context

    def get(self, request, *args, **kwargs):
        if not self.refund.can_be_processed:
            messages.error(request, _("This refund is no longer pending."))
            return redirect(self.get_order_url())
        return super().get(request, *args, **kwargs)


class ExhibitionRefundDoneView(ExhibitionRefundActionMixin, FormView):
    template_name = "exhibitors/refund_done.html"
    form_class = ExhibitionRefundDoneForm

    def form_valid(self, form):
        try:
            complete_external_refund(
                self.refund,
                confirmed=form.cleaned_data["confirmed"],
                reference=form.cleaned_data["reference"],
                user=self.request.user,
            )
        except ExhibitionRefundError as exc:
            messages.error(self.request, str(exc))
        else:
            messages.success(self.request, _("The refund has been marked as done."))
        return redirect(self.get_order_url())


class ExhibitionRefundCancelView(ExhibitionRefundActionMixin, TemplateView):
    template_name = "exhibitors/refund_cancel.html"

    def post(self, request, *args, **kwargs):
        try:
            cancel_pending_refund(self.refund, user=request.user)
        except ExhibitionRefundError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, _("The pending refund has been cancelled."))
        return redirect(self.get_order_url())


def _check_provider(request, refund):
    try:
        refund = check_stripe_refund(refund, user=request.user)
    except ExhibitionRefundError as exc:
        messages.error(request, str(exc))
    else:
        if refund.state == ExhibitionRefundState.DONE:
            messages.success(request, _("Stripe confirmed the refund."))
        elif refund.state == ExhibitionRefundState.FAILED:
            messages.error(request, _("Stripe reported that the refund failed."))
        else:
            messages.info(request, _("Stripe has not completed the refund yet. Check its status again."))


class ExhibitionRefundCheckView(ExhibitionRefundActionMixin, TemplateView):
    template_name = "exhibitors/refund_check.html"

    def get(self, request, *args, **kwargs):
        if not self.refund.can_check_provider:
            return redirect(self.get_order_url())
        return self.render_to_response(self.get_context_data())

    def post(self, request, *args, **kwargs):
        if self.refund.can_check_provider:
            _check_provider(request, self.refund)
        return redirect(self.get_order_url())
