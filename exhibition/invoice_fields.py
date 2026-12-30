"""Explicitly permitted supplemental fields for Exhibition invoice PDFs.

The registry never controls the required invoice content and never derives an
attribute from a submitted key. Custom IDs are resolved against the current
event's active, supported order-question definitions and the current order's
answers. The resulting values are plain text; PDF rendering must escape them.
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django import forms
from django.utils.dateparse import parse_date, parse_datetime, parse_time
from django.utils.formats import date_format, time_format
from django.utils.timezone import is_aware, localtime
from django.utils.translation import gettext_lazy as _
from django_countries import Countries
from eventyay.common.utils.language import localize_event_text

from .models import (
    QUESTION_OPTION_VARIANTS,
    ExhibitionOrderAnswer,
    ExhibitionOrderQuestion,
    ExhibitionQuestionVariant,
)


@dataclass(frozen=True)
class OptionalInvoiceField:
    key: str
    label: object
    example: object
    default: bool = False
    question_id: int | None = None


MAX_OPTIONAL_FIELD_LENGTH = 2000

EVENT_FIELDS = (
    OptionalInvoiceField("event.name", _("Event name"), _("Example Exhibition"), default=True),
    OptionalInvoiceField("event.dates", _("Event dates"), "2027-04-10 — 2027-04-12", default=True),
    OptionalInvoiceField("event.location", _("Event venue"), _("Example Convention Center")),
)
ORDER_FIELDS = (
    OptionalInvoiceField("order.status", _("Order status"), _("Paid")),
    OptionalInvoiceField("order.quantity", _("Number of purchased products"), "3"),
    OptionalInvoiceField("order.booth_count", _("Number of exhibition booths"), "2"),
)

SAFE_QUESTION_VARIANTS = (
    frozenset(
        {
            ExhibitionQuestionVariant.STRING,
            ExhibitionQuestionVariant.TEXT,
            ExhibitionQuestionVariant.NUMBER,
            ExhibitionQuestionVariant.BOOLEAN,
            ExhibitionQuestionVariant.DATE,
            ExhibitionQuestionVariant.TIME,
            ExhibitionQuestionVariant.DATETIME,
            ExhibitionQuestionVariant.COUNTRY,
        }
    )
    | QUESTION_OPTION_VARIANTS
)

# An extra conservative safeguard for labels that explicitly describe credentials
# or confidential identifiers, including other translations of a question.
# As arbitrary text can still contain confidential data, the UI also reminds the
# organizer that selected answers will be printed on the buyer's invoice.
_SENSITIVE_LABEL = re.compile(
    r"\b(?:passwords?|passphrases?|credentials?|secrets?|tokens?|otp|pin|cvv|cvc|ssn|"
    r"api[\s_-]*key|private[\s_-]*key|access[\s_-]*key|card[\s_-]*number|"
    r"security[\s_-]*code|social[\s_-]*security)\b",
    re.IGNORECASE,
)
_UNSAFE_VALUE = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]*://|\bwww\.|\bmailto:|"
    r"\b(?:password|passphrase|secret|token|api[\s_-]*key|credentials?)\s*[:=]|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk_live_|sk_test_|ghp_|gho_|ghu_|github_pat_)\w+)",
    re.IGNORECASE,
)


def _safe_question(question):
    if not question.active or question.variant not in SAFE_QUESTION_VARIANTS:
        return False
    translations = getattr(question.question, "data", None) or {}
    labels = [question.localized_question, *translations.values()]
    # A typed field's title may itself include a URL or credential; do not show
    # it in the selector or transfer it to a downloadable document.
    for label in labels:
        text = str(label)
        if len(text) > MAX_OPTIONAL_FIELD_LENGTH or _SENSITIVE_LABEL.search(text) or _UNSAFE_VALUE.search(text):
            return False
    return True


def _example(variant):
    if variant == ExhibitionQuestionVariant.BOOLEAN:
        return _("Yes")
    if variant in QUESTION_OPTION_VARIANTS:
        return _("Example option")
    return {
        ExhibitionQuestionVariant.NUMBER: "5",
        ExhibitionQuestionVariant.DATE: "2027-04-10",
        ExhibitionQuestionVariant.TIME: "10:30",
        ExhibitionQuestionVariant.DATETIME: "2027-04-10 10:30",
        ExhibitionQuestionVariant.COUNTRY: _("Example country"),
    }.get(variant, _("Example answer"))


def optional_invoice_field_groups(event):
    """Ordered event-specific registry: protected fields are deliberately absent."""
    custom_fields = []
    if event.pk:
        questions = ExhibitionOrderQuestion.objects.filter(event_id=event.pk, active=True).order_by("position", "pk")
        for question in questions:
            if _safe_question(question):
                custom_fields.append(
                    OptionalInvoiceField(
                        f"question:{question.pk}",
                        question.localized_question,
                        _example(question.variant),
                        question_id=question.pk,
                    )
                )
    groups = [(_("Event details"), EVENT_FIELDS), (_("Order information"), ORDER_FIELDS)]
    if custom_fields:
        groups.append((_("Custom order form fields"), tuple(custom_fields)))
    return groups


def _selected_fields(event, selected_ids):
    # Config JSON can outlive a question deletion/type change or be malformed.
    # Resolve only registered choices, ignoring anything unknown or foreign.
    if not isinstance(selected_ids, (list, tuple)):
        return []
    selected = {key for key in selected_ids if isinstance(key, str)}
    if not selected:
        return []
    return [field for _, fields in optional_invoice_field_groups(event) for field in fields if field.key in selected]


def preview_optional_invoice_fields(event, selected_ids):
    """Synthetic examples, without loading a buyer's order/answers."""
    return [(str(field.label), str(field.example)) for field in _selected_fields(event, selected_ids)]


