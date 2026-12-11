# Outbound Engine v2 — Apollo → Claude → Zoho Mail (+ LinkedIn signals)

A working, self-hosted implementation of the 4-loop outbound architecture. One Python service
(FastAPI + a built-in scheduler) holds the keys, sends the emails through Zoho Mail and reads the replies from its inbox, keeps state in SQLite
or Postgres, and calls Claude for every judgement: ICP fit, copy, reply triage and reply drafting.

```
          06:00 daily                         inbox poll (2 min)                 00:05 daily
┌──────────────────────────┐        ┌──────────────────────────────┐     ┌─────────────────────────┐
│ LOOP A  Apollo orgs →    │        │ LOOP C  Zoho inbox reply →   │     │ LOOP D  analytics →     │
│ dedupe → people → verify │        │ persist → thread → Claude    │     │ bounce/unsub breaker →  │
│ LOOP B  LinkedIn signals │        │ triage → route:              │     │ pause + halt sourcing   │
│ → Claude ICP gate (fast) │        │  HARD_NO   block + DNC       │     │ every N sends: reply    │
│ → Claude copy (writer)   │──────▶ │  OOO       re-engage later   │     │ rate per angle → Claude │
│ → QA gate → 3-email seq. │ leads  │  NOT_NOW   re-engage later   │     │ writes new copy rules   │
└──────────────────────────┘        │  REFERRAL  human             │     └─────────────────────────┘
                                    │  INFO      KB draft → delay  │
                                    │  HIGH      lock → human now  │
                                    │  unsure    human             │
                                    └──────────────────────────────┘
```

## 60-second proof it works (no keys needed)

```bash
pip install -e ".[dev]"
outbound demo          # full simulation: sourcing → copy → 7 reply types → delayed sends → breaker → learning
pytest -q              # 52 tests: API request shapes, routing, timing, guardrails, web app
```

## Go-live runbook

1. **Install** — `pip install -e .` (or Docker, below), then `outbound init` to create `.env` + DB.
2. **Describe your business** — edit `config/icp.yaml` (offer, ICP, Apollo filters, copy rules) and put
   product / pricing / FAQ text in `config/knowledge_base/*.md`. Claude only answers prospect questions
   from that folder; anything else goes to a human.
3. **Suppress** — add customers, open deals, partners, competitors and your own domains to `config/suppression.txt`.
4. **Keys** — fill `.env`: `ANTHROPIC_API_KEY`, `APOLLO_API_KEY` (a *master* key — search endpoints need it),
   the four `ZOHO_*` values (next section), `ZOHO_FROM_EMAIL`, `SENDER_NAME`, `SLACK_WEBHOOK_URL`, `ADMIN_PASSWORD`.
5. **Connect Zoho Mail** (next section), then run `outbound doctor` until there are no FAIL lines.
6. **Dry run** — keep `DRY_RUN=true`, run `outbound source --limit 10`, open `http://localhost:8000/review`
   (after `outbound serve`) and read every email. Tune `icp.yaml` until you'd send all of them.
7. **First live batch** — `outbound zoho-test --send` mails you a test message. Then start 10–20 leads by hand
   from `/review` (or `outbound push`).
8. **Turn on autopilot** — `DRY_RUN=false`, a small `DAILY_NEW_LEADS` (20–30), deploy with a public HTTPS URL
   (set `PUBLIC_BASE_URL` so emails carry a working unsubscribe link). Keep `AUTO_REPLY_ENABLED=false` for the first 1–2 weeks and approve drafts from
   Slack links; switch it on once the drafts stop needing edits.

### Zoho Mail setup

1. In <https://api-console.zoho.in> (use `.com`/`.eu` for other data centers) create a **Self Client**.
2. In *Generate Code* use the scope `ZohoMail.messages.ALL,ZohoMail.accounts.READ,ZohoMail.folders.READ`
   (10 minutes) and copy the code.
3. Turn the code into a refresh token (valid until you revoke it) with one POST to
   `https://accounts.zoho.in/oauth/v2/token` (`grant_type=authorization_code`, `client_id`, `client_secret`, `code`).
