# Exclusive-seat zones and WPAI Pest Leads (added Dec 9, 2026)

## Exclusive permit seat ($149/month per trade per zone)
- `clients` has two new columns, `plan` ('standard' | 'exclusive_seat') and `zone` (e.g. `chinorth`). An automatic migration adds them to the existing state database; existing clients become `standard`.
- Billing sync (`stripe_billing.py`): a checkout from the seat payment link (metadata `plan=exclusive-seat`, or link id `plink_1UkizBLerQPRZ0MUrF3yX3Xy`) is stored as a seat with the zone chosen at checkout. It is saved PAUSED with a NEEDS SETUP note when: no valid zone; the zone is not in the chosen city; more than one trade; or that zone+trade already has an active seat (note says to refund the buyer).
- Dispatch (`pipeline.apply_zone_rules`): a seat holder gets only permits in their zone. A standard ($79) client does not get a permit when, for every trade it fits for that client, an active seat exists for that trade in the permit's zone. With no seats nothing changes.
- Zones: Chicago 4 zones from the permit's `community_area` (else coordinates against community-area boundaries); Boston 3 zones from coordinates against BPDA neighborhood boundaries (`permit_bot/zones/*.json`). `permit_bot/zones.py` holds the mapping.

## WPAI Pest Leads ($99/month, Chicago or Boston)
- Pest payment link purchases (metadata `app=pest-alerts`, or link id `plink_1UkiymLerQPRZ0MUXUZP9NVh`) go to `pest_subscribers`, not `clients`. Cancellation/non-payment in Stripe pauses the subscriber.
- `python -m permit_bot pest run` (the "Pest digests" step of the Daily permit digest workflow) builds, then emails, each active subscriber's digest. It uses the same provider and from-address as the permit digests (`dispatch.send_email`; RESEND_API_KEY, DIGEST_FROM_EMAIL, DIGEST_REPLY_TO, MANAGE_SUBSCRIPTION_URL, BUSINESS_POSTAL_ADDRESS). No review hold; it is a paid deliverable.
  - First digest: built at the next run after the purchase is seen (within 1 business day). Covers the last 7 days of city records (Boston's feed trails by about a week, so its 7 days end at its newest record).
  - Weekly digest: Mondays (New York date). Chicago looks back 10 days, Boston 21; records a subscriber already received are never repeated. If nothing is new, nothing is sent.
  - Each email lists only fields copied from the city inspection record (business, address, date, result, the inspector's note) plus a CSV attachment, and carries the AI disclosure and unsubscribe/manage links.
  - A row is marked `sent` only after the provider accepts the email. A failed send stays queued and retries next run; Resend's Idempotency-Key (`pest-outbox-<id>`) prevents a double send.
  - With no active pest subscribers and nothing queued the step makes no network call and sends nothing.
- Other commands: `pest subscribers`, `pest outbox [--all]`, `pest cancel --id N` (cancel a queued digest before it sends), `pest run --dry-run` (works on a throw-away copy of the database and sends nothing; the workflow's dry-run input uses it).
- Sources: Chicago Food Inspections (Socrata 4ijn-s7e5, violation 38 'insects/rodents'); Boston Food Establishment Inspections (CKAN resource 4582bec6-2b4f-4f9e-bc55-cbaa73117f4c, 'Controlling Pests').
