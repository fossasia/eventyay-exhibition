import uuid
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.datastructures import MultiValueDict
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import TemplateView
from eventyay.control.forms import ExtFileField
from eventyay.helpers.daterange import format_variation_sales_date

from .forms import ExhibitionOrderForm
from .invoice import invoice_response
from .models import (
    MAX_UNITS_PER_ORDER,
    ExhibitionOrder,
    ExhibitionOrderError,
    ExhibitionOrderLimitError,
    ExhibitionOrderStateError,
    ExhibitionOrderStatus,
    ExhibitionProduct,
    ExhibitionProductVariation,
    ExhibitionQuotaCache,
    ExhibitionQuotaExceeded,
    ExhibitionStripeCheckoutState,
    exhibition_display_net_prices,
    exhibition_general_settings,
    get_exhibition_currency,
    group_tax_amounts,
    order_size_error,
    platform_order_limit,
)
from .orders import (
    order_limit_errors,
    payment_instructions,
    place_exhibition_order,
    send_order_email,
    usable_payment_providers,
)
from .refunds import refund_summary
from .stripe_payments import (
    STRIPE_PROVIDER,
    StripeCardDeclined,
    StripeCheckoutError,
    card_public_config,
    reconcile_order_checkout,
    start_card_payment,
    start_checkout,
    valid_payment_method_id,
)
from .waitinglist import active_invite_for_code, waiting_list_enabled

QUANTITY_FIELD_PREFIX = "quantity_"
VARIATION_QUANTITY_FIELD_PREFIX = "variation_quantity_"


def checkout_session_key(event):
    return f"exhibition_checkout_{event.pk}"


def cart_price_basis(cart):
    # Previously stored cart amounts used the configured price basis.
    basis = cart.get("price_basis", "auto")
    return basis if basis in ("auto", "net", "gross") else "auto"


def shop_products(event, *, waiting_invite=None):
    """The exhibition products on sale now, in sales order, with sales-window state and quota capacity."""
    now_dt = timezone.now()
    event_tz = ZoneInfo(event.settings.timezone or event.timezone or "UTC")
    current_year = now_dt.astimezone(event_tz).year
    products = list(
        ExhibitionProduct.objects.filter(event=event)
        .available(now_dt)
        .exclude(category__is_addon=True)
        .in_sales_order()
        .select_related("category", "tax_rule")
        .prefetch_related("variations")
    )
    quota_cache = ExhibitionQuotaCache(event)
    order_limit = platform_order_limit()
    list_enabled = waiting_list_enabled(event)
    visible_products = []
    for product in products:
        product.event = event
        all_active = [variation for variation in product.variations.all() if variation.active]
        if all_active:
            # Keep ended rows in product.variations for previous-sellout lookups, while hiding them from buyers.
            variations = [
                variation
                for variation in all_active
                if not variation.available_until or variation.available_until >= now_dt
            ]
            if not variations:
                continue

            phase_years = {current_year}
            for variation in variations:
                if variation.available_from:
                    phase_years.add(variation.available_from.astimezone(event_tz).year)
                if variation.available_until:
                    local_until = variation.available_until.astimezone(event_tz)
                    if local_until.hour == 0 and local_until.minute == 0:
                        phase_years.add((local_until.date() - timedelta(days=1)).year)
                    else:
                        phase_years.add(local_until.year)
            include_year = len(phase_years) > 1

            for variation in variations:
                variation.product = product
                variation.remaining = variation.remaining_capacity(quota_cache)
                variation.sold_out = variation.remaining == 0
                if variation.available_from and variation.available_from > now_dt:
                    variation.sales_state = "active" if variation._opened_early_by_sellout(quota_cache) else "upcoming"
                else:
                    variation.sales_state = "active"
                if variation.sales_state == "active" and variation.sold_out:
                    variation.sales_state = "sold_out"

                if variation.sales_state == "active" and variation.available_until:
                    variation.sales_date_display = format_variation_sales_date(
                        variation.available_until, event_tz, until=True, include_year=include_year
                    )
                elif variation.sales_state == "upcoming" and variation.available_from:
                    variation.sales_date_display = format_variation_sales_date(
                        variation.available_from, event_tz, until=False, include_year=include_year
                    )
                else:
                    variation.sales_date_display = None

                variation.display_original_price = product.original_price_for_display(variation.shop_price, variation)
                variation.max_quantity = min(
                    limit
                    for limit in (product.effective_max_per_order, order_limit, variation.remaining)
                    if limit is not None
                )

            # Headline range uses current phases (including sold out) and excludes upcoming unless nothing else exists.
            price_vars = [variation for variation in variations if variation.sales_state != "upcoming"] or variations
            prices = [variation.shop_price for variation in price_vars]
            product.shop_variations = variations
            product.min_price = min(prices)
            product.max_price = max(prices)
            product.sold_out = all(variation.sold_out for variation in variations)
            product.remaining = None
            product.show_waiting_list = False
        else:
            product.shop_variations = []
            product.remaining = product.remaining_capacity(quota_cache)
            product.display_original_price = product.original_price_for_display(product.shop_price)
            # A product whose quota cannot cover its minimum per order can never be ordered.
            product.sold_out = not product.can_cover_smallest_order(product.remaining)
            if waiting_invite and waiting_invite.product_id == product.pk and waiting_invite.has_active_invite:
                product.sold_out = False
                product.waiting_invite = waiting_invite
            product.show_waiting_list = bool(
                product.sold_out and list_enabled and product.allow_waitinglist and product.is_available()
            )
            product.max_quantity = min(
                limit
                for limit in (product.effective_max_per_order, order_limit, product.remaining)
                if limit is not None
            )
        visible_products.append(product)
    return visible_products


def group_by_category(products):
    groups = []
    for product in products:
        if groups and groups[-1][0] == product.category:
            groups[-1][1].append(product)
        else:
            groups.append((product.category, [product]))
    return groups


def shop_url(event, name="shop", **kwargs):
    return reverse(
        f"plugins:exhibition:{name}",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, **kwargs},
    )


def answer_text(value):
    """A submitted custom field value as the buyer reads it back on the summary."""
    if value is True:
        return _("Yes")
    if isinstance(value, UploadedFile):
        return value.name
    if hasattr(value, "__iter__") and not isinstance(value, str):
        return ", ".join(str(item) for item in value)
    return str(value)


