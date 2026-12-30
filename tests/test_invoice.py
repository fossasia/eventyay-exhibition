import datetime as dt
from decimal import Decimal
from io import BytesIO

import pytest
from bs4 import BeautifulSoup
from django.test import Client, override_settings
from django.urls import reverse
from django_scopes import scopes_disabled
from eventyay.base.models.auth import User
from pypdf import PdfReader

from exhibition import mail as mail_helpers
from exhibition.forms import ExhibitionOrderForm
from exhibition.invoice import issue_order_invoice, render_order_invoice_pdf
from exhibition.models import (
    ExhibitionInvoice,
    ExhibitionInvoiceSettings,
    ExhibitionOrder,
    ExhibitionOrderError,
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitorSettings,
    get_exhibition_currency,
)
from exhibition.orders import place_exhibition_order


def _url(event, name, **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


def _paid_order(event, product_name="Gold Sponsor", **kwargs):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        event.settings.set("payment_manual__enabled", True)
        product = ExhibitionProduct.objects.create(event=event, name={"en": product_name}, price=Decimal("1500.00"))
        kwargs.setdefault("name", "Ada Lovelace")
        kwargs.setdefault("email", "ada@example.com")
        kwargs.setdefault("organization_name", "Acme Inc")
        kwargs.setdefault("payment_provider", "manual")
        order = place_exhibition_order(event, [product], **kwargs)
        order.mark_paid(provider="manual", reference="REF-1")
    return order


def _pdf_text(content):
    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(content)).pages)


def _organizer_client(event, **permissions):
    with scopes_disabled():
        user = User.objects.create_user(email="organizer@example.com", password="secret", fullname="O", locale="en")
        team = event.organizer.teams.create(name="Team", all_events=True, **permissions)
        team.members.add(user)
    client = Client()
    client.force_login(user)
    return client


@pytest.mark.django_db
def test_the_invoice_lists_the_order_the_buyer_and_the_total(event):
    order = _paid_order(event, billing_address="1 Main Street\nBerlin", vat_id="DE123456789")

    with scopes_disabled():
        text = _pdf_text(render_order_invoice_pdf(order))

    for expected in (order.code, "Acme Inc", "Ada Lovelace", "1 Main Street", "Berlin", "DE123456789", "Gold Sponsor"):
        assert expected in text
    assert "1,500.00" in text


@pytest.mark.django_db
def test_the_invoice_dates_follow_the_event_timezone(event):
    order = _paid_order(event)
    with scopes_disabled():
        event.settings.set("timezone", "America/Los_Angeles")
        just_after_midnight_utc = dt.datetime(2026, 11, 1, 0, 30, tzinfo=dt.UTC)
        ExhibitionOrder.objects.filter(pk=order.pk).update(
            created=just_after_midnight_utc, payment_date=just_after_midnight_utc
        )
        order.refresh_from_db()
        text = _pdf_text(render_order_invoice_pdf(order))

    assert "Order date: 2026-10-31" in text
    assert "Payment date: 2026-10-31" in text
    assert "2026-11-01" not in text


@pytest.mark.django_db
def test_markup_and_foreign_characters_in_order_data_do_not_break_the_invoice(event):
    order = _paid_order(
        event,
        product_name="<b>Booth</b> & Шатёр",
        organization_name="Müller <script>&</script> GmbH",
    )

    with scopes_disabled():
        text = _pdf_text(render_order_invoice_pdf(order))

    assert "<b>Booth</b> & Шатёр" in text
    assert "Müller <script>&</script> GmbH" in text


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_a_buyer_downloads_the_invoice_of_a_paid_order(event):
    order = _paid_order(event)
    client = Client()
    order_url = _url(event, "shop.order", code=order.code, secret=order.secret)
    invoice_url = _url(event, "shop.order.invoice", code=order.code, secret=order.secret)

    assert invoice_url in client.get(order_url).content.decode()
    response = client.get(invoice_url)

    assert response.status_code == 200
    assert response["Content-Type"] == "application/pdf"
    assert response["Content-Disposition"] == f'attachment; filename="invoice-{order.code}.pdf"'
    assert response.content.startswith(b"%PDF")
    assert order.code in _pdf_text(response.content)


