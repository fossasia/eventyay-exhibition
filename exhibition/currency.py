from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from eventyay.base.decimal import round_decimal
from eventyay.control.forms.event import apply_searchable_select_attrs

from .models import ExhibitionCurrency, ExhibitionProduct, ExhibitionProductVariation


class ExhibitionCurrencyForm(forms.ModelForm):
    """Independent Exhibition currency, with the same searchable selector as Tickets."""

    class Meta:
        model = ExhibitionCurrency
        fields = ("currency",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        apply_searchable_select_attrs(self.fields["currency"])
        self.fields["currency"].help_text = _(
            "Currency for exhibition prices and new orders. Existing orders keep their own currency. "
            "Changing currency does not convert existing product prices; review your prices before selling."
        )

    def clean_currency(self):
        currency = self.cleaned_data["currency"]
        if currency == self.instance.currency:
            return currency
        # Do not silently round a configured product when switching to a
        # currency with fewer decimal places (e.g. USD -> JPY).
        event = self.instance.event
        prices = ExhibitionProduct.objects.filter(event=event).values_list(
            "price", "original_price", "free_price_min", "free_price_max"
        )
        variation_prices = ExhibitionProductVariation.objects.filter(product__event=event).values_list(
            "price", "original_price"
        )
        for rows in (prices, variation_prices):
            for row in rows.iterator():
                if any(value is not None and value != round_decimal(value, currency) for value in row):
                    raise ValidationError(
                        _("Adjust exhibition product and variation prices to the new currency's precision first.")
                    )
        return currency
