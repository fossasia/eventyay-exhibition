Selling sponsorship and exhibition packages
===========================================

This guide is for organisers. It explains how to sell sponsorship and
exhibition packages with the Exhibition plugin, from setting up products to
the organisation profiles that paid orders create.

Exhibition products are separate from tickets
---------------------------------------------

Exhibition and sponsorship products are their own products. They are managed
only under **Exhibition → Products** and sold on the event's
**Call for Exhibitors** page. They never appear in the ticket shop, and ticket
products never appear on the call for exhibitors page. Exhibition orders
are also separate from ticket orders: they are listed under
**Exhibition → Orders** and not in the ticket order list.

Creating products
-----------------

Go to **Exhibition → Products** and click **Create a new product**. Each
product has:

- a name, a description and a price; a price of 0 makes it a free product.
  Products can also enable **Free price input** with an optional **Minimum
  price** (falling back to the product price when higher) and **Maximum price**
  so buyers enter what they want to pay (not supported for add-on products);
- an optional **Sales tax** rule, selected from Exhibition's tax settings.
  The configured prices (including variations and free-price input bounds)
  include or exclude tax according to this rule;
- an optional category, which groups products on the public page, for example
  "Sponsorship" and "Exhibition";
- **Active**, and an optional **Available from** / **Available until** window.
  The public page only lists active products inside their window;
- a **Product purpose**: *Sponsorship* or *Exhibition*;
- **Includes exhibition booth**;
- **Buying this product requires approval**, when only selected buyers should
  receive the package;
- optional **Variations**, such as booth sizes or package tiers, each with its
  own name, optional price override, optional **Original price** (shown struck
  through beside a lower current price), optional **Available from** /
  **Available until** sales window, and active flag, plus a product-level
  option to start the next variation as soon as the previous one sells out.

Exhibition products always include a booth. Sponsorship products include a
booth by default, because most sponsorship packages come with a stand. Turn
**Includes exhibition booth** off for packages without physical space, such
as a digital or logo-only sponsorship.

When **Buying this product requires approval** is on, a public order that
includes that product stays pending until you approve it on the order page.
The buyer cannot pay or complete the order before then, and free orders are
not confirmed automatically either. Approving a paid order starts the usual
payment term; approving a free order confirms it immediately. Denying the
order cancels it and emails the buyer. Orders you create yourself as an
organiser and mark as already paid skip this approval step.

When a product has active variations, buyers must pick one variation on the
public page. The variation price is used when set; otherwise the product price
applies. Quotas can include specific variations as well as whole products
without variations: a sale of a variation counts against quotas that list that
variation, and a sale of a product without variations counts against quotas
that list that product. Ended variations are hidden on the public page, upcoming
variations show their start date without a selection control, and active
variations with an end date display an **On sale until** badge. When
**Show variations of a product expanded by default** is off in event settings,
the collapsed product header displays the price range across current active and
sold-out variations.

Products and variations that are not on any quota can be sold without limit.
Such a variation therefore never sells out, so it never opens the next variation
early when **Start the next variation as soon as the current one sells out** is
on.

What a paid order turns the buyer into:

============================  ===========  ================
Product                       Sponsor      Exhibition booth
============================  ===========  ================
Exhibition product            No           Yes
Sponsorship with a booth      Yes          Yes
Sponsorship without a booth   Yes          No
============================  ===========  ================

Sales tax
---------

Configure rules in **Exhibition settings → Tax rules**, then select a
rule in the exhibition product's **Price** section. Exhibition's rules and
its net/gross display setting are independent of Tickets. Standard tax rates
use the same calculation and currency rounding as Tickets. Fixed prices on
the public Call for Exhibitors and in checkout follow Exhibition's display
setting, including buyer-chosen free prices. Configured free-price bounds are
converted to the displayed net or gross basis, and organizer custom price
overrides use the gross basis, matching Tickets. The amount payable is always
the gross total. Paid add-ons follow their own product's tax rule;
included add-ons cost zero.

Checkout, order pages, confirmation emails and order invoices show the net
total and tax breakdown. Each order position stores the tax rate, tax amount
and tax name as sold, so changes to tax rules or product prices do not change
previous orders. Products with no tax rule and historical orders are unchanged.