4. Put `ZOHO_DC`, `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN` and `ZOHO_FROM_EMAIL` in `.env`
   (secrets live only in `.env`, which is git-ignored). `outbound zoho-test` checks the connection.

**How sending works.** Zoho has no campaigns, so the engine runs the sequence itself: email 1 goes out inside the
prospect's business hours, email 2 after `SEQUENCE_DELAYS_DAYS` business days (default 3), email 3 after 4 more.
Emails 2 and 3 are sent as replies in the same thread. Each email gets your signature (`SENDER_NAME`, the role
and company from `icp.yaml`) and an unsubscribe line (a link when `PUBLIC_BASE_URL` is public, otherwise "reply
unsubscribe"). The sequence stops by itself the moment the prospect replies, bounces or opts out.

**Daily cap with warm-up.** The first sending day allows `SEND_START_LIMIT` (5) emails, then `SEND_RAMP_PER_DAY` (2)
more each day up to `DAILY_SEND_LIMIT` (30). Emails over the cap wait until the next business day.

**Replies and bounces.** Zoho cannot push, so the engine checks the inbox every `INBOX_POLL_SECONDS` (120).
It only opens mail from addresses it has emailed, plus delivery-failure notices; every other message in the
mailbox is never read or stored. The first poll after a fresh install starts from "now" (no history import).

### Sizing `DAILY_NEW_LEADS`

`sends/day = inboxes × your daily limit (30 max)`. With a 3-step sequence each lead costs ~3 sends, so
`new leads/day ≈ inboxes × 30 / 3`. Example: 5 warmed inboxes → ~150 sends → ~50 new leads/day.
`DAILY_NEW_LEADS` is the size of the *uncontacted* buffer the engine keeps topped up.

## What it does that v1's pseudocode didn't

| Area | v1 design | v2 (this code) |
|---|---|---|
| Apollo paging | re-queried page 1 daily → after day 1 every org is a duplicate | cursor stored in DB, continues where it left off; alerts when the ICP is exhausted |
| Apollo emails | people search assumed to return emails | search (free) → `people/match` enrichment (credits) only for top candidates; only `verified` kept; per-run credit cap |
| LinkedIn | Proxycurl | Proxycurl shut down in 2025. Pluggable provider (Apify actors, tolerant parser); Apollo headline used when none; never your own account |
| Claude output | "respond strictly in JSON" + parse | Structured Outputs (JSON Schema) with automatic fallback to forced tool use; pydantic validation |
| Cost | one big model call per lead | fast model scores first; writer model only for leads that pass |
| Hallucination | — | deterministic QA gate: word limits, banned phrases, placeholders, links, and every cited fact must trace back to the data |
| Inbox events | processed inline | persisted first, deduped by message id, processed in background, retried by scheduler |
| Reply buckets | 4 | 7: HARD_NO, OOO, NOT_NOW, REFERRAL, INFO_REQUEST, HIGH_INTENT, OTHER; low confidence → human |
| Info replies | "query vector DB" | whole KB if small, BM25 if large; answers only from KB; pricing/legal/security → human |
| Delayed replies | `schedule_delayed_reply` (undefined) | DB-backed queue; prospect-timezone business hours; cancelled if they write again |
| OOO | "pause sequence" | any reply stops the sequence; engine writes in-thread the business day after return |
| Human approval | mentioned | approval queue + Slack links + edit-before-send page; HIGH_INTENT threads locked |
| Spam-rate breaker | `spam_rate > 0.3%` | complaint rate isn't available; breaker uses bounce + unsubscribe rate from the engine's own records with a minimum sample, and stops all sending; watch Google Postmaster Tools yourself |
| A/B learning | "feed patterns back" | reply + positive rate per copy angle (min sample) → Claude writes guidelines → injected into the copy prompt |
| Model IDs | `claude-3-5-sonnet-20241022` (retired) | `claude-sonnet-5-5` / `claude-haiku-5-5`, configurable |

## Things to verify on your first live run

These are the spots where third-party APIs change without notice. Each one is isolated in a single
function and either self-heals or is configurable:

1. **Apollo people search path** — defaults to `/mixed_people/api_search`, auto-falls back to `/mixed_people/search` on 404 (`APOLLO_PEOPLE_SEARCH_PATH`).
2. **Apollo filter names** — `icp.yaml` keys are sent as-is in the JSON body. If a search returns everything, a filter name is wrong; check Apollo's API docs.
3. **Zoho reply threading** — emails 2 and 3 use Zoho's reply endpoint; if Zoho refuses it the engine falls back to a normal send with the same subject. Check the first follow-up lands in the same thread.
4. **Bounce notices** — detected from mailer-daemon/postmaster mail naming a lead's address. After the first real bounce check the lead turned `BOUNCED`.
5. **Apify actor output** — actors differ. Run one profile through `outbound show <id>` and check `signals`.
6. **Email rendering** — send step 1 to yourself before scaling.

## Operating it

| Command | What it does |
|---|---|
| `outbound serve` | dashboard + scheduler + inbox poller (one worker on purpose) |
| `outbound zoho-test [--send]` | check Zoho; `--send` mails a test message to `ZOHO_TEST_TO` |
| `outbound source [--limit N]` | run Loop A+B now |
| `outbound leads [--status READY]` / `outbound show <id\|email>` | inspect leads, copy, replies, audit trail |
| `outbound push [--id N]` | start the email sequence for READY leads |
| `outbound tick` | check the inbox, process replies, send due emails once |
| `outbound approvals` / `approve <id> [--body-file f]` / `reject <id>` | approval queue from the terminal |
| `outbound simulate-reply --email x --text "..."` | push a fake reply through Loop C |
| `outbound guardrails` · `outbound learn --force` | run Loop D now |
| `outbound circuit status\|reset` | breaker state; reset after fixing deliverability |
| `outbound export-linkedin [--mark-done]` | CSV of AI-written connection notes to send by hand |

Web: `/review` (dashboard, login required), `/u/<token>` (public unsubscribe page), `/approvals/{id}` (edit + send), `/stats` (JSON), `/linkedin-tasks.csv`, `/health`.

**Deploy:** `docker compose up -d --build` on any small VPS (with Caddy/Nginx for HTTPS), or Railway / Render /
Fly.io with a persistent volume for `data/` (or a Postgres `DATABASE_URL`, e.g. Supabase). Keep exactly one instance.

## LinkedIn, honestly

The engine uses LinkedIn **for research only** (headline, about, recent posts via a third-party provider) and
writes a ≤280-char connection note per lead that you send by hand from the CSV. It does not automate
connection requests or DMs: that's against LinkedIn's terms and the fastest way to lose the account. If you use a
LinkedIn sequencing tool you trust, the notes are in `leads.linkedin_note`.

## Deliverability and compliance

Separate sending domains (never your root domain), SPF + DKIM + DMARC on each, 14–21 days of warm-up,
a slow ramp (5, 7, 9 ... up to 30 sends per inbox per day), no tracking pixels or tracked links in cold steps, honour every opt-out
(the engine blocks and suppresses automatically). Cold email rules differ by country: US CAN-SPAM, UK/EU
GDPR + PECR (legitimate-interest basis, clear opt-out), Canada CASL (stricter consent rules), India DPDP Act.
Check the rules for each region in `organization_locations` with someone qualified. This is not legal advice.

## Project layout

```
outbound/
  config.py         env + icp.yaml               db.py        state (SQLAlchemy; SQLite/Postgres)
  engine.py         wiring                       scheduler.py restart-safe daily jobs + queue drain
  clients/          apollo, zoho (mail), linkedin (Apify), slack, http (retry/backoff)
  brain/            claude.py (structured outputs), prompts.py, schemas.py, fake.py (offline)
  loops/            sourcing.py (A+B), sending.py (sequence), inbox.py (poller), replies.py (C + queue), guardrails.py (D)
  copy_check.py     QA gate        kb.py   knowledge base       timing.py  delays + business hours
  app.py            dashboard, approvals, unsubscribe                cli.py / demo.py
config/             icp.yaml, knowledge_base/, suppression.txt
tests/              52 tests, no network
```
