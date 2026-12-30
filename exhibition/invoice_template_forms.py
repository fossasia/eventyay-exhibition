"""Event-scoped reusable invoice presentation and safe per-invoice overrides."""

from django import forms
from django.utils.translation import gettext_lazy as _

from .invoice_designs import DEFAULT_INVOICE_DESIGN, INVOICE_DESIGNS
from .invoice_fields import InvoiceOptionalFieldsField
from .models import ExhibitionInvoiceTemplate

PRESENTATION_FIELDS = (
    "design",
    "optional_fields",
    "issuer_name",
    "issuer_address",
    "issuer_vat_id",
    "issuer_tax_id",
    "heading",
    "introductory_text",
    "additional_text",
    "footer_text",
    "show_payments",
)


class PresentationForm(forms.Form):
    # These fields only control presentation. Never accept financial fields,
    # invoice numbers, recipient identity or payment references from POST data.
    design = forms.ChoiceField(
        label=_("Invoice design"),
        choices=[(value, theme["name"]) for value, theme in INVOICE_DESIGNS.items()],
        required=False,
        initial=DEFAULT_INVOICE_DESIGN,
        widget=forms.RadioSelect,
    )
    issuer_name = forms.CharField(label=_("Issuer name"), max_length=255)
    issuer_address = forms.CharField(
        label=_("Issuer address"), max_length=1000, widget=forms.Textarea(attrs={"rows": 3})
    )
    issuer_vat_id = forms.CharField(label=_("Issuer VAT ID"), max_length=255, required=False)
    issuer_tax_id = forms.CharField(label=_("Issuer tax ID"), max_length=255, required=False)
    heading = forms.CharField(
        label=_("Heading"), max_length=120, required=False, help_text=_("Leave empty to display Invoice.")
    )
    introductory_text = forms.CharField(
        label=_("Introductory text"), max_length=2000, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    additional_text = forms.CharField(
        label=_("Additional text"), max_length=2000, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    footer_text = forms.CharField(
        label=_("Footer text"), max_length=2000, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )
    show_payments = forms.BooleanField(label=_("Show payment information"), required=False)

    @property
    def presentation_fields(self):
        return [self[name] for name in PRESENTATION_FIELDS if name not in ("design", "optional_fields")]

    def clean_design(self):
        return self.cleaned_data["design"] or DEFAULT_INVOICE_DESIGN

    @property
    def configuration(self):
        return {name: self.cleaned_data[name] for name in PRESENTATION_FIELDS}


class InvoiceTemplateForm(PresentationForm):
    name = forms.CharField(label=_("Template name"), max_length=190)
    is_default = forms.BooleanField(label=_("Default template"), required=False)

    def __init__(self, *args, event, instance=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.event = event
        self.instance = instance
        self.fields["optional_fields"] = InvoiceOptionalFieldsField(event=event)

    def clean_name(self):
        name = self.cleaned_data["name"]
        existing = ExhibitionInvoiceTemplate.objects.filter(event=self.event, name=name)
        if self.instance:
            existing = existing.exclude(pk=self.instance.pk)
        if existing.exists():
            raise forms.ValidationError(_("A template with this name already exists."))
        return name


class OrderCustomInvoiceForm(PresentationForm):
    template = forms.ModelChoiceField(
        queryset=ExhibitionInvoiceTemplate.objects.none(), required=False, widget=forms.HiddenInput()
    )

    def __init__(self, *args, event, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["template"].queryset = ExhibitionInvoiceTemplate.objects.filter(event=event)
        self.fields["optional_fields"] = InvoiceOptionalFieldsField(event=event)
