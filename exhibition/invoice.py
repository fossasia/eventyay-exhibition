"""Independent Exhibition invoice issuance, rendering and immutable PDF snapshots."""

from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from django.contrib.staticfiles import finders
from django.db import transaction
from django.http import HttpResponse
from django.template.defaultfilters import floatformat
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.timezone import localtime
from django.utils.translation import gettext as _, override
from eventyay.base.templatetags.money import money_filter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle

from .invoice_designs import INVOICE_DESIGNS, invoice_design
from .invoice_fields import preview_optional_invoice_fields, resolve_optional_invoice_fields
from .models import (
    LOG_ORDER_INVOICE_ISSUED,
    ExhibitionInvoice,
    ExhibitionInvoiceSettings,
    ExhibitionInvoiceTemplate,
    ExhibitionOrder,
    ExhibitionOrderError,
    ExhibitionOrderStatus,
    get_exhibition_currency,
)
from .refunds import refund_summary

FONT_FILES = {
    "OpenSans": "fonts/OpenSans-Regular.ttf",
    "OpenSansIt": "fonts/OpenSans-Italic.ttf",
    "OpenSansBd": "fonts/OpenSans-Bold.ttf",
    "OpenSansBI": "fonts/OpenSans-BoldItalic.ttf",
}
PAGE_WIDTH = A4[0] - 36 * mm
TEXT_COLOR = colors.HexColor("#374151")
LINE_COLOR = colors.HexColor("#d1d5db")


def register_fonts():
    """Register the Open Sans family the ticket invoices use, so names in any Latin or Cyrillic script render."""
    if "OpenSans" in pdfmetrics.getRegisteredFontNames():
        return
    for name, path in FONT_FILES.items():
        pdfmetrics.registerFont(TTFont(name, finders.find(path)))
    pdfmetrics.registerFontFamily(
        "OpenSans", normal="OpenSans", bold="OpenSansBd", italic="OpenSansIt", boldItalic="OpenSansBI"
    )


def _styles(design):
    theme = INVOICE_DESIGNS[design]
    body = ParagraphStyle("body", fontName="OpenSans", fontSize=9, leading=13, textColor=TEXT_COLOR)
    return {
        "body": body,
        "right": ParagraphStyle("right", parent=body, alignment=2),
        "title": ParagraphStyle(
            "title",
            parent=body,
            fontName="OpenSansBd",
            fontSize=theme["title"],
            leading=theme["title"] + 5,
            textColor=colors.HexColor(theme["accent"]),
        ),
        "label": ParagraphStyle("label", parent=body, fontName="OpenSansBd"),
        "label_right": ParagraphStyle("label_right", parent=body, fontName="OpenSansBd", alignment=2),
        "table_header": ParagraphStyle(
            "table_header",
            parent=body,
            fontName="OpenSansBd",
            textColor=colors.white if design == "modern" else colors.HexColor(theme["accent"]),
        ),
        "table_header_right": ParagraphStyle(
            "table_header_right",
            parent=body,
            fontName="OpenSansBd",
            alignment=2,
            textColor=colors.white if design == "modern" else colors.HexColor(theme["accent"]),
        ),
        "center_title": ParagraphStyle(
            "center_title",
            parent=body,
            fontName="OpenSansBd",
            alignment=1,
            fontSize=theme["title"],
            leading=theme["title"] + 5,
            textColor=colors.HexColor(theme["accent"]),
        ),
    }


def _lines(*values):
    """Non-empty values as one escaped block, one per line."""
    lines = (line.strip() for value in values if value for line in str(value).splitlines())
    return "<br/>".join(escape(line) for line in lines if line)


def _issuer(order, config):
    name = config["issuer_name"] or str(order.event.organizer.name)
    address = config["issuer_address"] or str(order.event.name)
    lines = [name, address]
    if config["issuer_vat_id"]:
        lines.append(f"{_('VAT ID')}: {config['issuer_vat_id']}")
    if config["issuer_tax_id"]:
        lines.append(f"{_('Tax ID')}: {config['issuer_tax_id']}")
    return _lines(*lines)


