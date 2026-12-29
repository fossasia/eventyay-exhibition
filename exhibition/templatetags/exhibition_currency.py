from django import template

from exhibition.models import get_exhibition_currency

register = template.Library()


@register.simple_tag
def exhibition_currency_for(event):
    return get_exhibition_currency(event)