@pytest.mark.django_db
def test_the_invoice_link_needs_the_order_secret(event):
    order = _paid_order(event)

    response = Client().get(_url(event, "shop.order.invoice", code=order.code, secret="wrong"))

    assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status",
    [ExhibitionOrderStatus.PENDING, ExhibitionOrderStatus.CANCELLED, ExhibitionOrderStatus.EXPIRED],
)
def test_orders_that_are_not_paid_have_no_invoice(event, status):
    order = _paid_order(event)
    with scopes_disabled():
        order.status = status
        order.save()
    client = Client()

    page = client.get(_url(event, "shop.order", code=order.code, secret=order.secret))
    response = client.get(_url(event, "shop.order.invoice", code=order.code, secret=order.secret))

    assert "invoice/" not in page.content.decode()
    assert response.status_code == 302
    assert response["Location"] == _url(event, "shop.order", code=order.code, secret=order.secret)


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_an_organizer_downloads_the_invoice_of_a_paid_order(event):
    order = _paid_order(event)
    client = _organizer_client(event, can_view_orders=True)
    invoice_url = _url(event, "orders.invoice", code=order.code)

    assert invoice_url in client.get(_url(event, "orders.detail", code=order.code)).content.decode()
    response = client.get(invoice_url)

    assert response.status_code == 200
    assert response["Content-Type"] == "application/pdf"
    assert response["Content-Disposition"] == f'attachment; filename="invoice-{order.code}.pdf"'
    assert order.code in _pdf_text(response.content)


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_an_organizer_gets_no_invoice_for_an_unpaid_order(event):
    order = _paid_order(event)
    with scopes_disabled():
        order.status = ExhibitionOrderStatus.CANCELLED
        order.save()
    client = _organizer_client(event, can_view_orders=True)

    page = client.get(_url(event, "orders.detail", code=order.code))
    response = client.get(_url(event, "orders.invoice", code=order.code))

    assert _url(event, "orders.invoice", code=order.code) not in page.content.decode()
    assert response.status_code == 302
    assert response["Location"] == _url(event, "orders.detail", code=order.code)


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_the_invoice_needs_permission_to_view_orders(event):
    order = _paid_order(event)
    client = _organizer_client(event, can_change_vouchers=True)

    response = client.get(_url(event, "orders.invoice", code=order.code))

    assert response.status_code == 403


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_an_organizer_cannot_open_an_invoice_of_another_event(event):
    order = _paid_order(event)
    with scopes_disabled():
        other = event.organizer.events.create(
            name="Other", slug="other", date_from=event.date_from, plugins="exhibition"
        )
    client = _organizer_client(other, can_view_orders=True)

    response = client.get(_url(other, "orders.invoice", code=order.code))

    assert response.status_code == 404


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_the_invoice_placeholder_links_to_the_buyers_invoice(event):
    order = _paid_order(event)

    with scopes_disabled():
        url = mail_helpers.order_invoice_url(order)

    assert url == "https://testserver" + _url(event, "shop.order.invoice", code=order.code, secret=order.secret)


def test_the_confirmation_email_offers_the_invoice():
    _subject, body = mail_helpers.DEFAULT_TEMPLATE_SOURCES[mail_helpers.ORDER_PAID]

    assert "{order_invoice_notice}" in body
    assert "{order_invoice_url}" not in mail_helpers.DEFAULT_TEMPLATE_SOURCES[mail_helpers.ORDER_PLACED][1]


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_organizer_invoice_settings_save_and_preview_are_event_scoped(event):
    client = _organizer_client(event, can_change_event_settings=True)
    endpoint = _url(event, "settings.invoice")
    assert client.get(endpoint).status_code == 200
    with scopes_disabled():
        event.settings.set("invoice_address_from", {"en": "Tickets Only Issuer"})
        event.settings.set("invoice_footer_text", {"en": "Ticket Footer"})
        other = event.organizer.events.create(name="Other", slug="other", date_from=event.date_from)
    settings = {
        "generation_mode": "order",
        "language": "__user__",
        "numbering": "sequential",
        "number_prefix": "EX-",
        "counter_length": 4,
        "email_attachment": "on",
        "include_free": "on",
        "show_payments": "on",
        "issuer_name": "Exhibition Issuer",
        "issuer_address": "1 Booth Street",
        "introductory_text": "Welcome to the Exhibition",
        "additional_text": "Exhibition details",
        "footer_text": "Exhibition Footer",
        "require_billing_address": "on",
    }
    preview = client.post(endpoint, {**settings, "action": "preview"})
    assert preview.status_code == 200
    assert preview["Content-Type"] == "application/pdf"
    text = _pdf_text(preview.content)
    assert "PREVIEW" in text
    assert "Exhibition Issuer" in text and "Exhibition Footer" in text
    assert "Tickets Only Issuer" not in text
    with scopes_disabled():
        assert not ExhibitionInvoice.objects.exists()
        assert not ExhibitionInvoiceSettings.objects.filter(event=event).exists()
    assert client.post(endpoint, {**settings, "action": "save"}).status_code == 302
    with scopes_disabled():
        saved = ExhibitionInvoiceSettings.objects.get(event=event)
        assert saved.issuer_name == "Exhibition Issuer"
        assert saved.generation_mode == "order"
        assert saved.number_prefix == "EX-"
        assert saved.next_number == 1
        assert saved.require_billing_address
        assert not ExhibitionInvoiceSettings.objects.filter(event=other).exists()
        assert str(event.settings.get("invoice_footer_text")) == "Ticket Footer"
    assert client.get(endpoint).status_code == 200