def _bill_to(order):
    lines = [order.organization_name, order.name, order.email, order.phone, order.billing_address]
    if order.vat_id:
        lines.append(f"{_('VAT ID')}: {order.vat_id}")
    return _lines(*lines)


def _borderless(rows, widths):
    table = Table(rows, colWidths=widths)
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return table


def _items(order, styles, design):
    theme = INVOICE_DESIGNS[design]
    accent = colors.HexColor(theme["accent"])
    pale = colors.HexColor(theme["pale"])
    rows = [
        [
            Paragraph(escape(_("Product")), styles["table_header"]),
            Paragraph(escape(_("Exhibition booth")), styles["table_header"]),
            Paragraph(escape(_("Price")), styles["table_header_right"]),
        ]
    ]
    for position in order.positions.all():
        rows.append(
            [
                Paragraph(escape(position.localized_name), styles["body"]),
                Paragraph(escape(_("Yes") if position.includes_booth else _("No")), styles["body"]),
                Paragraph(escape(money_filter(position.price, order.currency)), styles["right"]),
            ]
        )
    # The independent Exhibition tax feature supplies these properties from
    # immutable order-position snapshots. Orders on installations without
    # that feature have no recorded tax data; never infer it from live rules
    # or Ticket taxes.
    tax_breakdown = getattr(order, "tax_breakdown", [])
    if tax_breakdown:
        rows.append(
            [
                Paragraph(escape(_("Net total")), styles["label"]),
                "",
                Paragraph(escape(money_filter(order.net_total, order.currency)), styles["right"]),
            ]
        )
        for tax in tax_breakdown:
            rows.append(
                [
                    Paragraph(escape(f"{tax['name']} ({floatformat(tax['rate'], -2)}%)"), styles["body"]),
                    "",
                    Paragraph(escape(money_filter(tax["amount"], order.currency)), styles["right"]),
                ]
            )
    rows.append(
        [
            Paragraph(escape(_("Total")), styles["label"]),
            "",
            Paragraph(escape(money_filter(order.total, order.currency)), styles["label_right"]),
        ]
    )
    table = Table(rows, colWidths=[PAGE_WIDTH - 70 * mm, 35 * mm, 35 * mm], repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), accent if design == "modern" else pale),
                ("BACKGROUND", (0, -1), (-1, -1), pale),
                ("LINEBELOW", (0, 0), (-1, 0), 1.2, accent),
                ("LINEBELOW", (0, 0), (-1, -2), 0.5, LINE_COLOR),
                ("LINEABOVE", (0, -1), (-1, -1), 1, TEXT_COLOR),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return table


def _event_date(event, value):
    """A stored UTC time as a date in the event's timezone, the day the order page shows."""
    return date_format(localtime(value, ZoneInfo(event.settings.timezone)), "SHORT_DATE_FORMAT")


INVOICE_CONFIG_FIELDS = (
    "generation_mode",
    "email_attachment",
    "language",
    "include_free",
    "show_payments",
    "numbering",
    "number_prefix",
    "counter_length",
    "issuer_name",
    "issuer_address",
    "issuer_vat_id",
    "issuer_tax_id",
    "require_billing_address",
    "require_vat_id",
    "introductory_text",
    "additional_text",
    "footer_text",
)
INVOICE_OVERRIDE_FIELDS = frozenset(
    {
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
    }
)


def invoice_settings_config(event, settings=None):
    if settings is None:
        settings = ExhibitionInvoiceSettings.objects.filter(event=event).first() or ExhibitionInvoiceSettings(
            event=event
        )
    return {field: getattr(settings, field) for field in INVOICE_CONFIG_FIELDS}


