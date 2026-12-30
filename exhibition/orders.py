from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import gettext as _
from eventyay.base.decimal import round_decimal
from eventyay.base.templatetags.money import money_filter
from i18nfield.strings import LazyI18nString

from . import mail
from .models import (
    LOG_ORDER_PLACED,
    ExhibitionOrder,
    ExhibitionOrderError,
    ExhibitionOrderLimitError,
    ExhibitionOrderPosition,
    ExhibitionOrderStateError,
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitionProductVariation,
    ExhibitionWaitingListEntry,
    ExhibitionWaitingListException,
    exhibition_display_net_prices,
    exhibition_general_settings,
    get_exhibition_currency,
    lock_exhibition_currency,
    order_size_error,
    reserve_quota_capacity,
)
from .waitinglist import active_invite_for_code, trigger_assignment

# Bank transfer used to be offered too; eventyay removed that provider (fossasia/eventyay#7936), so orders
# still stored with it can only move on to a method listed here.
SUPPORTED_PAYMENT_PROVIDERS = ("manual", "stripe")
FREE_PAYMENT_PROVIDER = "free"


def usable_payment_providers(event, total=None, *, currency=None):
    """The event's enabled payment methods that exhibition orders can be paid with."""
    from .stripe_payments import STRIPE_PROVIDER, stripe_provider_usable

    return {
        identifier: provider
        for identifier, provider in event.get_payment_providers().items()
        if identifier in SUPPORTED_PAYMENT_PROVIDERS
        and provider.is_enabled
        and (identifier != STRIPE_PROVIDER or stripe_provider_usable(provider, total, currency=currency))
    }


def payment_method_names(event):
    """The display name of every payment method an exhibition order can carry, keyed by identifier."""
    names = {identifier: str(provider.verbose_name) for identifier, provider in event.get_payment_providers().items()}
    names[FREE_PAYMENT_PROVIDER] = _("Free")
    return names


def paid_products_lack_payment_method(event):
    """Whether selectable active products or variations cost money while no payment method is enabled."""
    if usable_payment_providers(event):
        return False
    has_active_variations = ExhibitionProductVariation.objects.filter(product=OuterRef("pk"), active=True)
    open_free_price = Q(free_price=True) & (Q(free_price_max__isnull=True) | Q(free_price_max__gt=0))
    if ExhibitionProduct.objects.filter(event=event, active=True).filter(open_free_price).exists():
        return True
    if (
        ExhibitionProduct.objects.filter(event=event, active=True, price__gt=0)
        .filter(~Exists(has_active_variations))
        .exists()
    ):
        return True
    return (
        ExhibitionProductVariation.objects.filter(product__event=event, product__active=True, active=True)
        .annotate(effective_price=Coalesce("price", F("product__price")))
        .filter(effective_price__gt=0)
        .exists()
    )


def payment_instructions(exhibition_order):
    """How to pay a pending order, as plain text from its payment method's settings."""
    if exhibition_order.status != ExhibitionOrderStatus.PENDING or exhibition_order.require_approval:
        return ""
    if exhibition_order.payment_provider == "stripe":
        return _("Open your order page to complete payment securely with Stripe.")
    provider = exhibition_order.event.get_payment_providers().get(exhibition_order.payment_provider)
    if provider is None:
        return ""
    instructions = str(provider.settings.get("email_instructions", as_type=LazyI18nString) or "")
    return instructions.format_map(
        defaultdict(
            str,
            order=exhibition_order.code,
            amount=exhibition_order.total,
            currency=exhibition_order.currency,
            amount_with_currency=money_filter(exhibition_order.total, exhibition_order.currency),
        )
    )


def send_order_email(order, *, user=None, role=None):
    """Email the buyer after commit: paid confirmation, approval-needed, or payment instructions."""
    if role is None:
        if order.status == ExhibitionOrderStatus.PAID:
            role = mail.ORDER_PAID
        elif order.require_approval:
            role = mail.ORDER_PLACED_REQUIRE_APPROVAL
        else:
            role = mail.ORDER_PLACED
    transaction.on_commit(
        lambda: mail.queue_order_email(order.event, order, role, send_now=True, requestor=user),
        robust=True,
    )


