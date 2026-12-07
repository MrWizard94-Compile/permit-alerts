# One-time 30-day permit report ($20)

A buyer pays once ($20, no subscription), picks a **city** (Chicago or Boston) and a **trade** (HVAC,
electrical, fit-out, roofing or signage) at checkout, and gets an email with:

- a short plain-English summary of the last 30 days of real commercial permits for that city and trade,
- the ten largest permits in the email, and **every** matching permit in an attached CSV,
- an offer for the $79/month weekday digest.

Same valuation floors as the digest (docs/NICHES.md): **$100K+**, roofing **$50K+**, signage **$25K+**.
Plumbing is not a trade permit_bot supports; solar is measured but not sold, so neither is offered.

## Honesty rules (same as the digest)

- Permit number, address, valuation, contact and date are copied from the city's open-data record. Nothing
  downstream edits them. The only change in the CSV is a leading `'` on a text cell that starts with `= + - @`
  so a spreadsheet cannot run it as a formula.
- Every number in the summary (counts, total, median, weekly counts, repeat names) is computed by code from the
  same records. The summary also prints the screening funnel (records at the floor, certificates of occupancy
  dropped, houses/small residential dropped, commercial jobs for other trades, matched).
- Certificates of occupancy are dropped (the work is finished), as in the niche feeds.
- A thin month is a thin report. Under 10 permits the report says so; zero permits says so and the CSV holds only
  its header row. City feeds lag (Boston by a few days): the report prints the date of the newest record it saw.
- Scope and fit notes are written by automated rules, or by an AI model if an LLM key is set (its text is rejected if it
  adds numbers or dollar amounts that are not in the record). The report says which. AI disclosure is in every report.

## Make a report by hand (sends nothing)

```
python -m permit_bot permit-report --city boston --trade hvac --out reports
```

Writes `<city>-<trade>-<date>.csv/.md/.html/.txt/.json` plus `raw_*.json` (the untouched city records, for re-checking).
`--days` (default 30), `--max-items` (permits listed in the email body, default 10), `--from-raw` (rebuild offline).

## Automatic delivery (prepared, OFF by default)

`.github/workflows/report-delivery.yml` runs hourly **only when** the repository variable
`REPORT_DELIVERY_ENABLED` is `true`. It needs `REPORT_PAYMENT_LINK_ID` (the `plink_...` id of the $20 link, not the
$79 digest link). Each run:

1. lists Checkout Sessions created by that payment link (read-only Stripe key, Checkout Sessions: Read),
2. keeps sessions that are `complete`, `paid`, in one-time `payment` mode,
3. reads the `city` and `trade` dropdowns and the buyer's email,
4. builds the report from live city data and emails it with Resend (summary in the body, CSV attached),
5. records the session id (encrypted file on the `report-state` branch) so nothing is sent twice. Resend also gets an
   `Idempotency-Key: report-<session id>`.

An order it cannot fulfil (unknown city/trade, no email) is **not** emailed: the run fails so GitHub emails the owner.
A failed send is retried on the next run. Thin or empty reports are listed in the run output so the owner can decide on a refund.

Test without sending: Actions -> *One-time report delivery* -> Run workflow (dry run is the default), or locally
`python -m permit_bot report-deliver --dry-run --payment-link-id plink_...`.
The $79 digest webhook/sync ignores one-time `payment` sessions, so a report order never creates a digest subscriber.

## Not covered

- Refunds/disputes are not checked before delivery (the report goes out minutes after payment).
- The email goes to the address Stripe collected at checkout.