def packages_url(event):
    """Where buyers pick packages: the call for exhibitors page, at its package list."""
    return shop_url(event, "public_call") + "#exhibition-packages"


def delete_checkout_files(files):
    for info in files.values():
        default_storage.delete(info["path"])


class ShopIndexView(View):
    """Starts the checkout with the packages picked on the call for exhibitors page."""

    def dispatch(self, request, *args, **kwargs):
        self.general_settings = exhibition_general_settings(request.event)
        if not self.general_settings.web_sales_open:
            messages.error(request, _("Exhibition products are not currently on sale."))
            return redirect(packages_url(request.event))
        return super().dispatch(request, *args, **kwargs)

    @cached_property
    def waiting_invite(self):
        code = self.request.GET.get("waiting_invite") or self.request.POST.get("waiting_invite")
        return active_invite_for_code(self.request.event, code)

    @cached_property
    def products(self):
        return shop_products(self.request.event, waiting_invite=self.waiting_invite)

    def get(self, request, *args, **kwargs):
        invite = self.waiting_invite
        if invite:
            key = checkout_session_key(request.event)
            cart = request.session.get(key, {})
            # The invite reserves the product's smallest possible order, so start with that many.
            units = min(invite.product.smallest_order, MAX_UNITS_PER_ORDER)
            cart["products"] = [invite.product_id] * units
            cart["currency"] = get_exhibition_currency(request.event)
            # The invite replaces the cart, so drop variations and chosen prices from an earlier selection.
            cart["variations"] = [None] * units
            cart.pop("prices", None)
            cart.pop("price_basis", None)
            cart["waiting_invite"] = invite.invite_code
            cart.pop("addons", None)
            request.session[key] = cart
            messages.success(
                request,
                _("Your waiting-list invite for {product} has been applied. Please complete checkout.").format(
                    product=invite.product
                ),
            )
            if invite.product.addons.exists():
                return redirect(shop_url(request.event, "shop.checkout.addons"))
            return redirect(shop_url(request.event, "shop.checkout.details"))
        if request.GET.get("checkout") == "1":
            cart = request.session.get(checkout_session_key(request.event), {})
            if cart.get("products"):
                if ExhibitionProduct.objects.filter(
                    event=request.event, pk__in=cart["products"], addons__isnull=False
                ).exists():
                    return redirect(shop_url(request.event, "shop.checkout.addons"))
                return redirect(shop_url(request.event, "shop.checkout.details"))
        return redirect(packages_url(request.event))

    def post(self, request, *args, **kwargs):
        on_sale = {str(product.pk): product for product in self.products}
        variations_by_id = {
            str(variation.pk): (product, variation)
            for product in self.products
            for variation in getattr(product, "shop_variations", [])
        }
        product_counts = Counter(request.POST.getlist("product"))
        variation_counts = Counter(request.POST.getlist("variation"))
        for key, value in request.POST.items():
            if key.startswith(VARIATION_QUANTITY_FIELD_PREFIX):
                counts, pk = variation_counts, key.removeprefix(VARIATION_QUANTITY_FIELD_PREFIX)
            elif key.startswith(QUANTITY_FIELD_PREFIX):
                counts, pk = product_counts, key.removeprefix(QUANTITY_FIELD_PREFIX)
            else:
                continue
            if not value.strip():
                continue
            try:
                quantity = int(value)
            except ValueError:
                quantity = -1
            if quantity < 0:
                messages.error(request, _("Please enter a valid quantity."))
                return redirect(packages_url(request.event))
            counts[pk] += quantity

        chosen = []
        for pk, count in product_counts.items():
            if not count:
                continue
            product = on_sale.get(pk)
            if product is None:
                messages.error(request, _("One of the selected products is no longer on sale."))
                return redirect(packages_url(request.event))
            if product.has_variations:
                messages.error(request, _("Please choose a variation for {product}.").format(product=product))
                return redirect(packages_url(request.event))
            chosen.append((product, None, count))
        for pk, count in variation_counts.items():
            if not count:
                continue
            item = variations_by_id.get(pk)
            if item is None:
                messages.error(request, _("One of the selected products is no longer on sale."))
                return redirect(packages_url(request.event))
            product, variation = item
            if variation.sales_state == "upcoming":
                messages.error(
                    request,
                    _("{products} is not yet on sale.").format(products=f"{product} – {variation}"),
                )
                return redirect(packages_url(request.event))
            if (
                variation.sold_out
                or variation.sales_state != "active"
                or (variation.remaining is not None and count > variation.remaining)
            ):
                messages.error(
                    request,
                    _("{products} is sold out.").format(products=f"{product} – {variation}"),
                )
                return redirect(packages_url(request.event))
            chosen.append((product, variation, count))

        if not chosen:
            messages.error(request, _("Please select at least one product."))
            return redirect(packages_url(request.event))
        sold_out = [
            product
            for product, variation, count in chosen
            if variation is None
            and (
                product.sold_out
                or (
                    product.remaining is not None
                    and count > product.remaining
                    and not getattr(product, "waiting_invite", None)
                )
            )
        ]
        if sold_out:
            messages.error(
                request,
                _("{products} is sold out.").format(products=", ".join(str(product) for product in sold_out)),
            )
            return redirect(packages_url(request.event))
        currency = get_exhibition_currency(request.event)
        if request.POST.get("currency") != currency:
            messages.error(request, _("The exhibition currency has changed. Please review your selection."))
            return redirect(packages_url(request.event))
        units_per_product = Counter()
        for product, _variation, count in chosen:
            units_per_product[product] += count
        # A product can also come in as an add-on of another package, so when the add-on step follows,
        # it checks the minimum against the whole order. The maximum is checked here, before expanding units.
        has_addon_step = any(product.addons.exists() for product in units_per_product)
        limit_errors = [
            error
            for product, count in units_per_product.items()
            if (count > product.effective_max_per_order or not has_addon_step)
            and (error := product.order_limit_error(count))
        ]
        if size_error := order_size_error(units_per_product.total()):
            limit_errors.insert(0, size_error)
        if limit_errors:
            for error in limit_errors:
                messages.error(request, error)
            return redirect(packages_url(request.event))
        chosen_products = []
        chosen_variations = []
        chosen_prices = []
        price_basis = "net" if exhibition_display_net_prices(request.event) else "gross"
        # Old open forms must never reinterpret an amount from one display basis as another.
        if any(p.free_price and p.tax_rule_id for p, _, _ in chosen):
            if request.POST.get("price_basis") != price_basis:
                messages.error(request, _("Prices have changed. Please review your selection again."))
                return redirect(packages_url(request.event))
        for product, variation, count in chosen:
            price_key = f"price_{product.pk}_{variation.pk}" if variation else f"price_{product.pk}"
            raw_price = request.POST.get(price_key, "") if product.free_price else None
            try:
                product.validate_tax_rule()
                unit_price = product.resolve_custom_price(
                    raw_price, validate_bounds=True, variation=variation, price_basis=price_basis, currency=currency
                )
            except ExhibitionOrderError as exc:
                messages.error(request, str(exc))
                return redirect(packages_url(request.event))
            chosen_products += [product] * count
            chosen_variations += [variation] * count
            chosen_prices += [unit_price] * count
        key = checkout_session_key(request.event)
        cart = request.session.get(key, {})
        cart["products"] = [product.pk for product in chosen_products]
        cart["currency"] = currency
        cart["variations"] = [variation.pk if variation else None for variation in chosen_variations]
        cart["prices"] = [str(unit_price) for unit_price in chosen_prices]
        cart["price_basis"] = price_basis
        if self.waiting_invite and self.waiting_invite.product_id in cart["products"]:
            cart["waiting_invite"] = self.waiting_invite.invite_code
        else:
            cart.pop("waiting_invite", None)
        cart.pop("addons", None)
        request.session[key] = cart
        if not self.general_settings.redirect_to_checkout_directly:
            messages.success(
                request,
                _("Your cart now contains: {products}.").format(
                    products=", ".join(
                        f"{product} – {variation}" if variation else str(product)
                        for product, variation in zip(chosen_products, chosen_variations, strict=True)
                    )
                ),
            )
            return redirect(packages_url(request.event))
        if has_addon_step:
            return redirect(shop_url(request.event, "shop.checkout.addons"))
        return redirect(shop_url(request.event, "shop.checkout.details"))


