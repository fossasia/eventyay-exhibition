from decimal import Decimal
from io import BytesIO

import pytest
from django.test import Client
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models.auth import User
from pypdf import PdfReader

from exhibition.invoice import issue_order_invoice
from exhibition.models import (
    ExhibitionInvoice,
    ExhibitionInvoiceSettings,
    ExhibitionInvoiceTemplate,
    ExhibitionOrderStatus,
    ExhibitionProduct,
)
from exhibition.orders import place_exhibition_order

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _site_url(settings):
    settings.SITE_URL = "https://testserver"


def _url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


def _template_data(**overrides):
    return {
        "name": "Sponsor invoice",
        "issuer_name": "Exhibition Issuer Ltd",
        "issuer_address": "100 Expo Avenue",
        "issuer_vat_id": "VAT-123",
        "issuer_tax_id": "TAX-321",
        "heading": "Exhibition invoice",
        "introductory_text": "Welcome sponsor",
        "additional_text": "Thank you for exhibiting",
        "footer_text": "Original footer",
        "show_payments": "on",
        **overrides,
    }


def _configure(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        event.settings.set("payment_manual__enabled", True)
        settings, _ = ExhibitionInvoiceSettings.objects.get_or_create(event=event)
        settings.generation_mode = "never"
        settings.save(update_fields=["generation_mode"])


def _organizer_client(event, **permissions):
    with scopes_disabled():
        user = User.objects.create_user(email="organizer@example.com", password="secret", fullname="O", locale="en")
        team = event.organizer.teams.create(name="Team", all_events=True, **permissions)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


def _order(event, *, paid=True):
    with scopes_disabled():
        product = ExhibitionProduct.objects.create(event=event, name={"en": "Gold Sponsor"}, price=Decimal("125.00"))
        order = place_exhibition_order(
            event,
            [product],
            name="Ada Lovelace",
            email="ada@example.com",
            organization_name="Acme Ltd",
            billing_address="123 Main St",
            payment_provider="manual",
        )
        if paid:
            order.mark_paid(provider="manual", reference="PAY-123")
        return order


def _text(content):
    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(content)).pages)


def test_create_edit_default_and_preview_template(event):
    _configure(event)
    client = _organizer_client(event, can_change_event_settings=True)
    add_url = _url(event, "settings.invoice_templates.add")
    assert client.get(add_url).status_code == 200
    assert client.post(add_url, _template_data(is_default="on")).status_code == 302
    with scopes_disabled():
        first = ExhibitionInvoiceTemplate.objects.get(event=event, name="Sponsor invoice")
        assert first.is_default
    assert client.post(add_url, _template_data(name="Community invoice", is_default="on")).status_code == 302
    with scopes_disabled():
        first.refresh_from_db()
        assert not first.is_default
        other = ExhibitionInvoiceTemplate.objects.get(event=event, is_default=True)
    assert other.name == "Community invoice"
    assert client.post(add_url, _template_data()).status_code == 200  # Existing name, cannot duplicate.
    edit_url = _url(event, "settings.invoice_templates.edit", pk=first.pk)
    assert client.post(edit_url, _template_data(heading="New heading")).status_code == 302
    preview = client.get(_url(event, "settings.invoice_templates.preview", pk=first.pk))
    assert preview.status_code == 200
    assert "New heading" in _text(preview.content)
    assert "PREVIEW" in _text(preview.content).upper()
    with scopes_disabled():
        assert not ExhibitionInvoice.objects.filter(event=event).exists()
    # Delete is a POST action. A GET only confirms.
    delete_url = _url(event, "settings.invoice_templates.delete", pk=first.pk)
    assert client.get(delete_url).status_code == 200
    with scopes_disabled():
        assert ExhibitionInvoiceTemplate.objects.filter(pk=first.pk).exists()
    assert client.post(delete_url).status_code == 302
    with scopes_disabled():
        assert not ExhibitionInvoiceTemplate.objects.filter(pk=first.pk).exists()


