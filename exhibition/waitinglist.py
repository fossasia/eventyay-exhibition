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
    if not settings_obj.waiting_list_enabled:
        return 0
    if not settings_obj.waiting_list_auto and not force:
        return 0

    cleanup_expired_invites(event)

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
        if remaining == 0:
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
    ):
        assign_automatically(settings_obj.event)


def active_invite_for_code(event, code):
    if not code:
        return None
    cleanup_expired_invites(event)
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


def cleanup_expired_invites(event=None):
    """Clear expired invites and move those entries behind never-offered waiters."""
    qs = ExhibitionWaitingListEntry.objects.filter(
        invite_code__isnull=False,
        invite_redeemed_at__isnull=True,
        invite_valid_until__lt=timezone.now(),
    )
    if event is not None:
        qs = qs.filter(event=event)
    # Resetting ``created`` puts expired offers after waiters who have not yet been invited.
    return qs.update(invite_code=None, invite_valid_until=None, created=timezone.now())
