# WPAI Permit Alerts

**Applying to Grok for Builders?** Read [About me and this project](ABOUT-ME.md) for who built this and how.

Every weekday at 7:00 AM New York time, each paying contractor gets an email (or Slack message). It lists **new commercial building permits worth $100k or more** in their city that fit their trade (HVAC, electrical, signage, roofing, or fit-out). Each lead is three lines:

1. **Permit # | Address | Valuation | Listed contact**: copied exactly from the city's public data, never written by AI.
2. **Scope**: what the job is, in plain English.
3. **Why it fits**: why it's a lead for that client's trade.

Price: $79/month per client. Fixed running cost: **$0/month** with the recommended setup below.

---

**Also sold: a one-time 30-day permit report** (one city + one trade, CSV + summary, $20). See [docs/REPORT.md](docs/REPORT.md).

---

## More of my work

WPAI Permit Alerts is one part of WPAI MicroBiz, a small business run almost entirely by Grok Bot agents for Wizard Productions AI Studio. More of what I'm building:

- [Apify Store tools](https://apify.com/wpai_microbiz): three pay-per-result data tools covering building permits (Chicago, Boston, NYC), restaurant and food store pest citations, and New York new business filings
- [Strata](https://github.com/MrWizard94-Compile/Strata): an original Rust voxel engine and game, my first-priority project
- [Aether](https://github.com/MrWizard94-Compile/Aether): a programming language and toolchain built for AI-primary authorship
- [WPAI Constitution](https://github.com/MrWizard94-Compile/Agents-Constitution): the governance rules every one of my AI agents follows
- [All my repos](https://github.com/MrWizard94-Compile)

AI agents write most of the code here. I direct, review and decide what ships.

## How it works

| Step | What happens | Code |
|---|---|---|
| Billing sync | Pulls new Stripe sign-ups and cancellations, then updates the `clients` table | `permit_bot/stripe_billing.py` |
| Scout | Downloads recent permits from each city's free open-data API (with retries), keeps $100k+, and skips any it has seen before | `permit_bot/sources.py`, `http_client.py` |
| Analyst | Drops single-family houses and writes the scope and why-it-fits text. Uses a cheap AI model if a key is set, otherwise built-in rules | `permit_bot/analyst.py`, `trades.py` |
| Dispatch | Builds each client's digest (filtered by city, trade and minimum value) and sends it by email or Slack. Remembers what each client already got | `permit_bot/pipeline.py`, `render.py`, `dispatch.py` |

Everything is stored in one SQLite file, `state/seen_permits.db`. It holds the permits already seen, the clients, the log of what was sent to whom, Stripe events, run history, and AI cost.

### Safety rules built in
- **No made-up facts.** The AI never even sees the permit number, address, valuation or contact. Those four are printed straight from the city's record, and anything missing says "not listed". If the AI's text includes dollar amounts or numbers that aren't in the record, it's thrown out and the rule-based text is used instead.
- **One problem doesn't stop the run.** If a city's API is down (Socrata does maintenance overnight), we retry with growing waits. If it's still down, we skip that city, tell its clients in the digest, and catch up the next day. One client's failed email doesn't block the others.
- **No repeats.** A permit is never sent to the same client twice. A delivery is recorded only after the send succeeds, so failures are retried.
- **Secrets stay out of the code.** API keys live only in environment variables, `.env` (never committed) or GitHub Secrets.

---

## Cities (all verified with live API calls on Dec 7, 2026)

| Key | City | Dataset | Date field | Cost field | Contact shown | Typical $100k+ volume |
|---|---|---|---|---|---|---|
| `nyc` | New York City | DOB NOW Build Job Filings `w9ak-ipjd` | `filing_date` (only server-side filter) | `initial_cost` (text, so filtered locally) | Owner + applicant (architect/engineer) | Low right now: about 1 per business day |
| `chicago` | Chicago | Building Permits `ydr8-5enu` | `issue_date` | `reported_cost` | General contractor / owner / architect | About 20 per business day |
| `boston` | Boston | Approved Building Permits, CKAN resource `6ddcd912-32a0-43df-9908-63574f8c7e77` | `issued_date` | `declared_valuation` (text like "$45,219.30") | Applicant | About 15–20 per business day |
| `seattle` | Seattle | Building Permits `76t5-zqzr` | `issueddate` | `estprojectcost` | Contractor company + link to city record | About 7 per day, many of them houses |
| `los_angeles` | Los Angeles | Building Permits Issued 2020–Present `pi9x-tg5x` | `issue_date` | `valuation` (text) | Not published (shows "not listed") | Updated about weekly |
| `austin` | Austin | Issued Construction Permits `3syk-w9eu` | `issue_date` | `total_job_valuation` | Contractor company, trade and phone + link | 1–4 per day |

Adding a city means adding one `Source(...)` entry and a small function that maps its fields (see `sources.py`).

---

## Try it on your computer (no accounts needed)

```bash
cd app
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python -m pytest -q                                   # run the tests
python -m permit_bot run --mock                       # fake data, offline, prints digests
python -m permit_bot run --dry-run --cities chicago   # REAL data, prints instead of sending
python -m permit_bot sources --check                  # checks each city's API is answering
python -m permit_bot sample --cities nyc,chicago --trade hvac --out ../samples   # real sample digest files
```

Manage clients by hand (Stripe does this automatically once it's connected):

```bash
python -m permit_bot clients add --name "Acme Mechanical" --email owner@acme.com --cities chicago --trades hvac,electrical --min-valuation 150000
python -m permit_bot clients add --name "Sign Co" --cities nyc --trades signage --channel slack --slack-webhook https://hooks.slack.com/services/...
python -m permit_bot clients list
python -m permit_bot clients pause --id 2
python -m permit_bot report        # the 5-line Monday CEO report
```

Trades: `hvac`, `electrical`, `signage`, `roofing`, `fitout`, `solar` (built, not sold yet). Roofing, signage and solar use the strict niche rules in `permit_bot/niches.py`; see `docs/NICHES.md`. Cities: `nyc`, `chicago`, `boston`, `seattle`, `los_angeles`, `austin`.

---

## Going live (in order; nothing here has been done yet)

1. **Private GitHub repo.** Put the contents of `app/` in a new **private** repo. GitHub Actions is free for this: each run takes about 1–3 minutes, well inside the 2,000 free minutes a month.
2. **GitHub Secrets** (Settings → Secrets and variables → Actions):
   - `STATE_ENCRYPTION_KEY` (any long random string; keep a copy somewhere safe)
   - `BOT_CONTACT_EMAIL`, `DIGEST_FROM_EMAIL`, `BUSINESS_POSTAL_ADDRESS`, `MANAGE_SUBSCRIPTION_URL`
   - Email: `RESEND_API_KEY` *or* `SMTP_HOST`/`SMTP_USER`/`SMTP_PASS`
   - Optional: `GEMINI_API_KEY` (or `OPENAI_API_KEY`/`ANTHROPIC_API_KEY`), `SOCRATA_APP_TOKEN`
   - `STRIPE_SECRET_KEY`
3. **Test it.** Actions tab → "Daily permit digest" → *Run workflow*. Dry run is ticked by default, so it only prints.
4. **Stripe.** Create one Product, "Permit Alerts", at $79/month, and a **Payment Link** with three custom fields:
   - `city` (dropdown: nyc, chicago, boston, seattle, los_angeles, austin)
   - `trade` (dropdown: hvac, electrical, signage, roofing, fitout)
   - `slackwebhook` (optional text; leave blank to get email)

   Turn on the customer portal and put its link in `MANAGE_SUBSCRIPTION_URL`.
5. After that, the 7 AM run sends for real every weekday.

### How the schedule handles daylight saving time
GitHub cron runs on UTC time and is sometimes late. The workflow fires at **11:00 and 12:00 UTC** on weekdays. One of those is 7:00 AM in New York (EDT in summer, EST in winter). The app's guard runs on the first trigger at or after 7:00 AM New York time and skips the other one ("already ran today"). A trigger that starts 40 minutes late still sends.

### Where the database lives
GitHub Actions starts every run on a blank machine, so the database has to be saved somewhere between runs:
- After each run, the SQLite file is **encrypted** (AES-256, key = `STATE_ENCRYPTION_KEY`) and force-pushed as a single commit to a `bot-state` branch, so the repo never grows. It's restored at the start of the next run.
- If the restore can't decrypt, the run **stops**. It won't start over with an empty database, because that would resend everything.
- A 30-day encrypted backup is also kept as a workflow artifact.

---

## The Stripe webhook: hosting decision

**Recommendation: don't host the webhook at first. Cost: $0.**

GitHub Actions can't *receive* webhooks. So each morning the daily job calls Stripe's Events API (`stripe-sync`, automatic in every live run) and replays any new `checkout.session.completed`, `customer.subscription.deleted` and `customer.subscription.updated` events. It uses **the exact same handler** as the webhook listener. Stripe keeps events for 30 days, and each event is applied only once.

What this means for clients:
- Someone who pays at 3 PM gets their first digest at 7 AM the next weekday, which is when digests go out anyway.
- A cancellation takes effect before the next send.
- There's no second database to keep in sync, nothing to keep running, and no server to secure.

Why not a free serverless host (Vercel, Render free, and similar)? Those have no persistent disk, so the webhook would need a *second*, hosted database shared with the cron job. That adds an account, a dependency and a sync problem, and gains almost nothing for a daily product.

**When to host it:** if you later want instant actions (for example a welcome email within a minute of payment), run `webhook/app.py` and the daily job on **one small VPS (about $4–6/month, needs your approval)** sharing the same SQLite file (it uses WAL mode with a busy-timeout for this). No code changes needed:

```bash
pip install gunicorn
STRIPE_WEBHOOK_SECRET=whsec_... PERMIT_DB_PATH=/srv/permits/seen_permits.db gunicorn -b 0.0.0.0:8000 'webhook.app:create_app()'
# plus a system cron entry: 0 7 * * 1-5  cd /srv/app && python -m permit_bot run --scheduled
```

The listener checks Stripe's signature (HMAC-SHA256, 5-minute replay window) and rejects anything unsigned or tampered with. It accepts only `https://hooks.slack.com/` Slack URLs. A client whose checkout was missing the city or trade is created as **paused** with a "NEEDS SETUP" note, and every run prints that note so a person fixes it. Paying clients are never dropped silently.

---

## Monthly costs (estimates)

| Item | Recommended | Cost |
|---|---|---|
| Scheduler + storage | GitHub Actions (private repo) | $0 |
| Webhook hosting | Not needed (Stripe pull mode) | $0 (optional VPS about $5) |
| City data | Public open-data APIs | $0 |
| AI summaries | Gemini 2.5 Flash-Lite (or no key = rules) | About $0.05–0.30/month **total**, not per client: permits are analyzed once and shared by all clients. Every run logs its estimated cost |
| Email | Resend free tier (3,000/month) or your own SMTP | $0 (needs a verified sending domain) |
| Stripe | Pay-as-you-go | About $3.15 per $79 charge (2.9% + 30¢ card fee, plus 0.7% Billing) |

With 7 clients that's about $531/month net of Stripe fees, or roughly **$122/week**. Six clients is about $105/week.

---

## Files

```
app/
  permit_bot/        the bot (run with: python -m permit_bot ...)
  webhook/app.py     Stripe webhook listener (Flask)
  tests/             47 pytest tests (filtering, dedup, client matching, webhook signatures, 503 handling, no-fabrication)
  .github/workflows/digest.yml   free weekday 7 AM cron
  .env.example       every setting, no real values
```