def test_issue_custom_invoice_is_immutable_and_visible_to_buyer(event):
    _configure(event)
    order = _order(event)
    client = _organizer_client(event, can_change_event_settings=True, can_view_orders=True, can_change_orders=True)
    assert (
        client.post(_url(event, "settings.invoice_templates.add"), _template_data(is_default="on")).status_code == 302
    )
    with scopes_disabled():
        template = ExhibitionInvoiceTemplate.objects.get(event=event)
    url = _url(event, "orders.invoice.custom", code=order.code)
    view = client.get(url)
    assert view.status_code == 200
    assert view.context["selected_template"] == template
    assert view.context["form"]["issuer_name"].value() == "Exhibition Issuer Ltd"
    data = _template_data(template=template.pk, heading="Personalized invoice", action="preview", total="1.00")
    preview = client.post(url, data)
    assert preview.status_code == 200
    assert "Personalized invoice" in _text(preview.content)
    with scopes_disabled():
        assert not ExhibitionInvoice.objects.filter(order=order).exists()
    response = client.post(url, {**data, "action": "issue", "number": "FORGED", "currency": "EUR"})
    assert response.status_code == 302
    with scopes_disabled():
        invoice = ExhibitionInvoice.objects.get(order=order)
        original = bytes(invoice.pdf)
    expected = _text(original)
    for phrase in ("Personalized invoice", "Ada Lovelace", "Gold Sponsor", "125.00", "Original footer"):
        assert phrase in expected
    assert "FORGED" not in expected
    # Reissuing or changing the template must never change an invoice already issued.
    assert client.post(url, {**data, "action": "issue", "heading": "Wrong"}).status_code == 302
    assert (
        client.post(
            _url(event, "settings.invoice_templates.edit", pk=template.pk), _template_data(footer_text="Changed footer")
        ).status_code
        == 302
    )
    assert client.post(_url(event, "settings.invoice_templates.delete", pk=template.pk)).status_code == 302
    with scopes_disabled():
        assert ExhibitionInvoice.objects.filter(order=order).count() == 1
        invoice.refresh_from_db()
        assert bytes(invoice.pdf) == original
    buyer = Client().get(_url(event, "shop.order.invoice", code=order.code, secret=order.secret))
    assert buyer.status_code == 200
    assert buyer.content == original
    assert client.get(_url(event, "orders.invoice", code=order.code)).content == original


def test_template_access_and_custom_invoice_permissions_are_event_scoped(event):
    _configure(event)
    order = _order(event)
    with scopes_disabled():
        other = event.organizer.events.create(
            name="Other", slug="other", date_from=event.date_from, plugins="exhibition"
        )
        foreign = ExhibitionInvoiceTemplate.objects.create(event=other, name="Other event")
    restricted = _organizer_client(event, can_view_orders=True)
    assert restricted.get(_url(event, "settings.invoice_templates")).status_code == 403
    assert restricted.get(_url(event, "orders.invoice.custom", code=order.code)).status_code == 403
    # Upgrade the same organizer account, then check the cross-event object access.
    with scopes_disabled():
        team = event.organizer.teams.get(name="Team")
        team.can_change_event_settings = True
        team.save()
    for page in ("edit", "preview", "delete"):
        assert restricted.get(_url(event, f"settings.invoice_templates.{page}", pk=foreign.pk)).status_code == 404
    url = _url(event, "orders.invoice.custom", code=order.code)
    assert restricted.get(url, {"template": foreign.pk}).status_code == 404
    response = restricted.post(url, _template_data(template=foreign.pk, action="issue"))
    assert response.status_code == 200
    assert response.context["form"].errors["template"]
    with scopes_disabled():
        assert not ExhibitionInvoice.objects.filter(order=order).exists()


@pytest.mark.parametrize("status", [ExhibitionOrderStatus.CANCELLED, ExhibitionOrderStatus.EXPIRED])
def test_custom_invoice_requires_an_eligible_order(event, status):
    _configure(event)
    order = _order(event, paid=False)
    with scopes_disabled():
        order.status = status
        order.save(update_fields=["status"])
    client = _organizer_client(event, can_change_orders=True, can_view_orders=True)
    url = _url(event, "orders.invoice.custom", code=order.code)
    assert client.get(url).status_code == 302
    assert client.post(url, _template_data(action="issue")).status_code == 302
    with scopes_disabled():
        assert not ExhibitionInvoice.objects.filter(order=order).exists()


def test_pending_approval_cannot_be_issued_custom_invoice(event):
    _configure(event)
    order = _order(event, paid=False)
    with scopes_disabled():
        order.require_approval = True
        order.save(update_fields=["require_approval"])
    client = _organizer_client(event, can_change_orders=True, can_view_orders=True)
    url = _url(event, "orders.invoice.custom", code=order.code)
    assert client.get(url).status_code == 302
    assert client.post(url, _template_data(action="issue")).status_code == 302
    with scopes_disabled():
        assert not ExhibitionInvoice.objects.filter(order=order).exists()


