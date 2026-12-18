# Prompt for Claude Code — Outbound Engine v2: production setup + Vultr deployment

> **How to use:** open Claude Code in this repository, check out branch `deploy/vultr-prod`, and paste everything below the line as the prompt. "I / me" in this prompt means the person running it (the technical lead, Saurabh Panja). Written 18 Dec 2026 by Shrey Shah (with Claude); the research behind it is in `docs/deployment/RESEARCH.md`.

---

You are a senior backend / DevOps engineer working in this repository. Your job: make "Outbound Engine v2" production-ready and prepare (then, with my approval, perform) its deployment to a single Vultr VPS.

**Read these first** — they hold the research, decisions and draft commands this prompt is based on, and they win over your own assumptions:
- `docs/deployment/README.md` — hand-off note and decisions
- `docs/deployment/BRIEF.md` — original requirements
- `docs/deployment/RESEARCH.md` — hosting comparison, SQLite decision, DNS/Zoho findings, daily-cap rationale, gotchas, risks, open questions
- `docs/deployment/DEPLOYMENT_PLAN.md` — draft step-by-step plan, reference compose file, scripts
If I have answered the open questions in `RESEARCH.md` §11, use my answers. If not, ask me about any that block a task.

Explain things in simple English. Put every command I must run in a copy-paste code block.

---

## 0. Ground rules (read first)

- **Branch:** work on `deploy/vultr-prod`. It already exists — it was created from `release/outbound-engine-v2-final` (NOT `main`, which is old) and only adds `docs/deployment/`. Check it out and pull. If `release/outbound-engine-v2-final` has new commits since then, tell me and ask before merging them in. If the branch does not exist, create it from `release/outbound-engine-v2-final`. Do ALL work there. Small, clear commits. Push the branch when Part A is done. Do NOT merge, rebase other branches, or open a PR unless I ask.
- **Secrets:** never commit or print API keys, passwords, `.env` files, DB files, backups or image tarballs. Use placeholders in all examples.
- **Do not change what the engine does** (sourcing, scoring, writing, reply classification) except where a task below says so.
- **Hard requirements:** runs 24x7; ONLY ONE instance ever (two = duplicate emails); never send a duplicate email; never lose the database.
- **Stop and ask me** before: any destructive git action, changing the DB schema in a way that cannot be migrated forward safely, any action on the live server (Part B), and switching `DRY_RUN` to `false`.
- If anything below conflicts with how the code actually works, explain the conflict and propose the safest option before changing code.

## 1. Project facts

| Item | Value |
|---|---|
| App | One Python 3.12 process: FastAPI + Uvicorn (`workers=1` on purpose), background Scheduler thread started in the lifespan |
| Entry point | `outbound serve --host 0.0.0.0 --port 8000` |
| Scheduler | tick every 30 s; inbox poll every 120 s; daily jobs 00:05 (guardrails) and 06:00 (sourcing), Asia/Kolkata |
| Integrations | Apollo API (leads), Claude API (scoring, 3-step sequences, reply classification), Zoho Mail (send + inbox), Slack webhook (alerts) |
| DB | SQLAlchemy; SQLite in `/app/data` (Postgres optional — must keep working) |
| Config | `.env` (mounted read-only at `/app/.env`); real env vars override it |
| Image | `outbound-engine:v1`, python:3.12-slim, HEALTHCHECK on `/health`; moved to the server with `docker save` / `docker load` (no registry) |
| Existing files | `Dockerfile`, `docker-compose.yml`, `docker-compose.prod.yml` (engine + Caddy), `Caddyfile` |
| Server | Vultr Cloud Compute, Ubuntu 24.04, amd64, India region, 1 vCPU / 1 GB RAM + 2 GB swap (may be resized to 2 GB) |
| Dashboard domain | `outbound.partners.zephico.com` (A record → server IP; DNS is on Netlify) |
| Sending mailbox | `saurabh@partners.zephico.com` — Zoho Mail, **India data centre, organisation account** |
| Zoho servers | SMTP `smtppro.zoho.in` 465 (SSL) / 587 (STARTTLS); IMAP `imappro.zoho.in` 993 (SSL). Use a Zoho **app-specific password** |
| Email DNS | SPF, DKIM (`zmail._domainkey.partners`), DMARC (`p=quarantine`) and MX for `partners.zephico.com` are already live — do not suggest changing them |
| Mailbox status | Already warmed up — real sending can start at 40/day |

---

