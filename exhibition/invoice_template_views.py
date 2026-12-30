"""Organizer template management and immutable custom invoice issuance."""

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import FormView, ListView, TemplateView
from eventyay.base.models import Event
from eventyay.control.permissions import EventPermissionRequiredMixin

from .invoice import (
    invoice_is_eligible,
    invoice_settings_config,
    issue_order_invoice,
    render_invoice_template_preview,
    render_order_invoice_pdf,
)
from .invoice_designs import DEFAULT_INVOICE_DESIGN, INVOICE_DESIGNS, invoice_design
from .invoice_template_forms import InvoiceTemplateForm, OrderCustomInvoiceForm
from .models import ExhibitionInvoice, ExhibitionInvoiceTemplate, ExhibitionOrderError
from .views import ExhibitionOrderActionMixin, event_kwargs


def _presentation_initial(event, template=None):
    config = invoice_settings_config(event)
    # Ensure a missing configured name defaults to the organizer name for the form.
    config["issuer_name"] = config.get("issuer_name") or str(event.organizer.name)
    if template:
        config.update(template.configuration)
    config["design"] = invoice_design(config.get("design"))
    return config


def _pdf(content, filename):
    response = HttpResponse(content, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    return response


class InvoiceTemplateMixin(EventPermissionRequiredMixin):
    permission = "can_change_event_settings"

    def get_queryset(self):
        return ExhibitionInvoiceTemplate.objects.filter(event=self.request.event)

    def get_success_url(self):
        return reverse("plugins:exhibition:settings.invoice_templates", kwargs=event_kwargs(self.request.event))


class InvoiceTemplateListView(InvoiceTemplateMixin, ListView):
    template_name = "exhibitors/invoice_templates.html"
    context_object_name = "templates"

    def get_context_data(self, **kwargs):
        return dict(super().get_context_data(**kwargs), invoice_designs=INVOICE_DESIGNS)


class InvoiceTemplateFormView(InvoiceTemplateMixin, FormView):
    form_class = InvoiceTemplateForm
    template_name = "exhibitors/invoice_template_form.html"

    @cached_property
    def object(self):
        if "pk" in self.kwargs:
            return get_object_or_404(self.get_queryset(), pk=self.kwargs["pk"])
        return None

    def get_initial(self):
        initial = _presentation_initial(self.request.event, self.object)
        if self.object:
            initial.update(name=self.object.name, is_default=self.object.is_default)
        else:
            design = self.request.GET.get("design", DEFAULT_INVOICE_DESIGN)
            if design not in INVOICE_DESIGNS:
                raise Http404()
            initial.update(design=design, name=INVOICE_DESIGNS[design]["name"])
        return initial

    def get(self, request, *args, **kwargs):
        if not self.object and request.GET.get("preview") == "1":
            design = request.GET.get("design", DEFAULT_INVOICE_DESIGN)
            if design not in INVOICE_DESIGNS:
                raise Http404()
            return _template_preview(request.event, {"design": design})
        return super().get(request, *args, **kwargs)

    def get_form_kwargs(self):
        return dict(super().get_form_kwargs(), event=self.request.event, instance=self.object)

    def get_context_data(self, **kwargs):
        return dict(super().get_context_data(**kwargs), object=self.object)

    def form_valid(self, form):
        if self.request.POST.get("action") == "preview":
            return _template_preview(self.request.event, form.configuration)
        try:
            with transaction.atomic():
                # Serialize concurrent default-template updates (including first creation).
                Event.objects.select_for_update().get(pk=self.request.event.pk)
                instance = self.object
                if instance:
                    instance = get_object_or_404(self.get_queryset().select_for_update(), pk=instance.pk)
                else:
                    instance = ExhibitionInvoiceTemplate(event=self.request.event)
                if form.cleaned_data["is_default"]:
                    self.get_queryset().exclude(pk=instance.pk).update(is_default=False)
                instance.name = form.cleaned_data["name"]
                instance.is_default = form.cleaned_data["is_default"]
                instance.configuration = form.configuration
                instance.save()
                self.request.event.log_action(
                    "eventyay.plugins.exhibition.invoice.template_saved",
                    data={"template": instance.pk, "default": instance.is_default},
                    user=self.request.user,
                )
        except IntegrityError:
            form.add_error("name", _("A template with this name already exists."))
            return self.form_invalid(form)
        messages.success(self.request, _("Invoice template saved."))
        return redirect(self.get_success_url())


class InvoiceTemplateDeleteView(InvoiceTemplateMixin, TemplateView):
    template_name = "exhibitors/invoice_template_delete.html"

    @cached_property
    def object(self):
        return get_object_or_404(self.get_queryset(), pk=self.kwargs["pk"])

    def get_context_data(self, **kwargs):
        return dict(super().get_context_data(**kwargs), object=self.object)

    def post(self, request, *args, **kwargs):
        with transaction.atomic():
            Event.objects.select_for_update().get(pk=request.event.pk)
            template = get_object_or_404(self.get_queryset().select_for_update(), pk=self.kwargs["pk"])
            template_pk = template.pk
            template.delete()
            request.event.log_action(
                "eventyay.plugins.exhibition.invoice.template_deleted",
                data={"template": template_pk},
                user=request.user,
            )
        messages.success(request, _("Invoice template deleted."))
        return redirect(self.get_success_url())


class InvoiceTemplatePreviewView(InvoiceTemplateMixin, View):
    def get(self, request, *args, **kwargs):
        template = get_object_or_404(self.get_queryset(), pk=self.kwargs["pk"])
        return _template_preview(request.event, template.configuration)


class OrderCustomInvoiceView(ExhibitionOrderActionMixin, FormView):
    form_class = OrderCustomInvoiceForm
    template_name = "exhibitors/order_custom_invoice.html"

    def dispatch(self, request, *args, **kwargs):
        if not invoice_is_eligible(self.order, invoice_settings_config(request.event), force=True):
            messages.error(request, _("This Exhibition order is not eligible for invoice issuance."))
            return redirect(self.get_order_url())
        if ExhibitionInvoice.objects.filter(order=self.order).exists():
            messages.info(request, _("This order already has an issued invoice. Download the existing document."))
            return redirect(self.get_order_url())
        return super().dispatch(request, *args, **kwargs)

    def get_templates(self):
        return ExhibitionInvoiceTemplate.objects.filter(event=self.request.event)

    @cached_property
    def selected_template(self):
        template_id = self.request.GET.get("template")
        if template_id == "settings":
            return None
        if template_id:
            if not template_id.isascii() or not template_id.isdecimal() or len(template_id) > 18:
                raise Http404()
            return get_object_or_404(self.get_templates(), pk=int(template_id))
        return self.get_templates().filter(is_default=True).first()

    def get_initial(self):
        initial = _presentation_initial(self.request.event, self.selected_template)
        initial["template"] = self.selected_template
        return initial

    def get_form_kwargs(self):
        return dict(super().get_form_kwargs(), event=self.request.event)

    def get_context_data(self, **kwargs):
        return dict(
            super().get_context_data(**kwargs),
            order=self.order,
            templates=self.get_templates(),
            selected_template=self.selected_template,
        )

    def form_valid(self, form):
        config = invoice_settings_config(self.request.event)
        config.update(form.configuration)
        if self.request.POST.get("action") == "preview":
            return _pdf(
                render_order_invoice_pdf(self.order, config=config, number=str(_("PREVIEW – not an invoice"))),
                "invoice-preview.pdf",
            )
        if self.request.POST.get("action") != "issue":
            form.add_error(None, _("Choose whether to preview or issue the invoice."))
            return self.form_invalid(form)
        with transaction.atomic():
            # Check again beneath the order lock because a buyer might download
            # (and issue) an automatic invoice after this form was opened.
            order = type(self.order).objects.select_for_update().get(pk=self.order.pk)
            if (
                not invoice_is_eligible(order, invoice_settings_config(order.event), force=True)
                or ExhibitionInvoice.objects.filter(order=order).exists()
            ):
                messages.error(self.request, _("This order is no longer eligible for a new invoice."))
                return redirect(self.get_order_url())
            try:
                invoice = issue_order_invoice(
                    order, overrides=form.configuration, force=True, reject_existing=True, user=self.request.user
                )
            except ExhibitionOrderError as exc:
                form.add_error(None, str(exc))
                return self.form_invalid(form)
            if not invoice:
                form.add_error(None, _("The order is not eligible for invoice issuance."))
                return self.form_invalid(form)
            order.log_action(
                "eventyay.plugins.exhibition.invoice.custom_issued",
                data={
                    "invoice": invoice.number,
                    "template": form.cleaned_data["template"].pk if form.cleaned_data["template"] else None,
                },
                user=self.request.user,
            )
        messages.success(self.request, _("The custom invoice was issued. Download it from the order page."))
        return redirect(self.get_order_url())


def _template_preview(event, overrides):
    # The default preview must never disclose a real order's buyer details.
    config = invoice_settings_config(event)
    config.update(overrides)
    return _pdf(render_invoice_template_preview(event, config=config), "invoice-template-preview.pdf")