class ShopCheckoutMixin:
    """A checkout step working on the products and answers kept in the buyer's session."""

    step = None

    @cached_property
    def currency(self):
        return get_exhibition_currency(self.request.event)

    @property
    def cart(self):
        return self.request.session.get(checkout_session_key(self.request.event), {})

    def save_cart(self, **values):
        key = checkout_session_key(self.request.event)
        cart = self.request.session.get(key, {})
        cart.update(values)
        self.request.session[key] = cart

    @cached_property
    def products(self):
        pk_list = self.cart.get("products", [])
        if not pk_list:
            return []
        products_by_id = {
            product.pk: product
            for product in ExhibitionProduct.objects.filter(event=self.request.event, pk__in=pk_list)
            .available()
            .exclude(category__is_addon=True)
            .select_related("category", "tax_rule")
            .prefetch_related("variations")
        }
        for product in products_by_id.values():
            product.event = self.request.event
        return [products_by_id.get(pk) for pk in pk_list]

    @cached_property
    def _recorded_variation_ids(self):
        variation_ids = list(self.cart.get("variations") or [])
        if len(variation_ids) < len(self.products):
            variation_ids.extend([None] * (len(self.products) - len(variation_ids)))
        return variation_ids

    @cached_property
    def variations(self):
        """Variation for each cart product slot, or ``None`` when the product has none."""
        variation_ids = self._recorded_variation_ids
        variation_pks = [pk for pk in variation_ids if pk]
        by_id = {
            variation.pk: variation
            for variation in ExhibitionProductVariation.objects.filter(
                product__event=self.request.event, pk__in=variation_pks, active=True
            ).select_related("product")
        }
        resolved = []
        for product, variation_id in zip(self.products, variation_ids, strict=False):
            if not product:
                resolved.append(None)
                continue
            if variation_id:
                variation = by_id.get(variation_id)
                if variation and variation.product_id == product.pk:
                    variation.product = product
                    resolved.append(variation)
                else:
                    resolved.append(None)
            else:
                resolved.append(None)
        return resolved

    @property
    def has_addons_step(self):
        return any(p and p.addons.exists() for p in self.products)

    @cached_property
    def _resolved_addons(self):
        """Resolve cart add-ons against current rules and prices.

        Returns ``(items, error_message)`` where items are
        ``(base_index, ExhibitionProduct, Decimal(price), price_included)`` tuples.
        """
        addons_data = list(self.cart.get("addons") or [])
        if not self.has_addons_step and not addons_data:
            return [], None

        addon_pks = [item["product_id"] for item in addons_data if "product_id" in item]
        products_by_id = {
            p.pk: p
            for p in ExhibitionProduct.objects.filter(event=self.request.event, pk__in=addon_pks)
            .available()
            .select_related("category", "tax_rule")
        }
        for product in products_by_id.values():
            product.event = self.request.event
        for item in addons_data:
            if item.get("product_id") not in products_by_id:
                return [], _("One of your selected add-ons is no longer available. Please review your add-on choices.")

        by_base_rule = defaultdict(list)
        for item in addons_data:
            by_base_rule[(item.get("base_index"), item.get("rule_id"))].append(item)

        items = []
        seen_keys = set()
        for base_idx, base_prod in enumerate(self.products):
            if not base_prod:
                continue
            for rule in base_prod.addons.select_related("addon_category").order_by("position", "id"):
                key = (base_idx, rule.pk)
                seen_keys.add(key)
                entries = by_base_rule.get(key, [])
                count = len(entries)
                if count < rule.min_count or count > rule.max_count:
                    return [], _("Please review your add-on choices.")

                selected_pks = []
                for entry in entries:
                    prod = products_by_id[entry["product_id"]]
                    if prod.category_id != rule.addon_category_id:
                        return [], _("Please review your add-on choices.")
                    selected_pks.append(prod.pk)
                    price = Decimal("0.00") if rule.price_included else prod.price
                    items.append((base_idx, prod, price, rule.price_included))

                if not rule.multi_allowed and len(selected_pks) != len(set(selected_pks)):
                    return [], _("Please review your add-on choices.")

        for key, entries in by_base_rule.items():
            if key not in seen_keys and entries:
                return [], _("Please review your add-on choices.")

        return items, None

    @cached_property
    def addon_items(self):
        """List of tuples: (base_index, ExhibitionProduct, Decimal(price))"""
        items, error = self._resolved_addons
        return [] if error else [(base_idx, prod, price) for base_idx, prod, price, _included in items]

    @property
    def addon_resolve_error(self):
        return self._resolved_addons[1]

    def check_addons_ready(self):
        """Redirect to the add-ons step when the cart selection is missing or invalid."""
        if not self.has_addons_step:
            return None
        if "addons" not in self.cart:
            return redirect(shop_url(self.request.event, "shop.checkout.addons"))
        error = self.addon_resolve_error
        if error:
            messages.error(self.request, error)
            return redirect(shop_url(self.request.event, "shop.checkout.addons"))
        return None

    @cached_property
    def all_products(self):
        return [p for p in self.products if p] + [prod for _, prod, _ in self.addon_items]

    @cached_property
    def price_basis(self):
        return cart_price_basis(self.cart)

    @cached_property
    def _resolved_prices(self):
        """Resolve selected product unit prices from the session cart against current bounds."""
        raw_prices = list(self.cart.get("prices") or [])
        if len(raw_prices) < len(self.products):
            raw_prices.extend([None] * (len(self.products) - len(raw_prices)))
        resolved = []
        for product, variation, raw_price in zip(self.products, self.variations, raw_prices, strict=False):
            if not product:
                resolved.append(Decimal("0.00"))
                continue
            try:
                resolved.append(
                    product.resolve_custom_price(
                        raw_price if product.free_price else None,
                        validate_bounds=True,
                        variation=variation,
                        price_basis=self.price_basis,
                        currency=self.currency,
                    )
                )
            except ExhibitionOrderError as exc:
                return [], str(exc)
        return resolved, None

    @cached_property
    def item_prices(self):
        prices, error = self._resolved_prices
        return [] if error else prices

    @property
    def price_resolve_error(self):
        return self._resolved_prices[1]

    @cached_property
    def summary_entries(self):
        display_net = exhibition_display_net_prices(self.request.event)
        addons_by_base = defaultdict(list)
        items, error = self._resolved_addons
        for (base_idx, prod, _price, included), taxed in zip(
            [] if error else items, self._taxed_addon_prices, strict=True
        ):
            price = taxed.net if display_net else taxed.gross
            addons_by_base[base_idx].append(
                {
                    "product": prod,
                    "price": price,
                    "original_price": None
                    if included
                    else prod.original_price_for_display(price, currency=self.currency),
                }
            )
        entries = []
        for idx, taxed in self._taxed_base_prices.items():
            base_prod = self.products[idx]
            variation = self.variations[idx] if idx < len(self.variations) else None
            price = taxed.net if display_net else taxed.gross
            entries.append(
                {
                    "product": base_prod,
                    "variation": variation,
                    "price": price,
                    "original_price": base_prod.original_price_for_display(price, variation, currency=self.currency),
                    "addons": addons_by_base.get(idx, []),
                }
            )
        return entries

    @cached_property
    def _taxed_base_prices(self):
        return {
            idx: product.calculate_tax(
                price, base_price_is=self.price_basis if product.free_price else "auto", currency=self.currency
            )
            for idx, (product, price) in enumerate(zip(self.products, self.item_prices, strict=False))
            if product
        }

    @cached_property
    def _taxed_addon_prices(self):
        return [product.calculate_tax(price, currency=self.currency) for _, product, price in self.addon_items]

    @cached_property
    def taxed_prices(self):
        return list(self._taxed_base_prices.values()) + self._taxed_addon_prices

    @cached_property
    def total(self):
        return sum((price.gross for price in self.taxed_prices), Decimal("0.00"))

    @cached_property
    def net_total(self):
        return sum((price.net for price in self.taxed_prices), Decimal("0.00"))

    @cached_property
    def tax_breakdown(self):
        return group_tax_amounts((price.name, price.rate, price.tax) for price in self.taxed_prices)

    @cached_property
    def needs_approval(self):
        return any(product.require_approval for product in self.all_products)

    def dispatch(self, request, *args, **kwargs):
        if not exhibition_general_settings(request.event).web_sales_open:
            messages.error(request, _("Exhibition products are not currently on sale."))
            return redirect(packages_url(request.event))
        if self.cart.get("products") and self.cart.get("currency") != self.currency:
            messages.error(request, _("The exhibition currency has changed. Please review your selection."))
            return redirect(packages_url(request.event))
        if not self.cart.get("products"):
            messages.info(request, _("Please select the products you want to order."))
            return redirect(packages_url(request.event))
        if None in self.products:
            messages.error(request, _("One of the selected products is no longer on sale."))
            return redirect(packages_url(request.event))
        now_dt = timezone.now()
        for product, variation_id, variation in zip(
            self.products, self._recorded_variation_ids, self.variations, strict=False
        ):
            if not product:
                continue
            if variation_id is not None and (variation is None or not variation.is_available(now_dt)):
                messages.error(request, _("One of the selected product variations is no longer available."))
                return redirect(packages_url(request.event))
            if product.has_variations and (variation is None or not variation.is_available(now_dt)):
                messages.error(
                    request,
                    _("Please choose a variation for {product}.").format(product=product),
                )
                return redirect(packages_url(request.event))
        if self.price_resolve_error:
            messages.error(request, self.price_resolve_error)
            return redirect(packages_url(request.event))
        try:
            for product in self.all_products:
                product.validate_tax_rule()
        except ExhibitionOrderError as exc:
            messages.error(request, str(exc))
            return redirect(packages_url(request.event))
        return self.check_step() or super().dispatch(request, *args, **kwargs)

    def check_step(self):
        """A redirect to an earlier step when this one cannot be shown yet."""
        return None

    def stored_files(self):
        files = MultiValueDict()
        for name, info in self.cart.get("files", {}).items():
            if default_storage.exists(info["path"]):
                files[name] = UploadedFile(
                    file=default_storage.open(info["path"]),
                    name=info["name"],
                    size=default_storage.size(info["path"]),
                )
        return files

    def stored_order_form(self):
        details = self.cart.get("details")
        if details is None:
            return None
        return ExhibitionOrderForm(
            data=MultiValueDict(details),
            files=self.stored_files(),
            event=self.request.event,
            products=self.all_products,
        )

    def checkout_flow(self):
        steps = []
        if self.has_addons_step:
            steps.append(("addons", _("Add-ons"), "shop.checkout.addons"))
        steps.append(("details", _("Your details"), "shop.checkout.details"))
        # Payment is chosen after approval for packages that need organizer review.
        if self.total and not self.needs_approval:
            steps.append(("payment", _("Payment"), "shop.checkout.payment"))
        steps.append(("confirm", _("Review order"), "shop.checkout.confirm"))
        identifiers = [identifier for identifier, label, name in steps]
        current = identifiers.index(self.step) if self.step in identifiers else 0
        return [
            {
                "label": label,
                "url": shop_url(self.request.event, name),
                "done": position < current,
                "current": position == current,
            }
            for position, (identifier, label, name) in enumerate(steps)
        ]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["display_net_prices"] = exhibition_display_net_prices(self.request.event)
        context["event"] = self.request.event
        context["exhibition_currency"] = self.currency
        context["products"] = self.products
        context["total"] = self.total
        context["net_total"] = self.net_total
        context["tax_breakdown"] = self.tax_breakdown
        context["summary_entries"] = self.summary_entries
        context["checkout_flow"] = self.checkout_flow()
        return context