@pytest.mark.django_db
@override_settings(SITE_URL="https://testserver")
def test_general_and_invoice_tabs_save_together_and_preview_without_persisting(event):
    client = _organizer_client(event, can_change_event_settings=True)
    basics = _url(event, "settings.general")
    invoice = _url(event, "settings.invoice")
    response = client.get(basics)
    assert response.status_code == 200
    soup = BeautifulSoup(response.content, "html.parser")
    form = soup.select_one("form:has(.tabbed-form)")
    assert form.select_one("#exhibition-general-basics #id_currency")
    assert form.select_one("#exhibition-general-invoice #id_issuer_name")
    assert len(form.select("button.btn-save")) == 1
    assert form.select_one("button[name=invoice_preview]")["formaction"] == invoice
    assert not soup.select_one(f'.nav-second-level a[href="{invoice}"]')
    direct = BeautifulSoup(client.get(invoice).content, "html.parser")
    assert direct.select_one(".tabbed-form")["data-initial-tab"] == "exhibition-general-invoice"
    with scopes_disabled():
        source = ExhibitorSettings.objects.get(event=event)
        original = source.redirect_to_checkout_directly
        currency = get_exhibition_currency(event)
        config = ExhibitionInvoiceSettings.objects.create(event=event, issuer_name="Original", next_number=42)
    data = {
        "action": "save_general_settings",
        "tab": "general",
        "include_invoice_settings": "1",
        "currency": currency,
        "sales_channels": ["web"],
        "generation_mode": "never",
        "language": "__user__",
        "numbering": "sequential",
        "counter_length": "4",
        "issuer_name": "New Exhibition Issuer",
    }
    if not original:
        data["redirect_to_checkout_directly"] = "on"
    preview = client.post(invoice, {**data, "invoice_preview": "1"})
    assert preview.status_code == 200
    assert "New Exhibition Issuer" in _pdf_text(preview.content)
    with scopes_disabled():
        source.refresh_from_db()
        config.refresh_from_db()
        assert source.redirect_to_checkout_directly == original
        assert config.issuer_name == "Original"

    invalid = client.post(basics, {**data, "counter_length": "99"})
    assert invalid.status_code == 200
    assert "counter_length" in invalid.context["invoice_settings_form"].errors
    with scopes_disabled():
        source.refresh_from_db()
        config.refresh_from_db()
        assert source.redirect_to_checkout_directly == original
        assert config.issuer_name == "Original"
    assert client.post(basics, data).status_code == 302
    with scopes_disabled():
        source.refresh_from_db()
        config.refresh_from_db()
        assert source.redirect_to_checkout_directly != original
        assert config.issuer_name == "New Exhibition Issuer"
        assert config.next_number == 42


@pytest.mark.django_db
def test_invoice_settings_require_event_settings_permission(event):
    client = _organizer_client(event, can_view_orders=True)
    assert client.get(_url(event, "settings.invoice")).status_code == 403
    assert client.post(_url(event, "settings.invoice"), {"action": "preview"}).status_code == 403


