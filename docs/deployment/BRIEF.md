# Original deployment brief

> This is the original requirements brief for deploying Outbound Engine v2, kept unchanged for reference.
> Some points were updated later during research (see `RESEARCH.md`):
> - The sending mailbox is `saurabh@partners.zephico.com` (Zoho Mail, India data centre, organisation account).
> - The warm-up "5 +2/day up to 30" is superseded: the mailbox is already warmed up, so the plan is 40/day, +5 every 3 days, max 55/day.
> - Chosen host: Vultr (see `RESEARCH.md` §3).

---

You are a senior DevOps / backend engineer. I want to plan the deployment of an internal tool called "Outbound Engine v2" with you. Goal: the LOWEST possible monthly cost with NO compromise to how the engine works (it must run reliably 24x7, never send duplicate emails, never lose its database).

Start by asking me clarifying questions only if something below is missing. Then give me a recommendation, a cost table, and a step-by-step plan.

## 1. What the project is
A cold-email outbound automation tool, one Python process:
- Apollo API -> finds leads (sourcing)
- Claude API (Anthropic) -> scores fit, writes 3-step email sequences, classifies replies
- Zoho Mail -> sends emails and polls the inbox (SMTP/IMAP or API)
- Slack webhook -> alerts
- A web dashboard (FastAPI) with admin/viewer login, plus a public /health endpoint

## 2. Tech stack
- Python 3.12, FastAPI + Uvicorn (workers=1 ON PURPOSE: the scheduler must run exactly once)
- SQLAlchemy; SQLite by default (file in /app/data), Postgres optional
- Dependencies: anthropic, httpx, pydantic, openpyxl, PyYAML, python-dotenv
- Entry point: `outbound serve --host 0.0.0.0 --port 8000` -> uvicorn.run(create_app()) -> lifespan builds the Engine and starts a background Scheduler thread
- Config: `.env` file (many vars: API keys, ADMIN_USER/PASSWORD, DRY_RUN, MOCK_MODE, AUTO_REPLY_ENABLED, RUN_SCHEDULER, PUBLIC_BASE_URL, DATABASE_URL, KEEPALIVE_SECONDS, ...). Real env vars override .env.

## 3. What runs continuously (why it needs an always-on host)
- Scheduler ticks every 30 s
- Inbox poll every 120 s (reply detection)
- Process pending events + run due actions (sequence emails, daily cap warm-up 5 +2/day up to 30)
- Daily jobs: guardrails 00:05, sourcing 06:00 (Asia/Kolkata)
- Guardrails: circuit breaker (bounce > 3%, unsubscribe > 1.5%, min 50 sends, 3-day window)
So: serverless / sleep-on-idle / free tiers that spin down are NOT acceptable. Only ONE instance may ever run (two = duplicate emails).

## 4. Resource profile
Light: 1 process, mostly waiting on external APIs. Estimated 1-2 vCPU, 1-2 GB RAM, 20-40 GB disk. Needs a persistent disk/volume for the SQLite DB (/app/data) and backups of it. x86_64 (amd64) image.

## 5. Packaging already done
- Dockerfile (python:3.12-slim, HEALTHCHECK on /health), image `outbound-engine:v1` (~70 MB compressed), exported as outbound-engine-v1.tar
- docker-compose.yml (local), docker-compose.prod.yml (engine + Caddy for automatic HTTPS), Caddyfile (`{$DOMAIN} { reverse_proxy engine:8000 }`)
- Git repo on GitHub, branch `release/outbound-engine-v2-final` (main is old)
- Tested locally with Docker: works in mock and real mode
- The image is run with: `-v ./.env:/app/.env:ro -v ./data:/app/data -p 8000:8000`

## 6. Options I have considered
Railway (Hobby $5/mo + usage), Render (free tier sleeps -> would need UptimeRobot hack), Hostinger KVM 1/2, DigitalOcean droplet ($6-12), AWS Lightsail, Hetzner, Oracle Always Free (rejected: idle reclaim, capacity risk), Azure Functions (rejected: not suitable). I have a Railway trial account.

## 7. My constraints
- API keys (Anthropic, Apollo, Slack, Zoho) are my team lead's; must never be committed to git or baked in a public image
- I want HTTPS and a domain/subdomain (e.g. outbound.<company>.com) if cheap
- I am comfortable with basic Linux/Docker but prefer simple steps; reply in simple language
- Dashboard is internal (a few users), low traffic

## 8. What I want from you
1. Ask me up to 5 short questions you need (budget ceiling, region, domain ownership, expected lead volume, backup needs).
2. Compare the realistic options (cheapest viable first) in a table: monthly cost, reliability, effort, risks, fit with "single instance + persistent SQLite + 24x7".
3. Recommend ONE option and explain why it is the lowest cost without compromising the engine.
4. Give a full step-by-step deployment plan: server setup, Docker install, firewall (22/80/443 only), loading the image or pulling from a private registry, .env handling, docker compose up, HTTPS, verifying /health, and DRY_RUN-first rollout before real sending.
5. Cover operations: updating to a new version, daily SQLite backup, monitoring/alerts (health check + Slack), restart policy, log rotation, and rollback.
6. List the risks (duplicate instances, lost DB, deliverability/IP reputation, secrets leakage) and how to prevent each.
Keep answers concise, use tables and numbered steps, and put every command in copy-paste code blocks.