class ShopAddOnsView(ShopCheckoutMixin, TemplateView):
    """Where the buyer chooses add-ons for packages in their cart."""

    template_name = "exhibitors/shop_addons.html"
    step = "addons"

    def check_step(self):
        if not self.has_addons_step:
            return redirect(shop_url(self.request.event, "shop.checkout.details"))
        return None

    def _selection_counts_from_cart(self):
        counts = defaultdict(int)
        for item in self.cart.get("addons") or []:
            key = (item.get("base_index"), item.get("rule_id"), item.get("product_id"))
            counts[key] += 1
        return counts

    def get_addon_groups(self, selection_counts=None):
        if selection_counts is None:
            selection_counts = self._selection_counts_from_cart()
        groups = []
        remaining_by_pk = {}
        for base_idx, base_prod in enumerate(self.products):
            if not base_prod or not base_prod.addons.exists():
                continue
            cat_groups = []
            for rule in base_prod.addons.select_related("addon_category").order_by("position", "id"):
                products = list(
                    ExhibitionProduct.objects.filter(event=self.request.event, category=rule.addon_category)
                    .available()
                    .in_sales_order()
                    .select_related("tax_rule")
                )
                selected_prod_id = None
                for p in products:
                    p.event = self.request.event
                    if p.pk not in remaining_by_pk:
                        remaining_by_pk[p.pk] = p.remaining_capacity()
                    p.remaining = remaining_by_pk[p.pk]
                    p.display_original_price = p.original_price_for_display(p.shop_price)
                    p.sold_out = p.remaining == 0
                    matching_count = selection_counts.get((base_idx, rule.pk, p.pk), 0)
                    p.selected_count = matching_count
                    if matching_count > 0:
                        selected_prod_id = p.pk
                cat_groups.append(
                    {
                        "rule": rule,
                        "category": rule.addon_category,
                        "products": products,
                        "selected_product_id": selected_prod_id,
                    }
                )
            groups.append(
                {
                    "index": base_idx,
                    "product": base_prod,
                    "categories": cat_groups,
                }
            )
        return groups

    def get_context_data(self, **kwargs):
        selection_counts = kwargs.pop("selection_counts", None)
        context = super().get_context_data(**kwargs)
        context["addon_groups"] = self.get_addon_groups(selection_counts=selection_counts)
        context["prev_url"] = packages_url(self.request.event)
        return context

    def post(self, request, *args, **kwargs):
        chosen_addons = []
        errors = []
        selection_counts = defaultdict(int)
        for base_idx, base_prod in enumerate(self.products):
            if not base_prod or not base_prod.addons.exists():
                continue
            for rule in base_prod.addons.select_related("addon_category").order_by("position", "id"):
                # Only products from this rule's category may be selected or stored in the session.
                products = list(
                    ExhibitionProduct.objects.filter(event=request.event, category=rule.addon_category)
                    .available()
                    .in_sales_order()
                )
                products_by_id = {p.pk: p for p in products}
                rule_selections = []

                if rule.max_count == 1 and not rule.multi_allowed:
                    key = f"addon_{base_idx}_{rule.pk}"
                    prod_pk = request.POST.get(key)
                    if prod_pk:
                        try:
                            prod_pk = int(prod_pk)
                        except (ValueError, TypeError):
                            errors.append(_("Invalid add-on product selected."))
                            continue
                        p = products_by_id.get(prod_pk)
                        if p is None:
                            # Reject PKs from another category (or unknown/unavailable products)
                            # before any cart write.
                            errors.append(_("Invalid add-on product selected."))
                            continue
                        selection_counts[(base_idx, rule.pk, p.pk)] = 1
                        remaining = p.remaining_capacity()
                        if remaining == 0:
                            errors.append(_("{product} is sold out.").format(product=p))
                        else:
                            rule_selections.append((p, 1))
                else:
                    for p in products:
                        key = f"addon_{base_idx}_{rule.pk}_{p.pk}"
                        count_val = request.POST.get(key, 0)
                        try:
                            count = int(count_val)
                        except (ValueError, TypeError):
                            count = 0
                        if count < 0:
                            count = 0
                        if count == 0:
                            continue
                        selection_counts[(base_idx, rule.pk, p.pk)] = count
                        if not rule.multi_allowed and count > 1:
                            errors.append(_("You cannot select multiple of {product}.").format(product=p))
                            continue
                        if count > rule.max_count:
                            errors.append(
                                _("You can select at most {max} options for {category} on {package}.").format(
                                    max=rule.max_count,
                                    category=rule.addon_category,
                                    package=base_prod,
                                )
                            )
                            continue
                        if count > p.effective_max_per_order:
                            errors.append(p.order_limit_error(count))
                            continue
                        remaining = p.remaining_capacity()
                        if remaining == 0:
                            errors.append(_("{product} is sold out.").format(product=p))
                            continue
                        if remaining is not None and count > remaining:
                            errors.append(
                                _("Only {remaining} of {product} remaining.").format(
                                    remaining=remaining,
                                    product=p,
                                )
                            )
                            continue
                        rule_selections.append((p, count))

                rule_total_count = sum(count for _p, count in rule_selections)
                if rule_total_count < rule.min_count:
                    errors.append(
                        _("Please select at least {min} options for {category} on {package}.").format(
                            min=rule.min_count,
                            category=rule.addon_category,
                            package=base_prod,
                        )
                    )
                elif rule_total_count > rule.max_count:
                    errors.append(
                        _("You can select at most {max} options for {category} on {package}.").format(
                            max=rule.max_count,
                            category=rule.addon_category,
                            package=base_prod,
                        )
                    )
                elif not errors:
                    for p, count in rule_selections:
                        price_str = "0.00" if rule.price_included else str(p.price)
                        for _count_idx in range(count):
                            chosen_addons.append(
                                {
                                    "base_index": base_idx,
                                    "product_id": p.pk,
                                    "price": price_str,
                                    "rule_id": rule.pk,
                                }
                            )

        addon_products = ExhibitionProduct.objects.in_bulk({item["product_id"] for item in chosen_addons})
        errors.extend(
            order_limit_errors(
                [product for product in self.products if product]
                + [addon_products[item["product_id"]] for item in chosen_addons]
            )
        )
        base_count = sum(1 for product in self.products if product)
        if size_error := order_size_error(base_count, addon_count=len(chosen_addons)):
            errors.append(size_error)
        if errors:
            for err in errors:
                messages.error(request, err)
            return self.render_to_response(self.get_context_data(selection_counts=selection_counts))

        self.save_cart(addons=chosen_addons)
        return redirect(shop_url(request.event, "shop.checkout.details"))


