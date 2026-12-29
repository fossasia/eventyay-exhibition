import uuid

from django import forms
from django.utils.translation import gettext_lazy as _
from eventyay.helpers.money import change_decimal_field

from .models import ExhibitionRefundMethod
from .stripe_refunds import stripe_refund_available


class ExhibitionRefundForm(forms.Form):
    mode = forms.ChoiceField(
        choices=(("full", _("Refund full remaining paid amount")), ("partial", _("Refund only"))),
        widget=forms.RadioSelect,
        initial="full",
        label=_("How much do you want to refund?"),
    )
    partial_amount = forms.DecimalField(label=_("Amount"), max_digits=13, decimal_places=2, required=False)
    action = forms.ChoiceField(
        label=_("What should happen to the order?"),
        choices=(
            ("keep", _("Keep the order and its reserved products.")),
            ("cancel", _("Cancel the order irrevocably.")),
        ),
        widget=forms.RadioSelect,
        initial="keep",
    )
    method = forms.ChoiceField(label=_("Choose how to refund"), widget=forms.RadioSelect)
    comment = forms.CharField(
        label=_("Refund reason"),
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
        max_length=1024,
        help_text=_("An internal note about why the refund was issued."),
    )
    request_id = forms.UUIDField(widget=forms.HiddenInput)
    expected_available = forms.DecimalField(max_digits=13, decimal_places=2, widget=forms.HiddenInput)

    def __init__(self, *args, order, available, cancel=False, **kwargs):
        kwargs.setdefault("initial", {})
        kwargs["initial"].setdefault("request_id", uuid.uuid4())
        kwargs["initial"].setdefault("expected_available", available)
        kwargs["initial"].setdefault("partial_amount", available)
        kwargs["initial"].setdefault("action", "cancel" if cancel else "keep")
        super().__init__(*args, **kwargs)
        change_decimal_field(self.fields["partial_amount"], order.currency)
        choices = [(ExhibitionRefundMethod.MANUAL, ExhibitionRefundMethod.MANUAL.label)]
        if stripe_refund_available(order):
            choices.insert(0, (ExhibitionRefundMethod.STRIPE, ExhibitionRefundMethod.STRIPE.label))
        self.fields["method"].choices = choices
        self.initial.setdefault("method", choices[0][0])

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("mode") == "partial" and not cleaned.get("partial_amount"):
            self.add_error("partial_amount", _("Enter a positive refund amount."))
        return cleaned


class ExhibitionRefundDoneForm(forms.Form):
    reference = forms.CharField(
        label=_("Refund reference"),
        help_text=_("An optional external transfer reference. Do not enter account or card details."),
        max_length=255,
        required=False,
    )
    confirmed = forms.BooleanField(
        label=_("I confirm that the money has already been returned to the buyer."),
    )
