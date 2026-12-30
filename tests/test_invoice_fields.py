from decimal import Decimal
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from django import forms
from django_scopes import scopes_disabled

from exhibition.invoice_fields import (
    InvoiceOptionalFieldsField,
    optional_invoice_field_groups,
    preview_optional_invoice_fields,
    resolve_optional_invoice_fields,
)
from exhibition.models import (
    ExhibitionOrder,
    ExhibitionOrderAnswer,
    ExhibitionOrderQuestion,
    ExhibitionOrderQuestionOption,
    ExhibitionQuestionVariant,
)


def _question(event, label, variant, **kwargs):
    return ExhibitionOrderQuestion.objects.create(event=event, question={"en": label}, variant=variant, **kwargs)


def _key(question):
    return f"question:{question.pk}"


def _order(event):
    return ExhibitionOrder.objects.create(
        event=event, name="Example Buyer", email="buyer@example.invalid", total=Decimal("10.00"), currency="USD"
    )


def test_builtin_field_selection_and_widget_render_without_database():
    event = SimpleNamespace(pk=None)

    class ExampleForm(forms.Form):
        optional_fields = InvoiceOptionalFieldsField(event=event)

    form = ExampleForm(data={"optional_fields": ["event.name", "order.quantity"]})
    assert form.is_valid(), form.errors
    assert form.cleaned_data["optional_fields"] == ["event.name", "order.quantity"]
    html = BeautifulSoup(str(form["optional_fields"]), "html.parser")
    assert [row.get("value") for row in html.select("input[type=checkbox][checked]")] == [
        "event.name",
        "order.quantity",
    ]
    assert len(html.select("[data-invoice-field-group]")) == 2
    assert len(html.select("[data-invoice-field-default]")) == 2
    assert html.select_one("[data-invoice-field-select=defaults]")
    assert html.select_one("[data-invoice-field-search]")
    assert html.select_one('[data-invoice-field-select="all"]')["data-matching-label"] == "Select matching fields"
    assert html.select_one('[data-invoice-field-select="none"]')["data-matching-label"] == "Deselect matching fields"
    assert html.select_one("[data-invoice-field-hidden-count]")
    assert "always included" in html.get_text()
    for forbidden in (
        "order.secret",
        "order.total",
        "order.currency",
        "order.billing_address",
        "order.payment_reference",
    ):
        assert not ExampleForm(data={"optional_fields": [forbidden]}).is_valid()
    assert preview_optional_invoice_fields(event, {"event.name": True}) == []
    assert preview_optional_invoice_fields(event, ["event.name", "event.name", "order.secret", [], 42]) == [
        ("Event name", "Example Exhibition")
    ]


@pytest.mark.django_db
def test_custom_field_registry_is_event_scoped_and_validates_ids(event):
    with scopes_disabled():
        other = event.organizer.events.create(name="Other event", slug="other-event", date_from=event.date_from)
        ordinary = _question(event, "Booth preference", ExhibitionQuestionVariant.STRING)
        consent = _question(event, "Printed directory opt-in", ExhibitionQuestionVariant.BOOLEAN)
        inactive = _question(event, "Old question", ExhibitionQuestionVariant.TEXT, active=False)
        file = _question(event, "Contract file", ExhibitionQuestionVariant.FILE)
        link = _question(event, "Private URL", ExhibitionQuestionVariant.URL)
        secret = _question(event, "API key", ExhibitionQuestionVariant.STRING)
        foreign = _question(other, "Other event question", ExhibitionQuestionVariant.STRING)
        registered = {field.key for _, fields in optional_invoice_field_groups(event) for field in fields}
        assert {_key(ordinary), _key(consent)} <= registered
        assert registered.isdisjoint({_key(inactive), _key(file), _key(link), _key(secret), _key(foreign)})
        field = InvoiceOptionalFieldsField(event=event)
        assert field.clean([_key(ordinary), _key(consent)]) == [_key(ordinary), _key(consent)]
        for invalid in (inactive, file, link, secret, foreign):
            with pytest.raises(forms.ValidationError):
                field.clean([_key(invalid)])
        assert preview_optional_invoice_fields(event, [_key(ordinary), _key(foreign)]) == [
            ("Booth preference", "Example answer")
        ]