## 2. Before writing code

Read the codebase first: startup/lifespan, Scheduler, DB engine/session setup, models/migrations, the email send path, the inbox poller, the daily-cap/warm-up logic, sourcing, and how `PUBLIC_BASE_URL` is used (unsubscribe links?). Then give me a short summary:
1. How a sequence email moves from "due" to "sent" today, and where state is committed.
2. How the daily cap / warm-up is computed and whether it counts follow-ups.
3. The SQLite file name and how migrations are handled.
4. Whether Zoho is used via SMTP/IMAP or the Zoho Mail API, and how hosts/ports are configured.
5. Anything risky you notice for production.

Then continue with the tasks (no need to wait for me unless a ground rule says so).

---

## PART A — Code and config (on branch `deploy/vultr-prod`)

### Task 1 — SQLite hardening (SQLite URLs only; Postgres must still work)
- `connect_args={"check_same_thread": False}`.
- On every connection (SQLAlchemy `connect` event): `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;` (only add `foreign_keys` if it does not break existing data — tell me).

### Task 2 — Never send a duplicate email
- Idempotent send: before calling SMTP/API, set the message to `sending` and COMMIT. On success set `sent`, store the SMTP Message-ID and sent timestamp. On a definite failure set `failed` with the error.
- On startup, never auto-resend anything stuck in `sending`. Mark it `needs_review`, list it on the dashboard if easy, and send ONE Slack alert with the count.
- DB-level guard: a unique constraint (or equivalent) so the same sequence step cannot be sent twice to the same lead. Add a safe forward migration for existing SQLite data (check for existing duplicates first and report them instead of failing).
- Inbox poll must be idempotent too: the same reply (by Message-ID) is never processed or classified twice, and never triggers two auto-replies.

### Task 3 — Single-instance guard
- When the scheduler starts, take a non-blocking exclusive `fcntl.flock` on `/app/data/scheduler.lock`. If already held: log an error, send a Slack alert, and do NOT start the scheduler (web app may still serve `/health` and the dashboard).
- Keep `RUN_SCHEDULER=false` working (for local testing).
- Keep uvicorn `workers=1`; add a comment explaining why.

### Task 4 — Daily cap for an already-warmed mailbox
Replace the hardcoded warm-up (5 + 2/day up to 30) with settings read from env / `.env` (and the YAML config if that is where it lives today):

| Setting | Default |
|---|---|
| `WARMUP_START` | `40` (cap on day 1) |
| `WARMUP_INCREMENT` | `5` |
| `WARMUP_INCREMENT_EVERY_DAYS` | `3` |
| `DAILY_CAP_MAX` | `55` |
| `WARMUP_START_DATE` | empty → day 1 = first day with a real (non-DRY_RUN) send; store that date in the DB so restarts do not reset it |
| `SEND_WINDOW_START` / `SEND_WINDOW_END` | `09:30` / `18:30` (Asia/Kolkata) |

Rules:
- The cap counts ALL sends (first touches + follow-ups) per mailbox per day (Asia/Kolkata).
- Fill order: due follow-ups first; new leads fill the remaining slots. Follow-ups over the cap are deferred to the next day, never dropped.
- DRY_RUN days do not advance the warm-up day counter.
- Spread sends across the send window with random gaps (no bursts).
- Dashboard shows today's cap / sent / remaining; send a daily Slack summary (sent, replies, bounces, unsubscribes, cap tomorrow).
- Circuit breaker unchanged (bounce > 3%, unsubscribe > 1.5%, min 50 sends, 3-day window) — add a test proving it still trips at the new volume.
- Sourcing queues only leads whose Apollo email status is `verified`; skip catch-all/unverified and log how many were skipped.
- Make the code ready for more than one sending mailbox later (cap is per mailbox), but do not build multi-mailbox UI now.

### Task 5 — Zoho settings
- Make SMTP/IMAP host, port and security mode configurable (`ZOHO_SMTP_HOST=smtppro.zoho.in`, `ZOHO_SMTP_PORT=465`, `ZOHO_IMAP_HOST=imappro.zoho.in`, `ZOHO_IMAP_PORT=993`, plus user and app password). Use the variable names that already exist if there are any.
- Sensible timeouts and retries on SMTP/IMAP so a Zoho hiccup never blocks the scheduler thread.
- Every outgoing email: correct `From: saurabh@partners.zephico.com`, a unique Message-ID, and a working unsubscribe link built from `PUBLIC_BASE_URL`; add `List-Unsubscribe` (and `List-Unsubscribe-Post: List-Unsubscribe=One-Click` if the unsubscribe endpoint supports POST). The unsubscribe endpoint must be public and must not require login.