@pytest.mark.django_db
def test_invoice_snapshot_keeps_original_bytes_after_changes_and_refund(event):
    order = _paid_order(event)
    with scopes_disabled():
        settings = ExhibitionInvoiceSettings.objects.create(
            event=event,
            numbering="sequential",
            counter_length=4,
            number_prefix="EX-",
            issuer_name="ORIGINAL ISSUER",
            footer_text="ORIGINAL FOOTER",
        )
        invoice = issue_order_invoice(order)
        assert invoice.number == "EX-0001"
        original = bytes(invoice.pdf)
        assert "ORIGINAL FOOTER" in _pdf_text(original)
        settings.footer_text = "UPDATED FOOTER"
        settings.number_prefix = "NEW-"
        # The instance predates issuance and still contains the old counter.
        assert settings.next_number == 1
        settings.save()
        settings.refresh_from_db()
        assert settings.next_number == 2
        event.settings.set("invoice_footer_text", {"en": "TICKET CHANGE"})
        order.refunds.create(currency=order.currency, amount=Decimal("100"), state="done")
        order.cancel()
        assert bytes(issue_order_invoice(order).pdf) == original
        assert order.can_download_invoice
        assert ExhibitionInvoice.objects.filter(order=order).count() == 1
        response = Client().get(_url(event, "shop.order.invoice", code=order.code, secret=order.secret))
        assert response.status_code == 200 and response.content == original
        other_order = _paid_order(event)
        second = issue_order_invoice(other_order)
        assert second.number == "NEW-0002"
        assert "UPDATED FOOTER" in _pdf_text(bytes(second.pdf))


@pytest.mark.django_db
def test_generation_modes_free_order_guard_and_required_billing_fields(event):
    with scopes_disabled():
        event.plugins = "exhibition"
        event.save()
        event.settings.set("payment_manual__enabled", True)
        product = ExhibitionProduct.objects.create(event=event, name={"en": "Booth"}, price=Decimal("100"))
        gated = ExhibitionProduct.objects.create(
            event=event, name={"en": "Gated"}, price=Decimal("100"), require_approval=True
        )
        free = ExhibitionProduct.objects.create(event=event, name={"en": "Free"}, price=Decimal("0"))
        customer = dict(name="Buyer", email="buyer@example.com", payment_provider="manual")
        settings = ExhibitionInvoiceSettings.objects.create(event=event)
        pending = place_exhibition_order(event, [product], **customer)
        assert issue_order_invoice(pending) is None
        settings.generation_mode = "order"
        settings.save()
        assert issue_order_invoice(pending) is not None
        approval = place_exhibition_order(event, [gated], **customer)
        assert issue_order_invoice(approval) is None
        approval.approve()
        assert issue_order_invoice(approval) is not None
        settings.include_free = False
        settings.save()
        gratis = place_exhibition_order(event, [free], **customer)
        assert issue_order_invoice(gratis) is None
        settings.generation_mode = "never"
        settings.require_billing_address = True
        settings.require_vat_id = True
        settings.save()
        form = ExhibitionOrderForm(event=event, products=[product])
        assert form.fields["billing_address"].required
        assert form.fields["vat_id"].required
        with pytest.raises(ExhibitionOrderError, match="billing address"):
            place_exhibition_order(event, [product], **customer)
        never_order = place_exhibition_order(event, [product], billing_address="1 Street", vat_id="VAT-1", **customer)
        never_order.mark_paid()
        assert issue_order_invoice(never_order) is None


@pytest.mark.django_db
def test_order_email_attaches_private_invoice_snapshot_only_when_enabled(event):
    with scopes_disabled():
        settings = ExhibitionInvoiceSettings.objects.create(event=event, email_attachment=True)
        order = _paid_order(event)
        queued = mail_helpers.queue_order_email(event, order, mail_helpers.ORDER_PAID)
        invoice = ExhibitionInvoice.objects.get(order=order)
        assert queued.attachment is not None
        assert not queued.attachment.web_download
        assert queued.attachment.type == "application/pdf"
        with queued.attachment.file.open("rb") as attachment:
            assert attachment.read() == bytes(invoice.pdf)
        assert mail_helpers.order_invoice_url(order) in queued.body
        settings.generation_mode = "never"
        settings.save()
        second = _paid_order(event)
        disabled = mail_helpers.queue_order_email(event, second, mail_helpers.ORDER_PAID)
        assert disabled.attachment is None
        assert not ExhibitionInvoice.objects.filter(order=second).exists()
        assert "You can download your invoice here:" not in disabled.body