def resolve_public_addon_list(products, addon_list):
    """Validate public add-on selections against current rules and recalculate prices.

    Organiser-placed orders skip this via ``check_availability=False``.
    """
    by_base = defaultdict(list)
    for base_idx, addon_prod, _price in addon_list:
        by_base[base_idx].append(addon_prod)

    resolved = []
    for base_idx, product in enumerate(products):
        selected = by_base.get(base_idx, [])
        rules = list(product.addons.select_related("addon_category").order_by("position", "id"))
        remaining = list(selected)
        for rule in rules:
            matching = [p for p in remaining if p.category_id == rule.addon_category_id]
            count = len(matching)
            if count < rule.min_count or count > rule.max_count:
                raise ExhibitionOrderError("Add-on selection does not match the current product rules.")
            if not rule.multi_allowed and len({p.pk for p in matching}) != count:
                raise ExhibitionOrderError("Add-on selection does not match the current product rules.")
            for addon_prod in matching:
                price = Decimal("0.00") if rule.price_included else addon_prod.price
                resolved.append((base_idx, addon_prod, price))
            remaining = [p for p in remaining if p.category_id != rule.addon_category_id]
        if remaining:
            raise ExhibitionOrderError("Add-on selection does not match the current product rules.")

    for base_idx in by_base:
        if base_idx < 0 or base_idx >= len(products):
            raise ExhibitionOrderError("Add-on selection does not match the current product rules.")

    return resolved


def order_limit_errors(products):
    """The min/max per order rules that a list of products, repeated once per unit, breaks."""
    counts = Counter(products)
    return [str(error) for product, count in counts.items() if (error := product.order_limit_error(count))]


def normalize_order_items(products, variations=None):
    """Turn products plus an optional parallel variations list into ``(product, variation)`` pairs."""
    products = list(products)
    if variations is None:
        variations = [None] * len(products)
    else:
        variations = list(variations)
    if len(variations) != len(products):
        raise ExhibitionOrderError("Each product needs a matching variation selection.")
    items = []
    for product, variation in zip(products, variations, strict=True):
        if variation is not None and not isinstance(variation, ExhibitionProductVariation):
            raise ExhibitionOrderError("Invalid variation selection.")
        if variation is not None and variation.product_id != product.pk:
            raise ExhibitionOrderError("Variation does not belong to the selected product.")
        if product.has_variations:
            if variation is None or not variation.active:
                raise ExhibitionOrderError(f"Please choose a variation for {product}.")
        elif variation is not None:
            raise ExhibitionOrderError(f"{product} has no variations.")
        items.append((product, variation))
    return items