class ShopDetailsView(ShopCheckoutMixin, TemplateView):
    """The order form: who is ordering, and the custom fields of the chosen products."""

    template_name = "exhibitors/shop_details.html"
    step = "details"

    def check_step(self):
        return self.check_addons_ready()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = kwargs.get("form") or self.stored_order_form()
        if form is None:
            user = self.request.user
            initial = {"email": user.email, "name": user.get_full_name()} if user.is_authenticated else {}
            form = ExhibitionOrderForm(initial=initial, event=self.request.event, products=self.all_products)
        context["form"] = form
        context["prev_url"] = (
            shop_url(self.request.event, "shop.checkout.addons")
            if self.has_addons_step
            else packages_url(self.request.event)
        )
        return context

    def post(self, request, *args, **kwargs):
        files = self.stored_files()
        for name in request.FILES:
            files[name] = request.FILES[name]
        form = ExhibitionOrderForm(data=request.POST, files=files, event=request.event, products=self.all_products)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        stored = dict(self.cart.get("files", {}))
        for name, field in form.fields.items():
            upload = request.FILES.get(name)
            if not isinstance(field, ExtFileField) or upload is None:
                continue
            if name in stored:
                default_storage.delete(stored[name]["path"])
            path = default_storage.save(
                f"exhibition/checkout/{request.event.pk}/{uuid.uuid4().hex}/{upload.name}",
                upload,
            )
            stored[name] = {"path": path, "name": upload.name}
        details = {key: values for key, values in request.POST.lists() if key != "csrfmiddlewaretoken"}
        self.save_cart(details=details, files=stored)
        next_step = "shop.checkout.payment" if self.total and not self.needs_approval else "shop.checkout.confirm"
        return redirect(shop_url(request.event, next_step))