@pytest.mark.django_db
def test_invoice_uses_recorded_exhibition_tax_breakdown_when_available(event, monkeypatch):
    order = _paid_order(event)
    with scopes_disabled():
        untaxed = _pdf_text(render_order_invoice_pdf(order))
        assert "Net total" not in untaxed
        # #487 supplies exactly this property contract from order-position
        # snapshots. Until its schema merges, exercise the renderer contract.
        monkeypatch.setattr(
            ExhibitionOrder,
            "tax_breakdown",
            property(lambda self: [{"name": "Exhibition VAT", "rate": Decimal("20"), "amount": Decimal("250")}]),
            raising=False,
        )
        monkeypatch.setattr(ExhibitionOrder, "net_total", property(lambda self: Decimal("1250")), raising=False)
        taxed = _pdf_text(render_order_invoice_pdf(order))
    assert "Net total" in taxed
    assert "Exhibition VAT (20%)" in taxed
    assert "1,250.00" in taxed
    assert "250.00" in taxed
    assert "1,500.00" in taxed


@pytest.mark.django_db
def test_visual_designs_preserve_order_facts(event):
    from exhibition.invoice import invoice_settings_config
    from exhibition.invoice_designs import INVOICE_DESIGNS

    order = _paid_order(event, billing_address="1 Main Street", vat_id="VAT-123")
    with scopes_disabled():
        config = invoice_settings_config(event)
        designs = []
        for design in INVOICE_DESIGNS:
            content = render_order_invoice_pdf(order, config={**config, "design": design})
            page = PdfReader(BytesIO(content)).pages[0]
            text = _pdf_text(content)
            for expected in (order.code, "Ada Lovelace", "1 Main Street", "VAT-123", "1,500.00", "Gold Sponsor"):
                assert expected in text
            designs.append(page.get_contents().get_data())
    assert len(set(designs)) == len(INVOICE_DESIGNS)


@pytest.mark.django_db
def test_event_showcase_embeds_the_actual_stored_event_image(event, monkeypatch):
    from unittest.mock import Mock

    from PIL import Image

    from exhibition import invoice as invoice_module

    order = _paid_order(event)
    sample = BytesIO()
    Image.new("RGB", (800, 400), "#dd4050").save(sample, "PNG")
    image_bytes = sample.getvalue()
    original_open = invoice_module.default_storage.open
    opened = Mock(
        side_effect=lambda name, mode: (
            BytesIO(image_bytes) if name == "pub/invoice-test.png" else original_open(name, mode)
        )
    )
    monkeypatch.setattr(invoice_module.default_storage, "open", opened)
    monkeypatch.setattr(order.event, "_visible_preview_image_path", "pub/invoice-test.png")
    with scopes_disabled():
        config = invoice_module.invoice_settings_config(order.event)
        pdf = render_order_invoice_pdf(order, config={**config, "design": "event_showcase"})
    opened.assert_any_call("pub/invoice-test.png", "rb")
    images = PdfReader(BytesIO(pdf)).pages[0].images
    assert images
    assert any(image.image.width == 1400 and image.image.height == 340 for image in images)
    assert "1,500.00" in _pdf_text(pdf)

    # Externally referenced URLs and unsafe paths must not trigger network or storage reads.
    from types import SimpleNamespace

    opened.reset_mock()
    remote = SimpleNamespace(
        _visible_preview_image_path="https://example.invalid/private.png",
        _visible_header_image_path="../outside.png",
        _visible_logo_path=None,
    )
    assert invoice_module._stored_event_banner(remote) is None
    opened.assert_not_called()


@pytest.mark.django_db
def test_all_invoice_designs_paginate_long_billing_addresses(event):
    from exhibition.invoice import invoice_settings_config
    from exhibition.invoice_designs import INVOICE_DESIGNS

    address_lines = [f"Address line {index:03d} - room {index:03d}" for index in range(1, 91)]
    order = _paid_order(event, billing_address="\n".join(address_lines), vat_id="VAT-517")
    with scopes_disabled():
        config = invoice_settings_config(event)
        for design in INVOICE_DESIGNS:
            pdf = render_order_invoice_pdf(order, config={**config, "design": design})
            assert len(PdfReader(BytesIO(pdf)).pages) > 1, design
            text = _pdf_text(pdf)
            for line in address_lines:
                assert line in text, (design, line)
            for detail in (order.code, "VAT-517", "Ada Lovelace", "Gold Sponsor", "1,500.00"):
                assert detail in text, (design, detail)