def test_default_template_applies_to_future_automatic_invoices(event):
    _configure(event)
    client = _organizer_client(event, can_change_event_settings=True)
    assert (
        client.post(_url(event, "settings.invoice_templates.add"), _template_data(is_default="on")).status_code == 302
    )
    order = _order(event)
    with scopes_disabled():
        settings = ExhibitionInvoiceSettings.objects.get(event=event)
        settings.generation_mode = "paid"
        settings.save(update_fields=["generation_mode"])
        invoice = issue_order_invoice(order)
        assert invoice
        assert "Original footer" in _text(bytes(invoice.pdf))
        assert "Exhibition invoice" in _text(bytes(invoice.pdf))
        # Order number and total are still allocated by the normal issuer.
        assert invoice.number == order.code
        assert "125.00" in _text(bytes(invoice.pdf))


@pytest.mark.parametrize(
    ("required", "field", "message"),
    [
        ("require_billing_address", "billing_address", "Please enter a billing address."),
        ("require_vat_id", "vat_id", "Please enter a VAT ID."),
    ],
)
def test_custom_invoice_validates_required_order_details(event, required, field, message):
    _configure(event)
    order = _order(event, paid=False)
    with scopes_disabled():
        settings = ExhibitionInvoiceSettings.objects.get(event=event)
        settings.numbering = "sequential"
        setattr(settings, required, True)
        settings.save()
        setattr(order, field, " ")
        order.save(update_fields=[field])
        next_number = settings.next_number

    client = _organizer_client(event, can_change_orders=True, can_view_orders=True)
    url = _url(event, "orders.invoice.custom", code=order.code)
    response = client.post(url, _template_data(action="issue"))
    assert response.status_code == 200
    assert message in response.content.decode()
    with scopes_disabled():
        assert not ExhibitionInvoice.objects.filter(order=order).exists()
        settings.refresh_from_db()
        assert settings.next_number == next_number
        setattr(order, field, "Verified detail")
        order.save(update_fields=[field])
    assert client.post(url, _template_data(action="issue")).status_code == 302
    with scopes_disabled():
        assert ExhibitionInvoice.objects.filter(order=order).exists()


@pytest.mark.parametrize(
    "design", ["classic", "modern", "heritage", "minimal", "event_showcase", "botanical", "aurora", "expo_grid"]
)
def test_builtin_design_gallery_preview_and_save(event, design):
    _configure(event)
    client = _organizer_client(event, can_change_event_settings=True)
    gallery = client.get(_url(event, "settings.invoice_templates"))
    assert gallery.status_code == 200
    assert f"design={design}" in gallery.content.decode()
    add = _url(event, "settings.invoice_templates.add")
    form = client.get(f"{add}?design={design}")
    assert form.status_code == 200
    assert form.context["form"]["design"].value() == design
    assert f"invoice-designs/{design}.png" in form.content.decode()
    preview = client.get(f"{add}?design={design}&preview=1")
    assert preview.status_code == 200
    assert "PREVIEW" in _text(preview.content)
    assert "100.00" in _text(preview.content)
    assert "Example Buyer" in _text(preview.content)
    assert client.post(add, _template_data(design=design, is_default="on")).status_code == 302
    with scopes_disabled():
        template = ExhibitionInvoiceTemplate.objects.get(event=event, is_default=True)
        assert template.configuration["design"] == design
        assert not ExhibitionInvoice.objects.filter(event=event).exists()


def test_invalid_design_rejected_and_old_templates_keep_default(event):
    _configure(event)
    client = _organizer_client(event, can_change_event_settings=True)
    add = _url(event, "settings.invoice_templates.add")
    assert client.get(f"{add}?design=unknown&preview=1").status_code == 404
    assert client.post(add, _template_data(design="unknown")).status_code == 200
    with scopes_disabled():
        assert not ExhibitionInvoiceTemplate.objects.filter(event=event).exists()
    assert client.post(add, _template_data()).status_code == 302
    with scopes_disabled():
        template = ExhibitionInvoiceTemplate.objects.get(event=event)
        assert template.configuration["design"] == "classic"