def place_exhibition_order(
    event,
    products,
    *,
    variations=None,
    prices=None,
    price_basis=None,
    expected_total=None,
    addons=None,
    name,
    email,
    organization_name="",
    phone="",
    website="",
    billing_address="",
    vat_id="",
    order_form=None,
    payment_provider="",
    user=None,
    check_availability=True,
    paid=False,
    payment_reference="",
    waiting_invite_code=None,
    expected_currency=None,
):
    """Place an order at current prices; organisers skip the sale checks and may book it as paid, quotas still apply."""
    settings_obj = exhibition_general_settings(event)
    if check_availability and not settings_obj.web_sales_open:
        raise ExhibitionOrderError(_("Exhibition products are not currently on sale."))
    if not check_availability and not settings_obj.organizer_sales_enabled:
        raise ExhibitionOrderError(_("Organizer-created exhibition orders are disabled."))
    currency = get_exhibition_currency(event)
    if expected_currency is not None and expected_currency != currency:
        raise ExhibitionOrderError(_("The exhibition currency has changed. Please review your selection."))
    items = normalize_order_items(products, variations)
    if not items:
        raise ExhibitionOrderError("An order needs at least one product.")
    if order_form is not None and not order_form.is_valid():
        raise ExhibitionOrderError("The order form has errors.")

    if prices is None:
        prices = [None] * len(items)
    else:
        prices = list(prices)
    if len(prices) != len(items):
        raise ExhibitionOrderError("Each product needs a matching price.")

    addon_list = list(addons or [])
    products = [product for product, _variation in items]
    waiting_invite = active_invite_for_code(event, waiting_invite_code) if waiting_invite_code else None
    if waiting_invite_code and waiting_invite is None:
        raise ExhibitionOrderError("The waiting-list invite is invalid or has expired.")
    if waiting_invite and waiting_invite.product_id not in {product.pk for product in products}:
        raise ExhibitionOrderError("The waiting-list invite does not match the selected products.")

    now = timezone.now()
    if price_basis is None:
        price_basis = "net" if exhibition_display_net_prices(event) else "gross"
    if price_basis not in ("auto", "net", "gross"):
        raise ExhibitionOrderError(_("Please enter a valid price."))
    base_prices = []
    for (product, variation), custom_price in zip(items, prices, strict=True):
        if product.event_id != event.pk or (check_availability and not product.is_available(now)):
            raise ExhibitionOrderError(f"{product} is not on sale.")
        if variation is not None and variation.product_id != product.pk:
            raise ExhibitionOrderError("Variation does not belong to the selected product.")
        if variation is not None and check_availability and not variation.is_available(now):
            raise ExhibitionOrderError(f"{product} – {variation} is not on sale.")
        product.validate_tax_rule()
        if check_availability:
            resolved = product.resolve_custom_price(
                custom_price, validate_bounds=True, variation=variation, price_basis=price_basis, currency=currency
            )
            basis = price_basis if product.free_price else "auto"
        elif custom_price is not None and custom_price != "":
            if not isinstance(custom_price, Decimal):
                try:
                    parsed_price = Decimal(str(custom_price).replace(",", ".").strip())
                except (InvalidOperation, ValueError) as exc:
                    raise ExhibitionOrderError(_("Please enter a valid price.")) from exc
            else:
                parsed_price = custom_price
            if not parsed_price.is_finite() or parsed_price < 0:
                raise ExhibitionOrderError(_("Please enter a valid price."))
            # Ticket organizer price overrides are gross, regardless of public display mode.
            resolved = parsed_price if product.tax_rule_id else round_decimal(parsed_price, currency)
            basis = "gross"
        else:
            resolved = variation.display_price if variation is not None else product.price
            basis = "auto"
        base_prices.append(product.calculate_tax(resolved, base_price_is=basis, currency=currency))

    for _base_idx, addon_prod, _price in addon_list:
        if addon_prod.event_id != event.pk or (check_availability and not addon_prod.is_available(now)):
            raise ExhibitionOrderError(f"{addon_prod} is not on sale.")

    if check_availability:
        addon_list = resolve_public_addon_list(products, addon_list)

    all_items = items + [(addon_prod, None) for _base_idx, addon_prod, _price in addon_list]
    limit_errors = order_limit_errors([product for product, _variation in all_items])
    size_error = order_size_error(len(items), addon_count=len(addon_list), apply_platform_limit=check_availability)
    if size_error:
        limit_errors.insert(0, str(size_error))
    if limit_errors:
        raise ExhibitionOrderLimitError(" ".join(limit_errors))
    for _base_idx, product, _price in addon_list:
        product.validate_tax_rule()
    addon_prices = [product.calculate_tax(price, currency=currency) for _, product, price in addon_list]
    total = sum((price.gross for price in base_prices + addon_prices), Decimal("0.00"))
    if expected_total is not None and expected_total != total:
        raise ExhibitionOrderError(_("Prices have changed. Please review your order again before confirming."))
    # Organiser-created paid orders bypass approval; public and unpaid bookings do not.
    needs_approval = (not paid) and any(product.require_approval for product, _variation in all_items)
    providers = usable_payment_providers(event, total, currency=currency)

    # Paid approval-gated orders skip choosing a method at checkout, but a usable method must
    # still exist so the buyer can pay after approval.
    if check_availability and total and not providers:
        raise ExhibitionOrderError("The payment method is not available for this event.")
    if check_availability and total and not needs_approval and payment_provider not in providers:
        raise ExhibitionOrderError("The payment method is not available for this event.")

    with transaction.atomic():
        current_currency = lock_exhibition_currency(event).currency
        if currency != current_currency:
            raise ExhibitionOrderError(_("The exhibition currency has changed. Please review your selection."))
        # General saves acquire the settings row first, then this currency
        # lock. Re-read availability after the wait, without taking a settings
        # lock in the opposite order. Existing-order payments are unaffected.
        settings_obj = exhibition_general_settings(event)
        if check_availability and not settings_obj.web_sales_open:
            raise ExhibitionOrderError(_("Exhibition products are not currently on sale."))
        if not check_availability and not settings_obj.organizer_sales_enabled:
            raise ExhibitionOrderError(_("Organizer-created exhibition orders are disabled."))
        # Re-load the invite under the same transaction as quota locks so a second
        # concurrent checkout cannot redeem a stale in-memory invite.
        if waiting_invite is not None:
            submitted_code = waiting_invite_code
            waiting_invite = (
                ExhibitionWaitingListEntry.objects.select_for_update()
                .filter(
                    pk=waiting_invite.pk,
                    invite_code=submitted_code,
                    invite_redeemed_at__isnull=True,
                    invite_valid_until__gt=timezone.now(),
                )
                .select_related("product")
                .first()
            )
            if waiting_invite is None:
                raise ExhibitionOrderError("The waiting-list invite is invalid or has expired.")
        reserve_quota_capacity(all_items, ignore_invite=waiting_invite)
        order = ExhibitionOrder.objects.create(
            event=event,
            organization_name=organization_name,
            name=name,
            email=email,
            phone=phone,
            website=website,
            billing_address=billing_address,
            vat_id=vat_id,
            total=total,
            currency=currency,
            payment_provider=payment_provider if total and not needs_approval else "",
            require_approval=needs_approval,
            expires=(
                now + timedelta(days=event.settings.get("payment_term_days", as_type=int))
                if total and not paid and not needs_approval
                else None
            ),
        )
        base_positions = ExhibitionOrderPosition.objects.bulk_create(
            [
                ExhibitionOrderPosition.for_product(order, product, variation=variation, taxed_price=taxed_price)
                for (product, variation), taxed_price in zip(items, base_prices, strict=True)
            ]
        )
        addon_positions = []
        for (a_base_idx, addon_product, _price), taxed_price in zip(addon_list, addon_prices, strict=True):
            if a_base_idx < 0 or a_base_idx >= len(base_positions):
                raise ExhibitionOrderError("Add-on selection does not match the current product rules.")
            addon_positions.append(
                ExhibitionOrderPosition.for_product(
                    order,
                    addon_product,
                    addon_to=base_positions[a_base_idx],
                    taxed_price=taxed_price,
                )
            )
        if addon_positions:
            ExhibitionOrderPosition.objects.bulk_create(addon_positions)

        if order_form is not None:
            order_form.save_exhibition_questions(order)
        order.log_action(
            LOG_ORDER_PLACED,
            data={
                "total": str(total),
                "products": [product.pk for product, _variation in all_items],
                "variations": [variation.pk if variation else None for _product, variation in all_items],
                "require_approval": needs_approval,
            },
            user=user,
        )
        if waiting_invite is not None:
            try:
                waiting_invite.mark_redeemed(order)
            except ExhibitionWaitingListException as exc:
                raise ExhibitionOrderError(str(exc)) from exc
        if needs_approval:
            pass
        elif not total:
            order.mark_paid(provider=FREE_PAYMENT_PROVIDER, user=user)
        elif paid:
            order.mark_paid(provider=payment_provider, reference=payment_reference, user=user)
    return order


def expire_overdue_orders(now=None):
    """Expire pending orders whose payment term has passed and return how many were expired."""
    overdue = ExhibitionOrder.objects.filter(
        status=ExhibitionOrderStatus.PENDING,
        require_approval=False,
        expires__lt=now or timezone.now(),
    ).select_related("event")
    expired = 0
    events = set()
    for order in overdue:
        try:
            order.expire()
        except ExhibitionOrderStateError:
            continue
        expired += 1
        events.add(order.event_id)
    for event_id in events:
        from eventyay.base.models import Event

        try:
            trigger_assignment(Event.objects.get(pk=event_id))
        except Event.DoesNotExist:
            continue
    return expired
