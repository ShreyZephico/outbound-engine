# Outbound Engine v2 — Deployment research and decisions

**Researched:** 18 Dec 2026 by Shrey Shah (with Claude)
**For:** Saurabh Panja — to plan and deploy
**Prices:** read live from each provider's pricing page on 18 Dec 2026. They change — re-check before buying.

---

## 1. Requirements recap (from `BRIEF.md`)

- One Python 3.12 process: FastAPI + Uvicorn with `workers=1` on purpose, background Scheduler thread.
- Scheduler tick every 30 s, inbox poll every 120 s, daily jobs 00:05 (guardrails) and 06:00 (sourcing), Asia/Kolkata.
- Must run **24x7**. Sleep-on-idle, serverless and free tiers that spin down are **not acceptable**.
- **Exactly one instance** may ever run (two instances = duplicate emails).
- Never lose the SQLite database (`/app/data`); needs a persistent disk + backups.
- Light load: est. 1–2 vCPU, 1–2 GB RAM, 20–40 GB disk, amd64 image (~70 MB compressed).
- API keys belong to the tech lead — never in git, never in a public image.
- HTTPS + a subdomain wanted. Internal dashboard, few users. Lowest possible monthly cost.

## 2. Hosting options researched

### 2.1 VPS (fixed monthly price)

| Provider / plan | vCPU | RAM | Disk | Bandwidth | Price / month | Notes |
|---|---|---|---|---|---|---|
| **Vultr Regular (vc2-1c-1gb)** | 1 | 1 GB | 25 GB SSD | 1 TB | **$5** | Cheapest viable. Auto Backups ≈ +20% (~$1) |
| Vultr High Performance (AMD) | 1 | 1 GB | 25 GB NVMe | 2 TB | $6 | Fallback if the $5 plan is not offered in an India region |
| Vultr Regular | 1 | 2 GB | 55 GB SSD | 2 TB | $10 | Resize target if 1 GB is not enough |
| Vultr High Performance / High Frequency | 1 | 2 GB | 50–64 GB NVMe | 2–3 TB | $12 | |
| Vultr Regular | 2 | 2 GB | 65 GB SSD | 3 TB | $15 | |
| DigitalOcean Basic | 1 | 512 MB | 10 GB | 500 GB | $4 | Too small |
| DigitalOcean Basic | 1 | 1 GB | 25 GB | 1,000 GB | $6 | **New accounts have SMTP ports 25/465/587 blocked** until support unblocks them |
| DigitalOcean Basic | 1 | 2 GB | 50 GB | 2,000 GB | $12 | |
| DigitalOcean Basic | 2 | 2 GB | 60 GB | 3,000 GB | $18 | |
| Hostinger KVM 1 | 1 | 4 GB | 50 GB NVMe | 4 TB | ₹599 | Only with **₹14,376 paid upfront for 24 months**; renews at ₹999/mo. No 2 GB plan exists |
| Hostinger KVM 2 | 2 | 8 GB | 100 GB NVMe | 8 TB | ₹799 | ₹19,176 upfront for 24 months; renews ₹1,199/mo |
| Hostinger KVM 4 / KVM 8 | 4 / 8 | 16 / 32 GB | 200 / 400 GB | 16 / 32 TB | ₹1,099 / ₹2,199 | Overkill |
| Hetzner Cloud (Cost-Optimized CX23 / CAX11) | 2 | 4 GB | 40 GB NVMe | – | – | Smallest plan is 4 GB; **all listed as "currently unavailable"**; Regular Performance (shared) also "currently not available" |

All Vultr and DigitalOcean plans are billed hourly (cancel anytime). Vultr and DigitalOcean have India data centres (Vultr: Mumbai, Delhi, Bangalore; DigitalOcean: Bangalore) — confirm the plan is offered in the region when creating the server.

### 2.2 Platforms (PaaS, usage-based)