def payment_choice_render(provider, request):
    if provider.identifier == STRIPE_PROVIDER:
        return render_to_string(
            "exhibitors/_stripe_card.html", {"stripe_public": card_public_config(provider)}, request=request
        )
    return provider.payment_form_render(request)


def stripe_card_values(source):
    return source.get("exhibition_stripe_payment_method_id", ""), source.get("exhibition_stripe_config_signature", "")


def valid_stripe_card(provider, payment_method, signature):
    try:
        public = card_public_config(provider)
    except StripeCheckoutError:
        return False
    return valid_payment_method_id(payment_method) and signature == public["signature"]


def start_stripe_payment(request, order, payment_method="", signature=""):
    order_url = shop_url(order.event, "shop.order", code=order.code, secret=order.secret)
    # Match the canonical Exhibition order links sent by email. Never hand a
    # client-controlled Host or scheme to Stripe as the payment return URL.
    return_url = urljoin(
        settings.SITE_URL,
        shop_url(order.event, "shop.order.stripe.return", code=order.code, secret=order.secret),
    )
    try:
        if order.stripe_checkouts.filter(state=ExhibitionStripeCheckoutState.OPEN, kind="hosted").exists():
            url = start_checkout(order, return_url, return_url + "?cancelled=1", resume_only=True)
            return redirect(url or order_url)
        confirmation = start_card_payment(order, payment_method, return_url, signature)
    except StripeCardDeclined as exc:
        if exc.closed:
            messages.warning(request, _("Your card was declined. Enter card details again to retry payment."))
        else:
            messages.warning(
                request,
                _("Your card was declined. Close the existing Stripe payment before entering card details again."),
            )
        return redirect(order_url)
    except StripeCheckoutError:
        messages.warning(request, _("Stripe payment could not be opened. Check your order and try again."))
        return redirect(order_url)
    if confirmation is None:
        return redirect(order_url)
    response = render(
        request,
        "exhibitors/shop_stripe_confirm.html",
        {
            "order": order,
            "stripe_confirmation": confirmation,
            "return_url": return_url,
            "order_url": order_url,
        },
    )
    response["Cache-Control"] = "no-store, private"
    response["Referrer-Policy"] = "no-referrer"
    return response


