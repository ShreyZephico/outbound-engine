# Outbound Engine v2 — Deployment hand-off

**Prepared by:** Shrey Shah (with Claude), 18 Dec 2026
**Handed over to:** Saurabh Panja (technical lead) — to plan, implement and deploy
**Branch:** `deploy/vultr-prod` (created from `release/outbound-engine-v2-final`)
**Status:** Research and planning only. **No application code has been changed yet. Nothing is deployed.**

---

## What is in this folder

| File | What it is | Read it when |
|---|---|---|
| `README.md` | This hand-off note | First |
| `BRIEF.md` | The original requirements brief for the deployment, unchanged | To see the original goals and constraints |
| `RESEARCH.md` | All research and decisions: hosting options and prices, the recommendation, SQLite vs Postgres, DNS/email findings, Zoho settings, sending volume, Vultr MCP, risks, open questions, sources | Before planning |
| `DEPLOYMENT_PLAN.md` | Draft step-by-step deployment and operations plan with copy-paste commands (server setup, firewall, Docker, compose, HTTPS, backups, Litestream, monitoring, updates, rollback) | While planning / reviewing |
| `DEPLOY_PROMPT.md` | The full implementation prompt to give to Claude Code. Part A = code and config changes; Part B = guided deployment to Vultr | When ready to implement |

## Decisions already made (details and reasons in `RESEARCH.md`)

1. **Host:** Vultr Cloud Compute, Regular, 1 vCPU / 1 GB RAM / 25 GB SSD, India region (Mumbai, Delhi or Bangalore), Ubuntu 24.04, Auto Backups on. About **$6/month**. Add 2 GB swap. Resize to 2 GB ($10/month) if RAM use stays above ~70%.
2. **Database:** stay on **SQLite** (WAL mode) + **Litestream** continuous replication to Cloudflare R2 + nightly `sqlite3 .backup` + Vultr Auto Backups. Do not move to Postgres now.
3. **Dashboard URL:** `https://outbound.partners.zephico.com` (Caddy, automatic HTTPS). The A record still has to be created (DNS for zephico.com appears to be on Netlify).
4. **Sending mailbox:** `saurabh@partners.zephico.com` on Zoho Mail (India data centre, organisation account). SMTP `smtppro.zoho.in` (465 SSL / 587 STARTTLS), IMAP `imappro.zoho.in` (993 SSL). SPF, DKIM, DMARC and MX for `partners.zephico.com` are **already live and correct**.
5. **Daily cap:** the mailbox is already warmed up → start at **40/day, +5 every 3 days, max 55/day per mailbox**, counting first emails AND follow-ups. Scale later by adding mailboxes, not by raising one inbox.
6. **Safety:** exactly one running instance (file lock + fixed container name + `workers=1`), idempotent sending (`sending` state committed before SMTP), DRY_RUN-first rollout.

## How to continue

1. Read `RESEARCH.md`, then `DEPLOYMENT_PLAN.md`.
2. Answer the open questions at the end of `RESEARCH.md` (Zoho SMTP vs API in code, SQLite file name, off-site backup target, Zoho plan sending limit, who manages Netlify DNS, Vultr account owner, Slack channel).
3. Open Claude Code in this repo, check out `deploy/vultr-prod`, and give it the contents of `DEPLOY_PROMPT.md`. It will first explain how the code works today, then do Part A (code + config + tests + `DEPLOY.md`), push, and wait.
4. Review the diff — especially the duplicate-send protection (Task 2) and the daily cap (Task 4).
5. Say "go" for Part B; Claude Code walks through the deployment one phase at a time and stops for approval before risky steps (server setup, DNS, secrets, switching `DRY_RUN` to `false`).

## Important warnings

- **Never** run a second copy of the engine with real keys and `RUN_SCHEDULER=true` (including on a laptop). Two copies = duplicate emails to prospects.
- API keys (Anthropic, Apollo, Slack, Zoho) must **never** be committed or baked into the image. `.env` files are created by hand on the server with `chmod 600`.
- Prices and plan details in `RESEARCH.md` were checked on 18 Dec 2026 and can change. Re-check before buying.