| | Fly.io | Railway | Render |
|---|---|---|---|
| Billing model | Fixed machine size, billed per second while running | Billed per second for RAM/CPU actually used | Fixed instance size + workspace plan |
| Plan fee | $0 (Developer plan, pay for usage) | Hobby: $5 minimum, includes $5 usage credit. Pro: $20 minimum | Hobby $0, Pro $25/mo |
| Compute prices | shared-cpu-1x: 256 MB $2.19, 512 MB $3.69, 1 GB $6.70; shared-cpu-2x 2 GB $13.39; performance-1x 2 GB $33; extra RAM $6/GB | RAM $0.00000386/GB-s (≈ $10/GB-month); CPU $0.00000772/vCPU-s (≈ $20/vCPU-month) | 512 MB $7; 1 CPU / 2 GB $25; 2 CPU / 4 GB $85 |
| Storage | Volume $0.15/GB-month; stopped machine rootfs $0.15/GB-month | Volume ≈ $0.16/GB-month ($0.00000006/GB-s) | Persistent disk $0.25/GB-month |
| Bandwidth | Egress $0.04/GB in Asia-Pacific ($0.02 NA/EU) | Egress $0.05/GB | 5 GB included (Hobby), then $0.15/GB |
| Postgres | Managed from $4/mo | Usage-based | 256 MB $6, 1 GB $19, 2 GB $40 |
| Other | Dedicated IPv4 $2/mo; static egress IP ≈ $3.60/mo; registry and builders free | Free plan: 0.5 GB RAM, services sleep. Cron jobs built in | Free tier sleeps. Cron jobs built in |
| 2 GB always-on service | **$13.39/mo** | **≈ $20/mo** if all 2 GB used; ≈ $3–8 if the app uses 300–800 MB | **$25/mo** |
| Risk for this engine | `fly launch` creates **2 machines by default** → must scale to 1, otherwise duplicate emails | Believed to allow outbound SMTP **only on Pro ($20/mo)** — not confirmed on the 18 Dec page; would work on Hobby only via Zoho Mail API (HTTPS) | Always-on worker + usable Postgres ≥ $26/mo; free tier sleeps (would need an UptimeRobot hack) |

### 2.3 Rejected (from the brief and research)

| Option | Why rejected |
|---|---|
| Oracle Always Free | Idle instances get reclaimed; capacity risk |
| Azure Functions / any serverless | Not suitable for an always-on scheduler |
| Render free tier + UptimeRobot ping | Free tier sleeps; hacky; violates "24x7 reliably" |
| Railway / Render free plans | Sleep when idle |
| Hetzner | No 2 GB plan; cheap plans currently unavailable |

### 2.4 Final comparison for this engine (cheapest viable first)

| Option | Monthly | 24x7 | Single instance + persistent SQLite | Effort | Main risk |
|---|---|---|---|---|---|
| **Vultr Regular 1 GB + Auto Backups** | **≈ $6** | ✅ | ✅ local disk, full control | Medium | 1 GB is tight → 2 GB swap; resize to 2 GB ($10) if needed |
| DigitalOcean 1 GB + backups | ≈ $7.20 | ✅ | ✅ | Medium | SMTP ports blocked on new accounts |
| Fly.io 1 GB + 3 GB volume | ≈ $7.15 | ✅ | ⚠️ must force 1 machine | Medium | Default 2 machines = duplicate sends |
| Hostinger KVM 1 (4 GB) | ₹599 (~$7) | ✅ | ✅ | Medium | ₹14,376 upfront for 2 years |
| Railway Hobby + volume | ≈ $5–8 usage | ✅ | ✅ (redeploys with a volume stop the old copy first) | Low | SMTP likely Pro-only ($20) unless Zoho API is used |
| Render Starter 512 MB + disk | $7 + $0.25/GB | ✅ | ✅ | Low | 512 MB too small; 2 GB is $25 |

## 3. Recommendation: Vultr Regular 1 GB ($5) in an India region + Auto Backups (≈ $6/month)