### Task 6 — `docker-compose.prod.yml`
- `engine`: image `outbound-engine:v1`, `container_name: outbound-engine`, `restart: unless-stopped`, mounts `./.env:/app/.env:ro` and `./data:/app/data`, ports ONLY `"127.0.0.1:8000:8000"` (Docker bypasses UFW — never publish 8000 publicly), `TZ=Asia/Kolkata`.
- `caddy`: `caddy:2`, `restart: unless-stopped`, ports 80 and 443, Caddyfile mounted read-only, named volumes `caddy_data:/data` and `caddy_config:/config`, `DOMAIN` passed with `${DOMAIN:?DOMAIN must be set}`. Caddyfile keeps `{$DOMAIN} { reverse_proxy engine:8000 }`; add gzip/zstd and sensible security headers.
- `litestream` sidecar: `litestream/litestream` (pin a version), `command: replicate`, `restart: unless-stopped`, `env_file: litestream.env`, mounts `./data:/data` and `./litestream.yml:/etc/litestream.yml:ro`.
- Validate with `docker compose -f docker-compose.prod.yml config`.

### Task 7 — Litestream (continuous SQLite replication to Cloudflare R2)
- `deploy/litestream.yml`: replicate the real SQLite file to an S3-compatible replica (R2 endpoint `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`, bucket `outbound-backups`, path `litestream`); credentials from env vars `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY`; keep ~14 days of retention.
- `deploy/litestream.env.example` with placeholders only.

### Task 8 — Server scripts in `deploy/`
Bash, `set -euo pipefail`, safe to re-run, comments in simple English, `shellcheck`-clean if shellcheck is available.
- `server-setup.sh` (root, once): apt update/upgrade; unattended security upgrades; timezone Asia/Kolkata; 2 GB swap (skip if present); UFW allowing only 22/80/443; Docker via get.docker.com; `/etc/docker/daemon.json` log rotation (json-file, 10m × 5); install `sqlite3 rclone netcat-openbsd`; create `deploy` user in the docker group with my SSH key copied from root; create `/opt/outbound/{data,backups}` owned by `deploy`; optionally disable SSH password login (ask in a prompt, default yes).
- `check-zoho.sh`: `nc -vz` to `smtppro.zoho.in` 465 and 587 and `imappro.zoho.in` 993; clear PASS/FAIL output.
- `backup.sh`: `sqlite3 .backup` (never `cp`) to `backups/` with timestamp → `PRAGMA integrity_check` on the copy → gzip → delete local copies older than 14 days → `rclone copy` to remote `offsite:outbound-backups/nightly` → Slack alert on any failure.
- `watchdog.sh`: curl `http://127.0.0.1:8000/health`; if it fails twice 30 s apart, post to Slack and restart the engine container. Read `SLACK_WEBHOOK_URL` from `/opt/outbound/ops.env` (chmod 600); never hardcode.
- `update.sh <new-tag> <tarball>`: run `backup.sh` → `docker load` → switch the image tag in compose → `docker compose up -d` → wait up to ~60 s for `/health`; if unhealthy, roll back to the previous tag automatically and alert Slack.
- `rollback.sh <tag> [backup-file]`: switch tag back; if a backup file is given, stop engine, restore it, start again.
- `crontab.example`: watchdog every 5 min; backup at 03:00 IST (must not clash with the 00:05 / 06:00 jobs).
- `ops.env.example` with placeholders.

### Task 9 — Secrets, ignore files, Dockerfile
- `.gitignore` and `.dockerignore` exclude: `.env`, `*.env` (keep `*.env.example`), `data/`, `backups/`, `*.db`, `*.db-wal`, `*.db-shm`, `*.tar`, `*.tar.gz`.
- `.env.example` lists every variable the app reads, with production-safe defaults: `DRY_RUN=true`, `MOCK_MODE=false`, `AUTO_REPLY_ENABLED=false`, `RUN_SCHEDULER=true`, `DOMAIN=outbound.partners.zephico.com`, `PUBLIC_BASE_URL=https://outbound.partners.zephico.com`, the Zoho settings from Task 5 and the cap settings from Task 4. Placeholders for all keys.
- Dockerfile: builds for `linux/amd64`; runs as a non-root user with a fixed UID (tell me the UID so I can `chown` the data folder); `/app/data` writable; HEALTHCHECK kept; no secrets copied in. Build it and list `/app` inside the image to prove no `.env` is baked in.
- `/health` must stay public and cheap, and must report scheduler running/not running and DB reachable, without leaking secrets.

