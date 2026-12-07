# Niche feeds: roofing, signage (and solar, measured but not sold)

Same $79/month weekday digest, same pipeline, same Stripe Payment Link. A
subscriber picks **Roofing** or **Signage** in the "Your trade" dropdown and
**Boston** or **Chicago** in "City to watch" at checkout. The rules live in
`permit_bot/niches.py`; tests on real records are in `tests/test_niches.py`.

## Demand measured on live data (Dec 7, 2026)

Window: last 30 days. Chicago `ydr8-5enu` issue dates Nov 7 – Dec 6 (1,730 records at $1K+).
Boston CKAN `6ddcd912-…` issue dates Nov 7 – Dec 3 (2,586 records; the Boston feed lags a few days).
Counts are permits that pass the commercial screen (houses, 1–7 family buildings and
certificates of occupancy are dropped) AND the niche rule. Per week = count × 7 / 30.

| Niche | City | $10K+ | $25K+ | $50K+ | $100K+ |
|---|---|---|---|---|---|
| Roofing | Chicago | 69 (16.1/wk) | 50 (11.7/wk) | **21 (4.9/wk)** | 15 (3.5/wk) |
| Roofing | Boston | 30 (7.0/wk) | 21 (4.9/wk) | **16 (3.7/wk)** | 8 (1.9/wk) |
| Signage | Chicago | 50 (11.7/wk) | **28 (6.5/wk)** | 23 (5.4/wk) | 22 (5.1/wk) |
| Signage | Boston | 20 (4.7/wk) | **13 (3.0/wk)** | 11 (2.6/wk) | 10 (2.3/wk) |
| Solar | Chicago | 8 (1.9/wk) | 7 (1.6/wk) | 5 (1.2/wk) | 4 (0.9/wk) |
| Solar | Boston | 12 (2.8/wk) | 11 (2.6/wk) | 10 (2.3/wk) | 3 (0.7/wk) |

**Kept (bold = default floor):**
- **Roofing, Chicago and Boston, $50K+.** At $100K Boston drops to ~2/week. Under $50K the extra
  records are mostly small flat roofs on 2–3 flats.
- **Signage, Chicago and Boston, $25K+.** Sign jobs are small; most actual sign permits are
  $10K–$30K. Boston is the thinnest kept feed (~3/week) and should be watched.

**Dropped: Solar, both cities.** Commercial solar is under 2 a week in Chicago (8 in 30 days at any
value: a CPS school, two Public Storage roofs, a bank, a few commercial roofs) and under 1 a week in
Boston at $100K+. Boston's lower-value solar permits are small arrays on apartment buildings.
Every solar permit is also filed by the installer that already won the job, so it is competitor
intel, not an open bid. The classifier is built and tested, so solar can be switched on later.

## What counts, and what is honest about it

Roofing feed:
- Re-roof permits (Chicago express "Reroofing", Boston worktype ROOF). The roofer has usually already
  been hired; the digest says so and frames these as market intel (who is re-roofing which buildings,
  owners worth knowing).
- Roof work inside a larger job (roof framing, roof assembly, membrane) — the roofing sub may be open.
- Real new buildings (not "foundation only", "underground MEP only", parking lots, guardhouses).

Signage feed:
- Sign permits (Chicago permit type SIGNS, Boston SIGNES). Usually already awarded; market intel.
- Jobs that say signage is coming ("Signage to be filed under a separate application").
- Businesses moving into street-facing space: tenant fit-out / build-out / change of occupancy /
  white box / "new restaurant", only when the record names a storefront use (retail, restaurant,
  bakery, clinic, ground floor, ...). Office build-outs on upper floors are excluded.
- New commercial buildings with retail/restaurant/office space.

False positives found while reading samples, and now rejected (each has a test):
rooftop HVAC units, masonry parapet tuckpointing, "new roof deck" carpentry, certificates of
occupancy, exit/fire/parking signs, upper-floor office build-outs, "for new IDF rooms",
parking-lot "new construction", foundation/underground-only slices, Boston 1-3/1-4 family homes,
Chicago's house-sized "Small-Scale Solar PV" express permits.

## Setup changes
- Checkout: nothing new in Stripe. The existing Payment Link already offers Roofing and Signage, and
  Boston and Chicago. `stripe_billing.py` gives a niche subscriber the niche floor ($50K roofing,
  $25K signage) unless metadata sets `min_valuation`. Existing HVAC / electrical / fit-out
  subscribers keep the $100K default.
- Boston 1-3, 1-4 and 1-7 family occupancy codes are now screened out like 1-2 family (this also
  tightens the other trades).