@pytest.mark.django_db
def test_resolve_only_this_orders_selected_safe_answers(event):
    with scopes_disabled():
        other_event = event.organizer.events.create(name="Other event", slug="other-event", date_from=event.date_from)
        order = _order(event)
        other_order = _order(event)
        text = _question(event, "Booth preference", ExhibitionQuestionVariant.STRING, position=1)
        boolean = _question(event, "Include listing", ExhibitionQuestionVariant.BOOLEAN, position=2)
        choice = _question(event, "Package tier", ExhibitionQuestionVariant.CHOICES, position=3)
        date = _question(event, "Installation date", ExhibitionQuestionVariant.DATE, position=4)
        secret = _question(event, "API key", ExhibitionQuestionVariant.STRING, position=5)
        file = _question(event, "Upload", ExhibitionQuestionVariant.FILE, position=6)
        unsafe = _question(event, "Notes", ExhibitionQuestionVariant.TEXT, position=7)
        raw_secret = _question(event, "Contact notes", ExhibitionQuestionVariant.TEXT, position=8)
        foreign = _question(other_event, "Foreign question", ExhibitionQuestionVariant.STRING)
        ExhibitionOrderAnswer.objects.create(order=order, question=text, answer="Corner booth")
        ExhibitionOrderAnswer.objects.create(order=other_order, question=text, answer="Another buyer")
        ExhibitionOrderAnswer.objects.create(order=order, question=boolean, answer="False")
        selected = ExhibitionOrderQuestionOption.objects.create(question=choice, answer={"en": "Gold"})
        different = ExhibitionOrderQuestionOption.objects.create(question=foreign, answer={"en": "Foreign option"})
        choice_answer = ExhibitionOrderAnswer.objects.create(order=order, question=choice, answer="Forged raw value")
        choice_answer.options.add(selected, different)
        ExhibitionOrderAnswer.objects.create(order=order, question=date, answer="2027-04-10")
        ExhibitionOrderAnswer.objects.create(order=order, question=secret, answer="hidden-value")
        ExhibitionOrderAnswer.objects.create(order=order, question=file, file="files/private.pdf")
        ExhibitionOrderAnswer.objects.create(order=order, question=unsafe, answer="https://example.invalid/private")
        ExhibitionOrderAnswer.objects.create(order=order, question=raw_secret, answer=order.secret)
        # Deliberately malformed answer relation: even if it exists in the DB,
        # it must not disclose another event's answer or choice text.
        ExhibitionOrderAnswer.objects.create(order=order, question=foreign, answer="Foreign answer")
        fields = [
            _key(question) for question in (foreign, raw_secret, unsafe, file, secret, date, choice, boolean, text)
        ]
        values = dict(
            resolve_optional_invoice_fields(order, fields + ["order.secret", "order.currency", "order.total"])
        )
        assert list(values) == ["Booth preference", "Include listing", "Package tier", "Installation date"]
        assert values["Booth preference"] == "Corner booth"
        assert values["Include listing"] == "No"
        assert values["Package tier"] == "Gold"
        assert "2027" in values["Installation date"]
        # Previously persisted IDs are checked again after the question changes.
        text.active = False
        text.save(update_fields=["active"])
        assert resolve_optional_invoice_fields(order, [_key(text)]) == []
        choice.variant = ExhibitionQuestionVariant.FILE
        choice.save(update_fields=["variant"])
        assert resolve_optional_invoice_fields(order, [_key(choice)]) == []


def test_optional_answers_are_bounded_before_pattern_scanning(monkeypatch):
    from exhibition import invoice_fields

    limit = invoice_fields.MAX_OPTIONAL_FIELD_LENGTH
    assert invoice_fields._plain_text("x" * limit) == "x" * limit
    assert invoice_fields._plain_text("safe text https://example.invalid") == ""
    assert invoice_fields._plain_text("password: secret") == ""

    class NoScan:
        def search(self, text):
            raise AssertionError("Oversized answers must not reach a regex")

    monkeypatch.setattr(invoice_fields, "_UNSAFE_VALUE", NoScan())
    assert invoice_fields._plain_text("a." * 32768) == ""
    assert invoice_fields._plain_text("x" * (limit + 1) + "password: secret") == ""