def invoice_is_eligible(order, config, *, force=False):
    if order.require_approval or order.status not in (ExhibitionOrderStatus.PAID, ExhibitionOrderStatus.PENDING):
        return False
    if not order.total and not config["include_free"] and not force:
        return False
    if force:
        return True
    mode = config["generation_mode"]
    return mode == "order" or (mode == "paid" and order.status == ExhibitionOrderStatus.PAID)


def can_download_order_invoice(order):
    if order.pk and ExhibitionInvoice.objects.filter(order=order).exists():
        return True
    return invoice_is_eligible(order, invoice_settings_config(order.event))


def issue_order_invoice(order, *, overrides=None, force=False, reject_existing=False, user=None):
    """Allocate one event-scoped number and PDF snapshot under an order/settings lock.

    Existing records are immutable, including after cancellation or refund. Custom issuance may
    request an explicit rejection instead of silently reusing an already-issued invoice.
    """
    with transaction.atomic():
        current = ExhibitionOrder.objects.select_for_update().get(pk=order.pk, event_id=order.event_id)
        existing = ExhibitionInvoice.objects.filter(order=current).first()
        if existing is not None:
            if reject_existing:
                raise ExhibitionOrderError(_("An invoice has already been issued for this order."))
            return existing
        config = invoice_settings_config(current.event)
        if not invoice_is_eligible(current, config, force=force):
            return None
        settings, _created = ExhibitionInvoiceSettings.objects.get_or_create(event=current.event)
        settings = ExhibitionInvoiceSettings.objects.select_for_update().get(pk=settings.pk)
        config = invoice_settings_config(current.event, settings)
        if not invoice_is_eligible(current, config, force=force):
            return None
        if force:
            # Required buyer details cannot be replaced by presentation overrides.
            # Read the saved order and current settings beneath both issuance locks.
            if config["require_billing_address"] and not (current.billing_address or "").strip():
                raise ExhibitionOrderError(_("Please enter a billing address."))
            if config["require_vat_id"] and not (current.vat_id or "").strip():
                raise ExhibitionOrderError(_("Please enter a VAT ID."))
        default_template = ExhibitionInvoiceTemplate.objects.filter(event=current.event, is_default=True).first()
        if default_template:
            config.update(
                {k: value for k, value in default_template.configuration.items() if k in INVOICE_OVERRIDE_FIELDS}
            )
        if overrides:
            config.update({k: value for k, value in overrides.items() if k in INVOICE_OVERRIDE_FIELDS})
        prefix = config["number_prefix"]
        if config["numbering"] == "sequential":
            counter = settings.next_number
            number = f"{prefix}{counter:0{config['counter_length']}d}"
            while ExhibitionInvoice.objects.filter(event=current.event, number=number).exists():
                counter += 1
                number = f"{prefix}{counter:0{config['counter_length']}d}"
            settings.next_number = counter + 1
            settings.save(update_fields=["next_number"])
        else:
            number = f"{prefix}{current.code}"
            if ExhibitionInvoice.objects.filter(event=current.event, number=number).exists():
                # A prior numbering mode may have consumed a code-shaped number.
                # Reserve a suffix rather than issuing colliding references.
                counter = 2
                while ExhibitionInvoice.objects.filter(event=current.event, number=f"{number}-{counter}").exists():
                    counter += 1
                number = f"{number}-{counter}"
        invoice = ExhibitionInvoice.objects.create(
            event=current.event,
            order=current,
            number=number,
            pdf=render_order_invoice_pdf(current, config=config, number=number),
            email_attachment=config["email_attachment"],
        )
        current.log_action(LOG_ORDER_INVOICE_ISSUED, data={"number": invoice.number}, user=user)
        return invoice


def schedule_order_invoice(order):
    # Payment state must not roll back if a PDF renderer fails; the eligible
    # order can retry issuance when downloaded or its email is sent.
    order_pk = order.pk

    def issue():
        current = ExhibitionOrder.objects.filter(pk=order_pk).first()
        if current is not None:
            issue_order_invoice(current)

    transaction.on_commit(issue, robust=True)