### Task 10 — `DEPLOY.md` runbook
Simple English, numbered steps, every command in a copy-paste block. Cover:
1. Create the Vultr server (Cloud Compute → Regular → India region → Ubuntu 24.04 → 1 GB, Auto Backups ON, SSH key).
2. Run `server-setup.sh`; log in as `deploy`.
3. Run `check-zoho.sh`.
4. DNS: Netlify → zephico.com → add A record `outbound.partners` → server IP; verify with `dig` against 1.1.1.1 and 8.8.8.8 before starting Caddy.
5. Laptop: `docker build --platform linux/amd64`, `docker save | gzip`, `scp` image + compose + Caddyfile + `deploy/` to `/opt/outbound`.
6. Create `.env`, `litestream.env`, `ops.env` on the server (`chmod 600`); R2 bucket + API token steps; `rclone config` for the `offsite` remote.
7. `docker compose up -d`; verify `https://outbound.partners.zephico.com/health`; prove port 8000 is NOT reachable from outside.
8. DRY_RUN-first rollout (see Part B checklist). After any `.env` edit always `docker compose up -d --force-recreate engine`.
9. Install crontab; add UptimeRobot (free) on `/health`.
10. Updates (`update.sh`) and rollback (`rollback.sh`).
11. Restore: from Litestream (exact `litestream restore` command) and from nightly backups; monthly restore test.
12. mail-tester.com check (SPF/DKIM/DMARC pass, score ≥ 9/10) before real sending.
13. Risks table: duplicate instance, duplicate send after crash, lost DB, deliverability (bounces, Zoho limits, main-domain protection), secrets leakage, exposed dashboard — with how each is prevented.

### Verification for Part A (do all, report results)
- Existing tests pass. New tests: idempotent send (no resend of `sending`/`sent`), uniqueness guard, inbox-reply idempotency, scheduler lock (second lock fails), cap math per day, follow-up priority, DRY_RUN not advancing the day counter, cap surviving restart, circuit breaker at 40–55/day.
- `docker build --platform linux/amd64 -t outbound-engine:v2 .` succeeds.
- Run locally with `MOCK_MODE=true DRY_RUN=true`: `/health` OK; a second container on the same data dir does NOT start a scheduler.
- `backup.sh` works on a sample DB (rclone step skipped/mocked locally).
- `docker compose -f docker-compose.prod.yml config` is valid.

**Part A deliverable:** keep `docs/deployment/` as it is (do not delete or rewrite the research; you may add a short "Implementation status" section to `docs/deployment/README.md`), plus a summary of changes grouped by task (with file paths), anything you could not verify and why, open questions, and the exact commands for Part B.

---

## PART B — Deploy to Vultr (ONLY after I say "go", step by step)

I will give you the server IP. You may run commands on the server over SSH from my terminal (`ssh deploy@<IP> '...'`), one phase at a time, and show me the output. Ask for my OK before each phase marked ⏸.

1. ⏸ Run `server-setup.sh` as root; confirm UFW, swap, Docker, log rotation.
2. Run `check-zoho.sh` — all PASS.
3. ⏸ Confirm the A record resolves to the IP on 1.1.1.1 and 8.8.8.8.
4. Build + `docker save` locally, `scp` everything, `docker load` on the server.
5. ⏸ I create `.env`, `litestream.env`, `ops.env` myself on the server — you only tell me which keys go in each. Never ask me to paste secrets into this chat.
6. `docker compose up -d`; verify HTTPS `/health`, Litestream replicating (show its log), port 8000 closed from outside.
7. Install crontab; run `backup.sh` once; show the backup + the R2 copy.
8. DRY_RUN period (at least one 06:00 sourcing run): confirm "would send" logs, Slack alerts, inbox poll, today's cap shows 40.
9. ⏸ Switch to real sending: set `DRY_RUN=false`, `--force-recreate engine`, watch the first sends, confirm the warm-up start date is stored.
10. ⏸ After ~1 week of clean replies classification, I decide on `AUTO_REPLY_ENABLED=true`.

Never run a second copy of the engine anywhere with real keys and `RUN_SCHEDULER=true` (that includes my laptop).