def _plain_text(value):
    text = str(value or "")
    # Reject oversized supplemental answers before any pattern scan. Scanning only
    # a truncated prefix could print a partial credential, so omit the whole answer.
    if len(text) > MAX_OPTIONAL_FIELD_LENGTH:
        return ""
    text = text.strip()
    if not text or _UNSAFE_VALUE.search(text):
        return ""
    return text


def _date_display(value, tz):
    if not value:
        return ""
    if isinstance(value, date) and not hasattr(value, "hour"):
        return date_format(value, "SHORT_DATE_FORMAT")
    if is_aware(value):
        value = localtime(value, tz)
    return date_format(value, "SHORT_DATE_FORMAT")


def _builtin_value(order, key):
    event = order.event
    if key == "event.name":
        return localize_event_text(event.name) or str(event.name)
    if key == "event.dates":
        tz = ZoneInfo(event.settings.timezone)
        start = _date_display(event.date_from, tz)
        end = _date_display(event.date_to, tz)
        return f"{start} — {end}" if end and end != start else start
    if key == "event.location":
        return localize_event_text(event.location) or ""
    if key == "order.status":
        return _("Approval pending") if order.can_be_approved else order.get_status_display()
    if key == "order.quantity":
        return str(order.positions.count())
    if key == "order.booth_count":
        return str(order.positions.filter(includes_booth=True).count())
    return ""


def _answer_value(answer, tz):
    question = answer.question
    if answer.file or not _safe_question(question):
        return ""
    variant = question.variant
    raw = answer.answer
    if variant in QUESTION_OPTION_VARIANTS:
        # A malformed M2M relation must not expose another question's option.
        return ", ".join(
            text
            for option in answer.options.all()
            if option.question_id == question.pk and (text := _plain_text(str(option)))
        )
    if not isinstance(raw, str) or len(raw) > MAX_OPTIONAL_FIELD_LENGTH:
        return ""
    if variant == ExhibitionQuestionVariant.BOOLEAN:
        return {"True": _("Yes"), "False": _("No")}.get(raw, "")
    if variant == ExhibitionQuestionVariant.COUNTRY:
        return Countries().name(raw) if raw in dict(Countries()) else ""
    if variant == ExhibitionQuestionVariant.NUMBER:
        try:
            number = Decimal(raw)
            return raw if number.is_finite() else ""
        except (InvalidOperation, TypeError):
            return ""
    try:
        if variant == ExhibitionQuestionVariant.DATE:
            return _date_display(parse_date(raw), tz)
        if variant == ExhibitionQuestionVariant.TIME:
            parsed = parse_time(raw)
            return time_format(parsed, "TIME_FORMAT") if parsed else ""
        if variant == ExhibitionQuestionVariant.DATETIME:
            parsed = parse_datetime(raw)
            if parsed and is_aware(parsed):
                parsed = localtime(parsed, tz)
            return f"{date_format(parsed, 'SHORT_DATE_FORMAT')} {time_format(parsed, 'TIME_FORMAT')}" if parsed else ""
    except (ValueError, TypeError):
        return ""
    return _plain_text(raw)


def resolve_optional_invoice_fields(order, selected_ids):
    """Return selected supplemental values from this order only, in registry order."""
    fields = _selected_fields(order.event, selected_ids)
    if not fields or not order.pk:
        return []
    question_ids = [field.question_id for field in fields if field.question_id is not None]
    answers = {}
    if question_ids:
        answers = {
            answer.question_id: answer
            for answer in ExhibitionOrderAnswer.objects.filter(
                order_id=order.pk,
                order__event_id=order.event_id,
                question_id__in=question_ids,
                question__event_id=order.event_id,
                question__active=True,
            )
            .select_related("question")
            .prefetch_related("options")
        }
    values = []
    tz = ZoneInfo(order.event.settings.timezone)
    for field in fields:
        if field.question_id is not None:
            answer = answers.get(field.question_id)
            value = _answer_value(answer, tz) if answer else ""
        else:
            value = _builtin_value(order, field.key)
        text = _plain_text(value)
        if text and not (order.secret and order.secret in text):
            values.append((str(field.label), text))
    return values


class InvoiceFieldsWidget(forms.CheckboxSelectMultiple):
    template_name = "exhibitors/_invoice_fields_picker.html"

    class Media:
        css = {"all": ("exhibition/css/invoice-fields.css",)}
        js = ("exhibition/js/invoice-fields.js",)

    def __init__(self, *args, registry_groups=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.registry_groups = registry_groups

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        groups = []
        fields = {field.key: field for _, entries in self.registry_groups for field in entries}
        for label, options, index in context["widget"]["optgroups"]:
            rows = []
            for option in options:
                field = fields[option["value"]]
                rows.append({"widget": option, "example": field.example, "default": field.default})
            groups.append({"label": label, "rows": rows})
        context["widget"]["registry_groups"] = groups
        return context


class InvoiceOptionalFieldsField(forms.MultipleChoiceField):
    def __init__(self, *, event, required=False, **kwargs):
        groups = optional_invoice_field_groups(event)
        choices = [(label, [(field.key, field.label) for field in fields]) for label, fields in groups]
        kwargs.setdefault("label", _("Optional invoice fields"))
        kwargs.setdefault("help_text", _("Choose only information appropriate to include on the buyer’s invoice."))
        super().__init__(
            required=required, choices=choices, widget=InvoiceFieldsWidget(registry_groups=groups), **kwargs
        )
