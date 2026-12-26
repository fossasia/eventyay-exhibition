"""Waiting-list assignment for sold-out exhibition products (ticket parity)."""

from django.dispatch import receiver
from django.utils import timezone
from django_scopes import scopes_disabled
from eventyay.base.signals import periodic_task

from .models import (
    ExhibitionProduct,
    ExhibitionWaitingListEntry,
    ExhibitionWaitingListException,
    ExhibitionWaitingListMailError,
    ExhibitorSettings,
    waiting_list_sales_open,
)


def waiting_list_settings(event):
    settings_obj, _ = ExhibitorSettings.objects.get_or_create(event=event)
    return settings_obj


def waiting_list_enabled(event):
    return bool(waiting_list_settings(event).waiting_list_enabled)


def assign_automatically(event, *, user=None, force=False):
    """Send reserved invites to waiters while capacity remains, highest priority / oldest first.

    ``force`` is the organizer's manual "send as many as possible" action. The
    periodic task stays gated by ``waiting_list_auto``.
    """
    settings_obj = waiting_list_settings(event)
    if not settings_obj.waiting_list_enabled or not waiting_list_sales_open(event):
        return 0
    if not settings_obj.waiting_list_auto and not force:
        return 0

    # Keep expired invite codes on their entries, as ticket vouchers are kept.
    # They no longer block quota and are not selected for another invitation.
    qs = (
        ExhibitionWaitingListEntry.objects.filter(
            event=event,
            invite_code__isnull=True,
            invite_redeemed_at__isnull=True,
            product__allow_waitinglist=True,
        )
        .select_related("product")
        .order_by("-priority", "created")
    )
    gone = set()
    sent = 0
    for entry in qs:
        if entry.product_id in gone:
            continue
        product = entry.product
        if not product.is_available():
            gone.add(product.pk)
            continue
        remaining = product.remaining_capacity(count_waitinglist=False)
        if not product.can_cover_smallest_order(remaining):
            gone.add(product.pk)
            continue
        try:
            entry.send_invite(user=user, hours=settings_obj.waiting_list_hours)
            sent += 1
        except ExhibitionWaitingListMailError:
            # Reservation was released; try the next waiter for this product.
            continue
        except ExhibitionWaitingListException:
            gone.add(product.pk)
            continue
    return sent


def trigger_assignment(event, *, user=None):
    settings_obj = waiting_list_settings(event)
    if not settings_obj.waiting_list_enabled or not settings_obj.waiting_list_auto:
        return 0
    return assign_automatically(event, user=user)


@receiver(periodic_task, dispatch_uid="exhibition_process_waitinglist")
@scopes_disabled()
def process_waitinglist(sender, **kwargs):
    """Periodically assign exhibition waiting-list invites when auto-assign is enabled."""
    product_events = ExhibitionProduct.objects.filter(active=True).values_list("event_id", flat=True).distinct()
    for settings_obj in ExhibitorSettings.objects.filter(
        waiting_list_enabled=True,
        waiting_list_auto=True,
        event_id__in=product_events,
        event__live=True,
    ).select_related("event"):
        assign_automatically(settings_obj.event)


def active_invite_for_code(event, code):
    if not code:
        return None
    return (
        ExhibitionWaitingListEntry.objects.filter(
            event=event,
            invite_code=code,
            invite_redeemed_at__isnull=True,
            invite_valid_until__gt=timezone.now(),
        )
        .select_related("product")
        .first()
    )