Exhibition checkout does not yet collect a structured invoice country or
verify VAT IDs. Rules using reverse charge or custom country-specific
conditions are not supported and cannot be configured for exhibition products.
Those options are unavailable in the Exhibition tax rule editor. Remove the
rule from exhibition products before deleting it in Exhibition tax settings.
Historical order positions retain immutable tax information even if the rule
is later detached and deleted. A change to the display basis on an open
selection form, or a change in payable prices after a checkout review,
requires the buyer to review the new values before placing an order.

Limiting the number of booths
-----------------------------

Go to **Exhibition → Products → Quotas** and create a quota:

1. Give it a name, such as "Exhibition hall".
2. Set **Total capacity** to the number of booths you have. Leave it empty
   for an unlimited quota.
3. Tick **Booth capacity**. A booth capacity quota only accepts products that
   include a booth.
4. Select every product without variations that takes a booth from this space,
   and every variation of a booth product that should count against it.

Pending and paid orders take up a place. When an order is cancelled or
expires, its place is free again. Once a quota is full, its products show as
**Sold out** on the public page. Remaining booth capacity is shown on the
Quotas page. The products page warns you about booth products that are not
on any booth quota.

Waiting list
------------

Go to **Exhibition → Products → Waiting list** to enable the waiting list for
sold-out exhibition packages (the same idea as the ticket waiting list):

1. Turn on **Enable waiting list**.
2. Optionally keep **Automatic waiting list assignment** on so that when an
   order is cancelled or expires, the next person on the list receives a
   reserved invite by email.
3. Set how many hours the invite stays valid (at least one hour).

On each product, **Generate waiting list for this product** (Availability tab)
must stay on for that package to offer the public waiting-list link.

When a product is sold out, the call page shows a **Waiting list** link.
Buyers enter their email and get a confirmation on the page. Organizers can
list, reorder, delete, or manually send invites from the waiting-list page.
An invite reserves capacity (like a ticket waiting-list voucher). Redeeming
it starts checkout with that package; expired invites release their reservation
without putting the recipient back in the queue. They can join again if the
package sells out again. Invitations are only sent for live events that have
not ended and while the product is on sale. The Quotas
page shows order positions as sold, waiting-list reservations separately,
and the remaining capacity after both. The waiting list is only offered for
products without variations.

The order form
--------------

Go to **Exhibition → Products → Order form**. Like the exhibitor form, it is
one table of fields: turn each field on or off, set whether it is required,
and drag rows to set the order buyers see them in.

The built-in fields are asked on every order. Organization, contact person
and email are always asked. Phone and website are on by default, and billing
address and VAT ID are off by default.

Click **New custom field** to add your own questions, such as booth power or
furniture needs. Each custom field lists the products it is asked for. A
buyer only answers the fields of the products they order, and a field with no
products is never asked.

Payment
-------

Exhibition orders can be paid by **Manual payment** or **Credit card via
Stripe**. Enable and configure them under the event's Tickets payment
settings, including the Stripe card method (and connected account, if
applicable). Exhibition uses the same provider credentials and test/live
mode. No second Stripe connection is needed. Stripe charges the amount
and currency saved on the Exhibition order. The Stripe account's settlement
settings determine whether funds are converted before payout. If no
supported payment method is usable, the products page shows a warning.

For Stripe, the buyer selects the card method in the same payment choice
step and enters their card details in the embedded Stripe Card Element,
just as for Tickets. Stripe.js sends the card data directly to Stripe,
and Exhibition receives only the opaque PaymentMethod identifier. When
the order is placed, Exhibition creates its own PaymentIntent and Stripe.js
confirms it, including any required bank authentication (3-D Secure).
The order becomes paid only after Exhibition retrieves and verifies the
PaymentIntent from Stripe. Closing the browser does not lose a successful
payment: the periodic background task also checks unfinished attempts.
Previously opened hosted Checkout Sessions remain recoverable, but new
payments are not sent to hosted Checkout. No additional Stripe webhook endpoint
or ticket payment record is required.