def render_order_invoice_pdf(order: ExhibitionOrder, *, config=None, number=None) -> bytes:
    """Pure rendering for previews or first issuance, using only Exhibition invoice settings."""
    if config is None:
        config = invoice_settings_config(order.event)
    language = config["language"]
    if language == "__user__":
        language = getattr(order, "invoice_language", "") or order.event.settings.locale
    with override(language):
        return _render_pdf(order, config, number or f"{config['number_prefix']}{order.code}")


def _render_pdf(order, config, number):
    register_fonts()
    design = invoice_design(config.get("design"))
    theme = INVOICE_DESIGNS[design]
    styles = _styles(design)
    event = order.event
    heading = config.get("heading") or _("Invoice")
    details = [f"<b>{escape(_('Invoice number'))}:</b> {escape(number)}"]
    details.append(f"<b>{escape(_('Order code'))}:</b> {escape(order.code)}")
    details.append(f"<b>{escape(_('Order date'))}:</b> {escape(_event_date(event, order.created))}")
    if config["show_payments"]:
        if order.payment_date:
            details.append(f"<b>{escape(_('Payment date'))}:</b> {escape(_event_date(event, order.payment_date))}")
        provider = event.get_payment_providers().get(order.payment_provider)
        if provider:
            details.append(f"<b>{escape(_('Payment method'))}:</b> {escape(str(provider.public_name))}")
        if order.payment_reference:
            details.append(f"<b>{escape(_('Payment reference'))}:</b> {escape(order.payment_reference)}")
    issuer = Paragraph(_issuer(order, config), styles["body"])
    buyer = [Paragraph(f"<b>{escape(_('Bill to'))}</b>", styles["body"]), Paragraph(_bill_to(order), styles["body"])]
    meta = Paragraph("<br/>".join(details), styles["body"])
    title = Paragraph(escape(str(heading)), styles["title"])
    if design == "classic":
        story = [_borderless([[issuer, [title, meta]]], [PAGE_WIDTH / 2] * 2), Spacer(1, 10 * mm), *buyer]
    elif design == "modern":
        story = [
            title,
            Spacer(1, 3 * mm),
            meta,
            Spacer(1, 8 * mm),
            _borderless([[issuer, buyer]], [PAGE_WIDTH / 2] * 2),
        ]
    elif design == "heritage":
        story = [
            Paragraph(escape(str(heading)), styles["center_title"]),
            Spacer(1, 5 * mm),
            _borderless([[issuer, meta]], [PAGE_WIDTH / 2] * 2),
            Spacer(1, 8 * mm),
            *buyer,
        ]
    else:
        story = [
            _borderless([[title, issuer]], [PAGE_WIDTH / 2] * 2),
            Spacer(1, 9 * mm),
            _borderless([[buyer, meta]], [PAGE_WIDTH / 2] * 2),
        ]
    story.append(Spacer(1, 8 * mm))
    if config["introductory_text"]:
        story += [Paragraph(_lines(config["introductory_text"]), styles["body"]), Spacer(1, 4 * mm)]
    selection = config.get("optional_fields", [])
    optional_rows = (
        (
            resolve_optional_invoice_fields(order, selection)
            if getattr(order, "pk", None)
            else preview_optional_invoice_fields(event, selection)
        )
        if selection
        else []
    )
    if optional_rows:
        story.append(Paragraph(escape(_("Additional details")), styles["label"]))
        for label, value in optional_rows:
            story.append(Paragraph(f"<b>{escape(label)}:</b> {_lines(value)}", styles["body"]))
        story.append(Spacer(1, 6 * mm))
    story.append(_items(order, styles, design))
    if config["show_payments"]:
        summary = (
            refund_summary(order)
            if getattr(order, "pk", None)
            else {
                "paid": order.total if order.payment_date else Decimal("0.00"),
                "refunded": Decimal("0.00"),
                "net_paid": order.total if order.payment_date else Decimal("0.00"),
            }
        )
        rows = [
            (_("Paid"), summary["paid"]),
            (_("Refunded"), summary["refunded"]),
            (_("Net paid"), summary["net_paid"]),
        ]
        story += [Spacer(1, 5 * mm)]
        for label, amount in rows:
            story.append(Paragraph(escape(f"{label}: {money_filter(amount, order.currency)}"), styles["body"]))
    for field in ("additional_text", "footer_text"):
        if config[field]:
            story += [Spacer(1, 7 * mm), Paragraph(_lines(config[field]), styles["body"])]

    output = BytesIO()
    doc = BaseDocTemplate(
        output,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=f"{heading} {number}",
        author=str(config["issuer_name"] or event.organizer.name),
    )
    frame = Frame(
        doc.leftMargin,
        doc.bottomMargin,
        doc.width,
        doc.height,
        leftPadding=0,
        rightPadding=0,
        topPadding=0,
        bottomPadding=0,
    )

    def page_decoration(canvas, document):
        width, height = document.pagesize
        canvas.saveState()
        accent = colors.HexColor(theme["accent"])
        canvas.setStrokeColor(accent)
        canvas.setFillColor(accent)
        if design == "modern":
            canvas.rect(0, height - 9 * mm, width, 9 * mm, stroke=0, fill=1)
        elif design == "heritage":
            canvas.setStrokeColor(colors.HexColor("#b08a4a"))
            canvas.setLineWidth(0.9)
            canvas.rect(10 * mm, 10 * mm, width - 20 * mm, height - 20 * mm, stroke=1, fill=0)
            canvas.setStrokeColor(accent)
            canvas.rect(12 * mm, 12 * mm, width - 24 * mm, height - 24 * mm, stroke=1, fill=0)
        elif design == "minimal":
            canvas.rect(0, 0, 4 * mm, height, stroke=0, fill=1)
        else:
            canvas.setLineWidth(2)
            canvas.line(doc.leftMargin, height - 12 * mm, width - doc.rightMargin, height - 12 * mm)
        canvas.setFont("OpenSans", 8)
        canvas.setFillColor(accent)
        canvas.drawRightString(width - doc.rightMargin, 14 * mm, str(document.page))
        canvas.restoreState()

    doc.addPageTemplates([PageTemplate(id="invoice", frames=[frame], onPage=page_decoration)])
    doc.build(story)
    return output.getvalue()