Why this is the lowest cost **without** weakening the engine:
- **One server** — a second copy can only appear if someone starts one by hand, and the plan blocks that too (file lock + fixed container name).
- **SQLite on the server's own disk** — no network volume to detach or lose.
- **Three layers of backup**: Vultr Auto Backups, Litestream continuous copy to Cloudflare R2, nightly `sqlite3 .backup`.
- **Email works**: Vultr blocks only port 25 by default; Zoho uses 465/587/993 (test with `check-zoho.sh` / `nc`).
- **Deliverability is independent of the VPS IP**: Zoho's servers send the email. No reverse DNS (PTR) needed.
- **Enough resources**: one Python process + Caddy + Litestream ≈ 300–400 MB RAM. 2 GB swap covers spikes. If RAM stays above ~70%, resize to 2 GB ($10) from the Vultr panel (one reboot).
- If the $5 plan is not offered in an India region: use the 1 GB High Performance plan ($6).

Not chosen for this engine but noted: **Coolify** (open-source self-hosted PaaS, one-click on Hetzner/Vultr, needs ≥ 2 GB) is a good option if the same server later hosts several apps.

## 4. Database decision: stay on SQLite

SQLite already is persistent as long as the file is on a persistent disk.

| Engine need | SQLite fit |
|---|---|
| One process, one scheduler, `workers=1` | ✅ single writer is SQLite's sweet spot |
| ~40–55 emails/day, few dashboard users | ✅ far below SQLite limits |
| 1 GB server | ✅ no extra RAM (a Postgres container needs ~100–200 MB) |
| Lowest cost | ✅ $0 (managed Postgres: Fly from $4, Render 1 GB $19) |

**Real risk = stale backups.** If the disk dies at 5 pm and only the 3 am backup exists, the engine forgets the emails it sent that day and may **send them again**. Fix: **Litestream** streams every change to Cloudflare R2 within about a second (free tier: 10 GB). Keep the nightly backup as a second copy.

Required SQLite settings (SQLAlchemy `connect` event): `journal_mode=WAL`, `busy_timeout=5000`, `synchronous=NORMAL`, `check_same_thread=False`. WAL lets the dashboard read while the scheduler writes, and Litestream needs WAL.

**Move to Postgres only if**: more than one process/instance must write; moving to a host without a durable disk; others need to query the data directly (BI/reports); or the data grows to several GB with heavy dashboard queries. Switching later is small (SQLAlchemy → change `DATABASE_URL`, migrate data once).

## 5. DNS and email findings (live DNS checked 18 Dec 2026 via Google Public DNS)