While a Stripe checkout is unresolved, a buyer can resume it or use
**Close Stripe checkout** on the order page. The organizer has a corresponding
action on the order detail page. Exhibition verifies that the Stripe intent
is unpaid and cancelled (or the legacy session is unpaid and expired)
before releasing the payment attempt or allowing
another method, manual payment, cancellation or order expiration. If payment
completes during expiration, it is recorded instead. If the Stripe account
or mode changed or the charge does not match the stored order, restore the
original Stripe configuration. Each attempt binds the authenticated Stripe
account, including standalone credentials; key rotation within the same
account can be verified. On the order detail page, an organizer with order
change permission can re-check the original PaymentIntent (or legacy
Checkout Session) even when an attempt requires review. If its ID is
missing, enter the original PaymentIntent or Checkout Session ID from the
existing Stripe account, not a newly created payment. Stripe
must verify the attempt identity, account, amount, currency and payment
status before recording payment or closing the unpaid session; otherwise
the order remains blocked. If no session reference exists, leave the field
blank and check again after 48 hours. Exhibition then lists the original
account's PaymentIntents in the possible creation window, including all
pages; legacy hosted checkouts also scan Checkout Sessions. Exhibition
verifies a unique matching payment reference or releases the hold only
when the required complete scans contain no attempt match.
Missing permissions, failed/incomplete scans, multiple matches or an
orphaned payment intent leave the order blocked; a high-volume account
may require the original dashboard reference. The organizer action and
the evidence of absence are recorded in the event log. An ambiguous
connection failure is retried with the same Stripe idempotency key within
its safe window, not a second checkout.

Only Stripe's card method is supported. Exhibition does not yet implement
ticket cart unlock codes, ticket-specific country restrictions or
ticket-payment surcharges, so Stripe is not offered when these settings
require unsupported behavior. The same enabled/web-channel, availability
and minimum or maximum amount constraints apply to Exhibition payments.
If a Ticket amount limit is configured and the currencies differ, Stripe
is unavailable because the limit is in the Ticket currency. The same applies
to restrictions that require a Ticket subevent.

Bank transfer used to be offered as well, but eventyay no longer provides it.
An order placed with bank transfer before then can still be paid: the buyer
moves it to a currently supported method with **Re-try payment or choose
another payment method** on their order page.

A paid manual order stays pending until you receive the payment. The buyer
has the event's payment term to pay. After that, the order expires and frees
its quota. To record a payment, open the order and click **Mark as paid**.
You can also mark an expired order as paid while its quotas still have room.

While an order is pending, the buyer's order page shows how to pay and a
**Choose a payment method** button when none is set yet (for example after a
paid approval-gated order is approved), or **Re-try payment or choose another
payment method** once a method exists, the same as for tickets. If the buyer
has lost the email, click **Resend link** next to their email address on the
order page.

Once an order is paid, both you and the buyer can download a PDF invoice from
the order page. Pending, expired and cancelled orders have no invoice. To
include the invoice link in a customised confirmation email, add
``{order_invoice_url}`` to its text.

The public page and checkout
----------------------------

Products on sale are listed on the **Call for Exhibitors** page, below the
call itself, in the same layout as the ticket products on the event's front
page. The page and its tab are shown whenever a product is on sale, even if
the call is closed, private or turned off; in that case only the packages are
shown. Buyers do not need an account. The steps are:

1. select the packages; each one shows its price, its purpose and whether it
   includes an exhibition booth;
2. fill in the order form;
3. choose a payment method (skipped when the order is free or needs approval);
4. review the order and place it;
5. see the confirmation page. An email links back to this page. If the order
   needed approval, the buyer waits for the organizer, then opens the order
   link, chooses **Choose a payment method**, and picks a method. Payment
   instructions appear after that.

Free products
-------------

A product with a price of 0 has no payment step. Its order is confirmed at
once, unless **Buying this product requires approval** is on — then it waits
for approval like a paid gated order. Otherwise it works like a paid order:
the buyer fills in the order form, the order takes its quota place, it creates
the organisation profile, and a buyer ordering on the public page gets the
**Order confirmed** email (see `Emails`_ for orders you create yourself). Use
free products for community booths.

Creating orders yourself
------------------------