class ShopPaymentView(ShopCheckoutMixin, TemplateView):
    """The choice of how to pay, offering the event's payment methods that exhibition orders support."""

    template_name = "exhibitors/shop_payment.html"
    step = "payment"

    @cached_property
    def providers(self):
        return usable_payment_providers(self.request.event, self.total)

    def check_step(self):
        redirect_response = self.check_addons_ready()
        if redirect_response:
            return redirect_response
        if not self.total or self.needs_approval:
            return redirect(shop_url(self.request.event, "shop.checkout.confirm"))
        return None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["providers"] = [
            {"provider": provider, "form": payment_choice_render(provider, self.request)}
            for provider in self.providers.values()
        ]
        context["selected"] = self.cart.get("payment")
        context["prev_url"] = shop_url(self.request.event, "shop.checkout.details")
        return context

    def post(self, request, *args, **kwargs):
        payment = request.POST.get("payment")
        if payment not in self.providers:
            messages.error(request, _("Please select a payment method."))
            return self.render_to_response(self.get_context_data())
        method, signature = stripe_card_values(request.POST)
        if payment == STRIPE_PROVIDER and not valid_stripe_card(self.providers[payment], method, signature):
            messages.error(request, _("Please enter your card details again."))
            return self.render_to_response(self.get_context_data())
        self.save_cart(
            payment=payment,
            exhibition_stripe_payment_method_id=method if payment == STRIPE_PROVIDER else "",
            exhibition_stripe_config_signature=signature if payment == STRIPE_PROVIDER else "",
        )
        return redirect(shop_url(request.event, "shop.checkout.confirm"))