| Record | Value found | Status |
|---|---|---|
| NS `zephico.com` | `dns1–dns4.p05.nsone.net` | These nameservers are used by **Netlify DNS** → records are most likely managed in Netlify → Domains → zephico.com → DNS settings |
| MX `partners.zephico.com` | `10 mx.zoho.in`, `20 mx2.zoho.in`, `50 mx3.zoho.in` | ✅ replies reach Zoho |
| TXT `partners.zephico.com` | `zoho-verification=zb28076709.zmverify.zoho.in` | ✅ |
| SPF `partners.zephico.com` | `v=spf1 include:zohomail.in ~all` | ✅ correct for Zoho India DC |
| DKIM `zmail._domainkey.partners.zephico.com` | `v=DKIM1` with public key present | ✅ |
| DMARC `_dmarc.partners.zephico.com` | `v=DMARC1; p=quarantine; rua=mailto:saurabh.panja@zephico.com; adkim=r; aspf=r` | ✅ (overrides the root's `sp=` for this subdomain) |
| DMARC `_dmarc.zephico.com` (root) | p=quarantine, sp=none, relaxed DKIM/SPF alignment, aggregate + forensic reports to saurabh.panja@zephico.com | Info only |
| CAA `zephico.com` | none | ✅ Caddy / Let's Encrypt can issue certificates |
| A `outbound.partners.zephico.com` | **not created yet** | ⏳ to do — points to the Vultr server IP |

**Do not change** the existing `partners` MX/TXT/DKIM/DMARC records.

Why `outbound.partners.zephico.com` for the dashboard: `PUBLIC_BASE_URL` probably builds the unsubscribe links inside emails. Hosting them on the same domain the email is sent from keeps everything aligned for spam filters and looks trustworthy to recipients. The URL must be live on HTTPS before real sending starts.

Using a **subdomain** (`partners.`) for outreach protects the main `zephico.com` email reputation much better than sending from the main domain.

## 6. Zoho Mail settings

| Setting | Value |
|---|---|
| Account | `saurabh@partners.zephico.com`, Zoho Mail **India data centre, organisation (custom domain) account** |
| SMTP | `smtppro.zoho.in` — 465 (SSL) or 587 (STARTTLS) |
| IMAP | `imappro.zoho.in` — 993 (SSL) |
| Password | Use a Zoho **app-specific password** (My Account → Security → App Passwords) if 2FA is on — never the normal login password |
| Daily limit | Every Zoho plan has a per-user daily sending limit, and manual emails count too. Check the plan in the Zoho admin console; keep the engine's max at ~60–70% of it |
| Policy | Zoho restricts bulk/unsolicited mail and can suspend flagged accounts. Keep volume low, personalised, and the bounce/unsubscribe circuit breaker strict |

Connectivity test from the server:
```bash
nc -vz smtppro.zoho.in 465; nc -vz smtppro.zoho.in 587; nc -vz imappro.zoho.in 993
```
Before real sending: send one email to the address given by **mail-tester.com** — SPF, DKIM and DMARC must pass; aim for ≥ 9/10.

## 7. Sending volume (daily cap)

The mailbox is **already warmed up**, so the original warm-up (5 +2/day up to 30) is replaced:

| Day (from first real send) | Daily cap — all emails incl. follow-ups |
|---|---|
| 1–3 | 40 |
| 4–6 | 45 |
| 7–9 | 50 |
| 10+ | 55, then hold |

Rules:
- The cap counts **every** send (first touches + follow-ups). Otherwise 3-step sequences push real volume to 100+/day by week 2.
- Due follow-ups go first; new leads fill the remaining slots; overflow follow-ups move to the next day (never dropped).
- DRY_RUN days do not advance the counter; day 1 = first real send (stored in the DB).
- Spread sends across 09:30–18:30 IST with random gaps.
- Only Apollo emails with status **verified** (skip catch-all/unverified). At 40/day the circuit breaker's 50-send minimum is reached on day 2, so one bad batch can trip it.
- Keep one mailbox at ~50–60/day. To grow, add a second mailbox on `partners.zephico.com` (e.g. `outreach@`) rather than pushing one inbox higher.
- Circuit breaker unchanged: bounce > 3%, unsubscribe > 1.5%, min 50 sends, 3-day window.
- Settings: `WARMUP_START=40`, `WARMUP_INCREMENT=5`, `WARMUP_INCREMENT_EVERY_DAYS=3`, `DAILY_CAP_MAX=55`.

## 8. Vultr MCP (for Claude Code)

- **Official Vultr MCP server**: hosted at `https://mcp.vultr.com/mcp` (nothing to install; browser OAuth login). **Read-only** tools, **public preview** (tools may change). An organisation admin must enable MCP (Vultr Console → Manage Organization → MCP Server) and grant users the "Use MCP" permission. Announced 23 Oct 2026.
- Add to Claude Code:
  ```bash
  claude mcp add --transport http vultr https://mcp.vultr.com/mcp
  ```
- Useful for checking server status, IP, firewall, backups, billing. It **cannot create** servers → create the server by hand in the Vultr console (~5 min).
- Community servers with write access exist (e.g. `mcp-vultr` on PyPI, 335+ tools, needs a Vultr API key). **Not recommended** here: an API key that can delete servers is more risk than the 5 minutes saved. Claude Code can do all server work over SSH.

## 9. Gotchas found during research

| Gotcha | Impact | Handling |
|---|---|---|
| Docker-published ports bypass UFW | Publishing `8000:8000` exposes the app to the internet despite the firewall | Publish only `127.0.0.1:8000:8000`; only Caddy listens on 80/443 |
| Editors replace bind-mounted single files | The container keeps reading the old `.env` | After any `.env` edit: `docker compose up -d --force-recreate engine` |
| Docker restart policy ≠ health | An unhealthy (but running) container is not restarted | Watchdog cron script + UptimeRobot |
| Apple Silicon laptops build arm64 by default | Image won't run on the amd64 server | `docker build --platform linux/amd64` |
| `cp` of a live SQLite file | Can produce a corrupt backup | Use `sqlite3 .backup` (or Litestream) |
| Crash between SMTP send and DB commit | Email resent after restart | Commit `sending` before SMTP; never auto-resend `sending` (mark `needs_review`) |
| Local testing with real keys | Second instance → duplicate emails | Local: `RUN_SCHEDULER=false` or `MOCK_MODE=true` |
| DigitalOcean new accounts | SMTP 25/465/587 blocked | Not using DigitalOcean |
| Fly.io `fly launch` | Creates 2 machines by default | Not using Fly.io |
| Railway Hobby | SMTP likely Pro-only | Not using Railway |
| Caddy started before DNS resolves | Certificate retries (no damage, just delay) | Verify `dig` on 1.1.1.1 and 8.8.8.8 first |

## 10. Risks and prevention

| Risk | Prevention |
|---|---|
| Duplicate instances | `fcntl` file lock on `/app/data/scheduler.lock`; `container_name: outbound-engine`; never `--scale`; `workers=1`; no local copy with real keys + scheduler on |
| Duplicate email after a crash | `sending` committed before SMTP; startup marks stuck `sending` as `needs_review` + Slack alert; unique constraint per lead + sequence step; idempotent inbox processing by Message-ID |
| Lost database | Litestream → R2 (seconds), nightly `sqlite3 .backup` + 14 days local + off-site copy, Vultr Auto Backups; monthly restore test |
| Deliverability | Zoho sends (VPS IP irrelevant); SPF/DKIM/DMARC already pass on `partners.`; verified-only leads; cap 40→55; circuit breaker; subdomain protects main domain; check Zoho plan limit |
| Secrets leakage | `.env` in `.gitignore` + `.dockerignore`; `.env`/`litestream.env`/`ops.env` created on the server with `chmod 600`; image never pushed to a public registry; verify `/app` in the image has no `.env` |
| Exposed dashboard | Only Caddy on 443 with HTTPS; strong `ADMIN_PASSWORD`; optional Caddy IP allow-list |
| Disk full | Docker logs capped (10 MB × 5), backups pruned after 14 days, check `df -h` |

## 11. Open questions for Saurabh

1. Does the code send via Zoho **SMTP/IMAP** or the **Zoho Mail API**? (Affects host/port settings; API would also make Railway Hobby viable.)
2. What is the SQLite file name in `/app/data`? (Plan assumes `outbound.db`.)
3. Off-site backup target: Cloudflare R2 (recommended — free 10 GB, easy on a server), Google Drive, or only Vultr backups?
4. What is Saurabh's Zoho plan's daily sending limit?
5. Who manages DNS for zephico.com (Netlify account owner)?
6. Which Vultr account/organisation should own the server? Enable the Vultr MCP there if wanted.
7. Which Slack channel/webhook should receive alerts?
8. Is the build laptop an Apple Silicon Mac? (Use `--platform linux/amd64` either way.)

## 12. Sources

- Vultr pricing — https://www.vultr.com/pricing/ and https://www.vultr.com/pricing/compute/
- DigitalOcean Droplet pricing — https://www.digitalocean.com/pricing/droplets
- Hostinger India VPS — https://www.hostinger.com/in/vps-hosting
- Hetzner Cloud — https://www.hetzner.com/cloud and https://www.hetzner.com/cloud/cost-optimized
- Railway pricing — https://railway.com/pricing
- Render pricing — https://render.com/pricing
- Fly.io resource pricing — https://docs.fly.io/about/pricing
- Vultr MCP Server docs — https://docs.vultr.com/reference/mcp-server/overview and https://docs.vultr.com/reference/mcp-server/tools/overview
- Vultr MCP repository — https://github.com/vultr/vultr-mcp
- Community Vultr MCP (`mcp-vultr`) — https://pypi.org/project/mcp-vultr/
- DNS lookups — Google Public DNS JSON API (https://dns.google/resolve) for `zephico.com` NS/CAA/DMARC and `partners.zephico.com` MX/TXT/DKIM/DMARC
- Litestream — https://litestream.io