For negotiated sponsorships, complimentary booths, invited exhibitors and
offline agreements, go to **Exhibition → Orders** and click **Create order**:

1. choose the products; inactive products and products outside their sales
   window can be booked here too. For free-price products, enter the agreed
   amount if it differs from the product or variation price; the public
   minimum and maximum do not limit organiser-created orders;
2. fill in the order form. Custom fields are optional here;
3. set the payment status to *paid* or *pending*, with an optional payment
   method and reference;
4. choose whether the buyer gets the order email.

The order then behaves like one placed on the public page: it takes up quota
places, appears in the orders list, and creates the organisation profile once
it is paid.

Organisation profiles from orders
---------------------------------

When an order is paid, or confirmed because it is free, the plugin creates
an organisation profile for the buyer. If the buyer already has one, it is
updated instead:

- An existing profile is found by the organisation name only, because one
  email address can manage several organisations. An organisation that buys
  twice, or buys both a sponsorship and a booth, keeps one profile, which
  gains the roles of both orders.
- A new profile takes its name, email and website from the order and is not
  published. Review and publish it as usual.
- The profile shows the orders linked to it, the answers to their order form,
  and which order created it. The order page links back to the profile.

When an order is cancelled, its booth goes back to the quota. If the profile
was created by an order, and no other paid order and no accepted exhibitor
request keeps it, the profile is deactivated and taken off the public site.
It is not deleted, so a later payment, or reactivating it yourself, brings it
back. A profile you created yourself, or one from an exhibitor request, is
never hidden or reactivated by an order; its visibility stays as you set it.

Refunds
-------

Open a paid Exhibition order under **Exhibition → Orders** and choose
**Create a refund**. Refund the full remaining paid amount or a partial
amount. Choose whether to keep the order and its products (for example, a
goodwill refund) or cancel the order and release the booth. The order total
and original currency remain unchanged; the payment panel displays the
original paid amount, pending refunds, refunded amount, and net paid amount.
A paid order cancelled without refund can still be refunded later.

Manual refunds do not transfer money. They remain pending until the organizer
returns the money outside Eventyay and confirms **Mark as done**. Pending
refunds reserve their amount to prevent over-refunding. Cancel a pending
manual refund only if the transfer has not occurred; this frees the refund
amount but does not reactivate a cancelled order.

When the Exhibition Stripe Checkout integration is installed and the
original paid Stripe Checkout attempt can be verified with its account and
currency, the refund form also offers the original Stripe payment method.
The refund is submitted with a stable idempotency key. Use **Check Stripe
refund** to reconcile a pending result. Successful or failed transfers are
recorded only after confirmation by Stripe; uncertain responses remain
pending rather than permit a duplicate refund. Manual refunds remain
available for historical or externally settled payments.

The buyer's order page displays the total refunded and pending amounts,
without exposing organizer notes or transfer references. Refunds use an
Exhibition-specific ledger and do not change Ticket refund settings or
Ticket orders. Invoice credit notes and buyer-initiated refund policies are
not part of this workflow.

Emails
------

There are several buyer email templates for orders. You can edit them under
**Exhibition → Message center → Templates**:

- **Order placed (awaiting payment)**, with the products, the total and how
  to pay;
- **Order placed (awaiting approval)**, when a product requires organizer
  approval;
- **Order approved**, after you approve a paid order that still needs payment;
- **Order denied**, when you deny an order awaiting approval;
- **Order confirmed**, for an order that is paid or free.

When each one is sent:

- An order placed on the public page always sends one of them: **Order
  confirmed** for a free order that does not need approval, **Order placed
  (awaiting approval)** when approval is required, otherwise **Order placed
  (awaiting payment)**.
- Approving a free order sends **Order confirmed**. Approving a paid order
  sends **Order approved**; the buyer then chooses a payment method on their
  order page. Denying an order sends **Order denied**.
- An order you create yourself sends one only if **Send the order email to
  the buyer** is ticked; which one depends on the payment status you chose.
- Marking an order as paid sends **Order confirmed** only if **Send the order
  confirmation email to the buyer** stays ticked.
- **Resend link** on the order page sends the template that matches the
  order's current status again.