class ShopConfirmView(ShopCheckoutMixin, TemplateView):
    """The summary of the order, where the buyer places it."""

    template_name = "exhibitors/shop_confirm.html"
    step = "confirm"

    @cached_property
    def order_form(self):
        return self.stored_order_form()

    @cached_property
    def payment_provider(self):
        if not self.total or self.needs_approval:
            return None
        return usable_payment_providers(self.request.event, self.total).get(self.cart.get("payment"))

    def check_step(self):
        redirect_response = self.check_addons_ready()
        if redirect_response:
            return redirect_response
        if self.order_form is None or not self.order_form.is_valid():
            messages.error(self.request, _("Please check your details."))
            return redirect(shop_url(self.request.event, "shop.checkout.details"))
        if self.total and not usable_payment_providers(self.request.event, self.total):
            messages.error(self.request, _("No payment method is available for this event."))
            return redirect(packages_url(self.request.event))
        if self.total and not self.needs_approval and self.payment_provider is None:
            messages.error(self.request, _("Please select a payment method."))
            return redirect(shop_url(self.request.event, "shop.checkout.payment"))
        if (
            self.payment_provider
            and self.payment_provider.identifier == STRIPE_PROVIDER
            and not valid_stripe_card(self.payment_provider, *stripe_card_values(self.cart))
        ):
            messages.error(self.request, _("Please enter your card details again."))
            return redirect(shop_url(self.request.event, "shop.checkout.payment"))
        return None

    def quote_snapshot(self):
        return {
            "event": self.request.event.pk,
            "session": salted_hmac(
                "exhibition.checkout.quote.session", self.request.session.session_key or ""
            ).hexdigest(),
            "products": self.cart.get("products", []),
            "variations": self.cart.get("variations", []),
            "addons": self.cart.get("addons", []),
            "prices": [str(price) for price in self.item_prices],
            "basis": self.price_basis,
            "currency": self.currency,
            "taxed": [
                [str(price.gross), str(price.net), str(price.rate), str(price.name)] for price in self.taxed_prices
            ],
            "total": str(self.total),
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["checkout_quote"] = signing.dumps(self.quote_snapshot(), salt="exhibition.checkout.quote")
        form = self.order_form
        context["contact_info"] = [
            (form.fields[key].label, value) for key, value in form.order_details().items() if value
        ]
        context["answers"] = [
            (field.label, answer_text(form.cleaned_data.get(name)))
            for name, field in form.question_fields()
            if name not in form.hidden_question_fields and form.cleaned_data.get(name) not in (None, "", [], False)
        ]
        context["needs_approval"] = self.needs_approval
        context["payment_provider"] = self.payment_provider
        if self.payment_provider is not None:
            if self.payment_provider.identifier == STRIPE_PROVIDER:
                context["payment"] = _(
                    "Your card details were entered securely. Payment will be confirmed when you place the order."
                )
            else:
                context["payment"] = self.payment_provider.checkout_confirm_render(self.request)
        context["prev_url"] = shop_url(
            self.request.event,
            "shop.checkout.payment" if self.total and not self.needs_approval else "shop.checkout.details",
        )
        return context

    def post(self, request, *args, **kwargs):
        form = self.order_form
        token = request.POST.get("checkout_quote")
        if token or any(product.tax_rule_id for product in self.all_products):
            try:
                valid = (
                    signing.loads(token or "", salt="exhibition.checkout.quote", max_age=86400) == self.quote_snapshot()
                )
            except signing.BadSignature:
                valid = False
            if not valid:
                messages.error(request, _("Prices have changed. Please review your order again before confirming."))
                return redirect(shop_url(request.event, "shop.checkout.confirm"))
        try:
            order = place_exhibition_order(
                request.event,
                self.products,
                variations=self.variations,
                prices=self.item_prices,
                price_basis=self.price_basis,
                expected_total=self.total,
                addons=self.addon_items,
                **form.order_details(),
                order_form=form,
                payment_provider=self.payment_provider.identifier if self.payment_provider else "",
                user=request.user if request.user.is_authenticated else None,
                waiting_invite_code=self.cart.get("waiting_invite"),
                expected_currency=self.currency,
            )
        except ExhibitionQuotaExceeded:
            messages.error(request, _("Sorry, one of the selected products has sold out in the meantime."))
            return redirect(packages_url(request.event))
        except ExhibitionOrderLimitError as error:
            messages.error(request, str(error))
            return redirect(packages_url(request.event))
        except ExhibitionOrderError:
            messages.error(request, _("Your order could not be placed. Please check your selection."))
            return redirect(packages_url(request.event))
        send_order_email(order)
        files = self.cart.get("files", {})
        transaction.on_commit(lambda: delete_checkout_files(files))
        card_values = stripe_card_values(self.cart)
        request.session.pop(checkout_session_key(request.event), None)
        if order.status == ExhibitionOrderStatus.PENDING and order.payment_provider == STRIPE_PROVIDER:
            return start_stripe_payment(request, order, *card_values)
        return redirect(shop_url(request.event, "shop.order", code=order.code, secret=order.secret) + "?thanks=1")


class ShopOrderMixin:
    """An order reached with its secret link from the checkout and the emails."""

    @cached_property
    def order(self):
        order = get_object_or_404(ExhibitionOrder, event=self.request.event, code=self.kwargs["code"])
        if order.secret != self.kwargs["secret"]:
            raise Http404()
        return order

    def order_url(self):
        return shop_url(self.request.event, "shop.order", code=self.order.code, secret=self.order.secret)


class ShopOrderView(ShopOrderMixin, TemplateView):
    """The buyer's page for one order."""

    template_name = "exhibitors/shop_order.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        order = self.order
        context["event"] = self.request.event
        context["order"] = order
        context["positions"] = order.nested_positions()
        context["answers"] = list(order.answers.select_related("question").prefetch_related("options"))
        context["thanks"] = "thanks" in self.request.GET
        context["is_pending"] = order.status == ExhibitionOrderStatus.PENDING
        context["is_paid"] = order.status == ExhibitionOrderStatus.PAID
        context["requires_approval"] = order.can_be_approved
        context["payment_instructions"] = payment_instructions(order)
        provider = self.request.event.get_payment_providers().get(order.payment_provider)
        context["payment_method"] = provider.public_name if provider else ""
        providers = usable_payment_providers(self.request.event, order.total, currency=order.currency)
        context["stripe_checkout_open"] = order.stripe_checkouts.filter(
            state=ExhibitionStripeCheckoutState.OPEN
        ).exists()
        context["stripe_checkout_review"] = order.stripe_checkouts.filter(
            state=ExhibitionStripeCheckoutState.REVIEW
        ).exists()
        context["can_pay_stripe"] = (
            context["is_pending"]
            and not order.can_be_approved
            and not context["stripe_checkout_review"]
            and order.payment_provider == STRIPE_PROVIDER
            and STRIPE_PROVIDER in providers
            and (not order.expires or order.expires >= timezone.now())
        )
        if context["can_pay_stripe"] and not context["stripe_checkout_open"]:
            context["stripe_card_form"] = payment_choice_render(providers[STRIPE_PROVIDER], self.request)
        context["can_change_payment"] = (
            context["is_pending"]
            and not order.can_be_approved
            and not order.has_unresolved_stripe_checkout
            and bool(providers)
        )
        context["invoice_url"] = shop_url(
            self.request.event, "shop.order.invoice", code=order.code, secret=order.secret
        )
        context["refund_summary"] = refund_summary(order)
        return context


class ShopOrderPayChangeView(ShopOrderMixin, TemplateView):
    """Where a buyer of a pending order sees how to pay again or picks another payment method."""

    template_name = "exhibitors/shop_order_pay_change.html"

    @cached_property
    def providers(self):
        return usable_payment_providers(self.request.event, self.order.total, currency=self.order.currency)

    def dispatch(self, request, *args, **kwargs):
        if self.order.has_unresolved_stripe_checkout:
            messages.warning(request, _("Close the existing Stripe checkout before choosing another payment method."))
            return redirect(self.order_url())
        if self.order.status != ExhibitionOrderStatus.PENDING or self.order.require_approval:
            messages.error(request, _("This order is not awaiting a payment."))
            return redirect(self.order_url())
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["event"] = self.request.event
        context["order"] = self.order
        context["providers"] = [
            {"provider": provider, "form": payment_choice_render(provider, self.request)}
            for provider in self.providers.values()
        ]
        context["selected"] = self.order.payment_provider
        context["order_url"] = self.order_url()
        return context

    def post(self, request, *args, **kwargs):
        payment = request.POST.get("payment")
        if payment not in self.providers:
            messages.error(request, _("Please select a payment method."))
            return self.render_to_response(self.get_context_data())
        method, signature = stripe_card_values(request.POST)
        if payment == STRIPE_PROVIDER and not valid_stripe_card(self.providers[payment], method, signature):
            messages.error(request, _("Please enter your card details again."))
            return self.render_to_response(self.get_context_data())
        try:
            self.order.change_payment_provider(payment)
        except ExhibitionOrderStateError:
            messages.error(request, _("This order is not awaiting a new payment method."))
        else:
            if payment == STRIPE_PROVIDER:
                return start_stripe_payment(request, self.order, method, signature)
        return redirect(self.order_url())


class ShopStripeStartView(ShopOrderMixin, View):
    def post(self, request, *args, **kwargs):
        return start_stripe_payment(request, self.order, *stripe_card_values(request.POST))


class ShopStripeReturnView(ShopOrderMixin, View):
    def get(self, request, *args, **kwargs):
        # Do not accept a client-provided Stripe session ID, amount, or success
        # flag. Read the stored attempt and retrieve its actual Stripe status.
        attempt = reconcile_order_checkout(self.order, close_declined=True)
        if self.order.status == ExhibitionOrderStatus.PAID:
            messages.success(request, _("Your payment has been received."))
        elif getattr(attempt, "card_declined", False):
            if attempt.state == ExhibitionStripeCheckoutState.EXPIRED:
                messages.warning(request, _("Your card was declined. Enter card details again to retry payment."))
            else:
                messages.warning(
                    request,
                    _("Your card was declined. Close the existing Stripe payment before entering card details again."),
                )
        elif request.GET.get("cancelled"):
            messages.info(
                request,
                _("You returned from Stripe without a confirmed payment. Resume or close checkout below."),
            )
        else:
            messages.info(request, _("Your payment is not confirmed yet. Check the payment status below."))
        return redirect(self.order_url())


class ShopStripeCancelView(ShopOrderMixin, View):
    def post(self, request, *args, **kwargs):
        reconcile_order_checkout(self.order, cancel=True)
        if self.order.has_unresolved_stripe_checkout:
            messages.warning(
                request, _("Stripe payment is not closed yet. Please check again before paying another way.")
            )
        elif self.order.status == ExhibitionOrderStatus.PAID:
            messages.success(request, _("Your payment has been received."))
        else:
            messages.success(request, _("Stripe checkout is closed. You can choose another payment method."))
        return redirect(self.order_url())


class ShopOrderInvoiceView(ShopOrderMixin, View):
    """Where a buyer downloads the invoice of a paid order."""

    def get(self, request, *args, **kwargs):
        if not self.order.can_download_invoice:
            messages.error(request, _("An invoice is available once the order has been paid."))
            return redirect(self.order_url())
        return invoice_response(self.order)
