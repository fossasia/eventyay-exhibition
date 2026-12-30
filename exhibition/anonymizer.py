from django.db import transaction
from django.utils.translation import gettext_lazy as _
from eventyay.base.anonymizer import BaseTicketingAnonymizer
from eventyay.base.models import Order

from .models import Lead

# Keys of ``Lead.attendee`` the exhibitor wrote themselves or that come from answers to questions. The rest
# (name, email, company, job title, address) identifies the attendee.
KEPT_ATTENDEE_KEYS = ("note", "tags", "questions")


class LeadAttendeeAnonymizer(BaseTicketingAnonymizer):
    identifier = "exhibition_leads"
    verbose_name = _("Exhibition lead scans")

    def order_leads(self, order: Order):
        # A lead is linked to an attendee only by the code on the ticket, which the lead scanning app reads
        # either from the ticket secret or from the pseudonymization ID.
        codes = set()
        for position in order.all_positions.all():
            codes.update((position.secret, position.pseudonymization_id))
        codes.discard(None)
        codes.discard("")
        return Lead.objects.filter(exhibitor__event=order.event, pseudonymization_id__in=codes).exclude(attendee=None)

    def snapshot_groups(self, order: Order):
        return {"leads": (self.order_leads(order), ("attendee",))}

    def anonymize_order(self, order: Order) -> None:
        # Lock each lead before reading it so that a concurrent edit from the lead scanning app cannot
        # write stale identifying keys back, and this save cannot overwrite a newer note or tags.
        for lead_id in list(self.order_leads(order).values_list("pk", flat=True)):
            with transaction.atomic():
                lead = Lead.objects.select_for_update().get(pk=lead_id)
                if lead.attendee is None:
                    continue
                kept = {key: value for key, value in lead.attendee.items() if key in KEPT_ATTENDEE_KEYS}
                if kept != lead.attendee:
                    lead.attendee = kept
                    lead.save(update_fields=["attendee"])