def render_invoice_template_preview(event, *, config=None):
    """Synthetic sample for organizer previews; no persisted order or invoice number is consumed."""
    config = config if config is not None else invoice_settings_config(event)
    sample = SimpleNamespace(
        pk=None,
        event=event,
        code="SAMPLE",
        created=timezone.now(),
        payment_date=timezone.now(),
        payment_provider="",
        payment_reference="SAMPLE-REF",
        organization_name="Example Company",
        name="Example Buyer",
        email="buyer@example.invalid",
        phone="",
        billing_address="Example Street 1",
        vat_id="",
        total=Decimal("100.00"),
        currency=get_exhibition_currency(event),
        invoice_language=event.settings.locale,
        positions=SimpleNamespace(
            all=lambda: [
                SimpleNamespace(
                    localized_name=str(_("Sample exhibition product")), includes_booth=True, price=Decimal("100.00")
                )
            ]
        ),
    )
    return render_order_invoice_pdf(sample, config=config, number="PREVIEW")


def invoice_response(order: ExhibitionOrder) -> HttpResponse:
    """Serve only a persisted invoice; never regenerate an issued document."""
    invoice = issue_order_invoice(order)
    if invoice is None:
        raise ExhibitionOrderError(_("An invoice is not available for this order."))
    response = HttpResponse(bytes(invoice.pdf), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="invoice-{invoice.number}.pdf"'
    return response
