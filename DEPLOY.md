# Deploying Outbound Engine v2 to Vultr

One small server runs everything: the engine (dashboard + scheduler), Caddy (HTTPS) and Litestream (a live copy of
the database in Cloudflare R2). This page is the whole runbook, in order. Replace `SERVER_IP` with your server's IP.

**Golden rule:** only ONE engine may ever run with real keys. Two copies = two schedulers = every email sent twice.
The engine protects itself (a file lock and a unique "send claim" per email), but never start a second copy on
purpose. On your laptop, use `RUN_SCHEDULER=false` or `MOCK_MODE=true` while the server is live.

| | |
|---|---|
| Dashboard | `https://outbound.partners.zephico.com` |
| Sending mailbox | `saurabh@partners.zephico.com` (Zoho Mail, India data centre, REST API + OAuth) |
| Server folder | `/opt/outbound` |
| Engine user in the container | UID `10001` (owns `data/` and `backups/`) |
| Daily jobs (IST) | 00:05 guardrails · 06:00 sourcing · 03:00 backup (cron) · 09:00 Slack digest |

---

## 1. Create the server

Vultr → **Deploy** → **Cloud Compute** → **Shared CPU (Regular)** → region **Mumbai, Delhi or Bangalore** →
**Ubuntu 24.04 x64** → the **1 GB** plan (2 GB if you want headroom) → turn **Auto Backups ON** →
**SSH Keys → Add New** and paste your laptop's public key:

```bash
cat ~/.ssh/id_ecdsa.pub
```

Label it `outbound-prod`, deploy, and note the IP.

## 2. Prepare the server (once, as root)

```bash
scp deploy/server-setup.sh root@SERVER_IP:/root/
ssh root@SERVER_IP 'bash /root/server-setup.sh'
```

It installs updates + automatic security updates, sets the timezone to Asia/Kolkata, adds 2 GB swap, opens only
ports 22/80/443 (UFW), installs Docker with log rotation, creates the `deploy` user (with your SSH key) and
`/opt/outbound/{data,backups,config,logs}`, and (after asking, default yes) turns off SSH password login.

From now on log in as `deploy`:

```bash
ssh deploy@SERVER_IP
```

## 3. Check the server can reach Zoho

```bash
scp deploy/check-zoho.sh deploy@SERVER_IP:/tmp/
ssh deploy@SERVER_IP 'bash /tmp/check-zoho.sh'
```

The two **needed** lines (Zoho OAuth and Zoho Mail API on 443) must say PASS. SMTP/IMAP lines are information only:
the engine does not use them.

## 4. DNS: point the dashboard name at the server

Netlify → **Domains** → `zephico.com` → **DNS settings** → **Add new record**:

| Field | Value |
|---|---|
| Record type | `A` |
| Name | `outbound.partners` |
| Value | `SERVER_IP` |
| TTL | default |

Do not touch the existing `partners` MX / SPF / DKIM (`zmail._domainkey.partners`) / DMARC records.
Wait until all three print the server IP **before** starting Caddy (otherwise it can't get a certificate):

```bash
dig +short outbound.partners.zephico.com
dig +short outbound.partners.zephico.com @1.1.1.1
dig +short outbound.partners.zephico.com @8.8.8.8
```

## 5. Build the image and copy everything (on the laptop)

```bash
docker build --platform linux/amd64 -t outbound-engine:v1 .
docker run --rm --entrypoint ls outbound-engine:v1 -a /app     # must show .env.example and NO .env
docker save outbound-engine:v1 | gzip > outbound-engine-v1.tar.gz
scp outbound-engine-v1.tar.gz docker-compose.prod.yml Caddyfile deploy@SERVER_IP:/opt/outbound/
scp -r config deploy deploy@SERVER_IP:/opt/outbound/
```

On the server:

```bash
cd /opt/outbound
docker load -i outbound-engine-v1.tar.gz
docker images | grep outbound-engine
```

## 6. Secrets and backup storage (on the server, typed by you)

Never paste secrets into a chat or commit them. Create the three files on the server and lock them down.

**a) `.env`** — copy `.env.example` from your laptop as a starting point, then fill in on the server:

```bash
scp .env.example deploy@SERVER_IP:/opt/outbound/.env
ssh deploy@SERVER_IP
cd /opt/outbound && chmod 600 .env && nano .env
```

First-run values (everything else as in `.env.example`):

```
DRY_RUN=true
MOCK_MODE=false
AUTO_REPLY_ENABLED=false
RUN_SCHEDULER=true
DOMAIN=outbound.partners.zephico.com
PUBLIC_BASE_URL=https://outbound.partners.zephico.com
ADMIN_PASSWORD=<long random password>
ANTHROPIC_API_KEY=<...>
APOLLO_API_KEY=<...>
ZOHO_DC=in
ZOHO_CLIENT_ID=<...>
ZOHO_CLIENT_SECRET=<...>
ZOHO_REFRESH_TOKEN=<...>
ZOHO_FROM_EMAIL=saurabh@partners.zephico.com
SENDER_NAME=<name signed under every email>
SLACK_WEBHOOK_URL=<...>
WARMUP_START=40
WARMUP_INCREMENT=5
WARMUP_INCREMENT_EVERY_DAYS=3
DAILY_CAP_MAX=55
DAILY_NEW_LEADS=0
```

**b) Cloudflare R2** (Litestream + nightly copies): Cloudflare dashboard → **R2** → **Create bucket**
`outbound-backups` → **Manage R2 API Tokens** → **Create API token** → *Object Read & Write*, bucket
`outbound-backups` → copy the Access Key ID, Secret Access Key and your **Account ID**.

```bash
cd /opt/outbound
cp deploy/litestream.yml litestream.yml
nano litestream.yml                      # replace <ACCOUNT_ID> in the endpoint
cp deploy/litestream.env.example litestream.env && chmod 600 litestream.env && nano litestream.env
```

**c) `ops.env`** for the scripts, and an rclone remote called `offsite` for the nightly copy:

```bash
cp deploy/ops.env.example ops.env && chmod 600 ops.env && nano ops.env   # Slack webhook; RCLONE_REMOTE as given
rclone config
```

In `rclone config`: `n` (new) → name `offsite` → storage `s3` → provider `Cloudflare` → enter the R2 access key and
secret → endpoint `https://<ACCOUNT_ID>.r2.cloudflarestorage.com` → accept the other defaults. Check it:

```bash
rclone lsd offsite:
```

## 7. Start and verify

```bash
cd /opt/outbound
docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml ps
curl -s http://127.0.0.1:8000/health
curl -s https://outbound.partners.zephico.com/health
docker compose -f docker-compose.prod.yml logs --tail 20 litestream
docker compose -f docker-compose.prod.yml exec engine outbound doctor
```

`/health` must answer `{"ok":true,"db":"ok","scheduler":"running"}`, and Litestream must log `replicating to`
and `snapshot written`. From the **laptop**, port 8000 must NOT answer (it is bound to the server only):

```bash
curl -m 5 http://SERVER_IP:8000/health     # must time out / refuse
```

If the engine logs `permission denied` on `/app/data`, fix the owner as root:
`ssh root@SERVER_IP 'chown -R 10001:10001 /opt/outbound/data /opt/outbound/backups'`.

## 8. Roll out carefully (DRY_RUN first)

1. **1–2 days with `DRY_RUN=true`.** Let at least one 06:00 sourcing run happen (set `DAILY_NEW_LEADS` to a small
   number, e.g. 10, to have something to look at). Check: leads and copy on the dashboard, Slack messages
   (they say *TEST MODE*), "Inbox checked" on **System**, today's cap shows **40**.
2. **mail-tester.com:** send one normal email from `saurabh@partners.zephico.com` to the address mail-tester gives
   you. SPF, DKIM and DMARC must pass and the score must be **9/10 or better**.
3. **Go live:**
   ```bash
   cd /opt/outbound && nano .env          # DRY_RUN=false
   docker compose -f docker-compose.prod.yml up -d --force-recreate engine
   ```
   Always `--force-recreate engine` after editing `.env`. Watch the first sends in Slack; **System** shows
   "day 1 was <today>" once the first real email has gone out (the cap clock starts then).
4. **Week 1:** keep `AUTO_REPLY_ENABLED=false` and approve drafts. Turn it on only when drafts stop needing edits.

## 9. Monitoring

```bash
crontab /opt/outbound/deploy/crontab.example
crontab -l
```

- **watchdog** every 5 min: if `/health` fails twice (30 s apart) it posts to Slack and restarts the engine.
  `/health` also fails when the scheduler thread stops working, not only when the app is down.
- **backup** at 03:00 IST (see section 11).
- Add a free **UptimeRobot** HTTP monitor on `https://outbound.partners.zephico.com/health` every 5 minutes,
  alerting by email: it catches the case where the whole server is down (then the watchdog can't speak).

Logs: `docker compose -f docker-compose.prod.yml logs -f engine` · cron logs in `/opt/outbound/logs/`.

## 10. Updates and rollback

Laptop:

```bash
docker build --platform linux/amd64 -t outbound-engine:v2 .
docker save outbound-engine:v2 | gzip > outbound-engine-v2.tar.gz
scp outbound-engine-v2.tar.gz deploy@SERVER_IP:/opt/outbound/
scp -r deploy deploy@SERVER_IP:/opt/outbound/        # only if the scripts changed
```

Server:

```bash
cd /opt/outbound && ./deploy/update.sh v2 outbound-engine-v2.tar.gz
```

`update.sh` takes a backup, loads the image, switches the tag, starts it (compose stops the old container first, so
two never run together) and waits up to 60 s for `/health`. If it is unhealthy it rolls back to the previous tag by
itself and tells Slack.

Manual rollback (code only, or code + the database from before the update):

```bash
./deploy/rollback.sh v1
./deploy/rollback.sh v1 /opt/outbound/backups/outbound-2026-12-20-0300.db.gz
```

## 11. Backups and restore

Three layers:

| Layer | How often | Where | Kept |
|---|---|---|---|
| Litestream | every change, ~1 s | R2 `outbound-backups/litestream` | 14 days, point-in-time |
| Nightly backup (`backup.sh`) | 03:00 IST | `/opt/outbound/backups` + R2 `nightly/` | 14 days local |
| Vultr Auto Backups | weekly-ish | Vultr | Vultr's schedule |

`backup.sh` runs `outbound backup` inside the engine container: SQLite's online backup API (never `cp`),
`PRAGMA integrity_check` on the copy, gzip, prune local copies older than 14 days, then `rclone copy` to R2.
Any failure posts to Slack.

**Restore from Litestream** (new server, or the disk is gone):

```bash
cd /opt/outbound
docker compose -f docker-compose.prod.yml stop engine litestream
# data/ belongs to the container user, so move the old files aside as that user
docker run --rm --user 10001:10001 -v /opt/outbound/data:/data --entrypoint sh outbound-engine:v1 -c \
  '[ -f /data/outbound.db ] && mv /data/outbound.db /data/outbound.db.broken; rm -f /data/outbound.db-wal /data/outbound.db-shm; true'
docker run --rm --user 10001:10001 --env-file litestream.env \
  -v /opt/outbound/data:/data -v /opt/outbound/litestream.yml:/etc/litestream.yml:ro \
  litestream/litestream:0.3.13 restore -if-replica-exists /data/outbound.db
docker compose -f docker-compose.prod.yml up -d
```

**Restore a nightly backup:** `./deploy/rollback.sh <current-tag> /opt/outbound/backups/<file>.db.gz`
(for a copy from R2 first: `rclone copy offsite:outbound-backups/nightly/<file>.db.gz /opt/outbound/backups/`).

**Monthly restore test** (does not touch the live database):

```bash
f=$(ls -t /opt/outbound/backups/*.db.gz | head -1)
gunzip -c "$f" > /tmp/restore-test.db && sqlite3 /tmp/restore-test.db "PRAGMA integrity_check; SELECT count(*) FROM leads;" && rm /tmp/restore-test.db
```

## 12. If something looks wrong

- **"Emails to check" on the System page / Slack says an email "may or may not have gone out":** Zoho timed out or
  the engine stopped mid-send. It was **not** resent. Look in the mailbox's Sent folder and click the matching
  button: *It is in the Sent folder* (keeps the sequence going without resending) or *It is NOT in the Sent folder*
  (sends it at the next check).
- **Slack says "A second copy of the engine tried to start its scheduler":** find and stop the extra copy.
- **Circuit breaker open:** fix the cause (bounces / unsubscribes), then
  `docker compose -f docker-compose.prod.yml exec engine outbound circuit reset`.
- **Disk:** `df -h` (Docker logs and backups are capped/pruned).

## 13. Risks and how each is prevented

| Risk | Prevention |
|---|---|
| Two engines running | `container_name`, scheduler `flock` on `data/scheduler.lock` (a second copy refuses and alerts), `workers=1`, never `--scale`; laptop uses `RUN_SCHEDULER=false` / `MOCK_MODE=true` |
| Duplicate email after a crash or Zoho timeout | a unique send claim is committed before every send; timeouts/5xx go to *needs review* and are never retried by themselves; interrupted sends are flagged at startup; one auto-reply per inbound email |
| Losing the database | Litestream to R2 (seconds), nightly integrity-checked backups (local + R2, 14 days), Vultr Auto Backups, monthly restore test; SQLite in WAL mode |
| Deliverability | Zoho sends (the VPS IP doesn't matter); SPF/DKIM/DMARC pass on `partners.`; only Apollo-verified emails; cap 40 → 55/day, follow-ups first, random gaps between sends; bounce/unsubscribe circuit breaker; mail-tester before going live; the main `zephico.com` domain never sends |
| Same mailbox used by Apollo sequences | Apollo also has `saurabh@partners.zephico.com` connected and has active sequences. Pause them (or make sure they never target the same people) before `DRY_RUN=false`, or people get two cold sequences and the mailbox's daily volume adds up |
| Secrets leaking | `.env`, `litestream.env`, `ops.env` only on the server, `chmod 600`; `.gitignore` + `.dockerignore`; image has no `.env` (checked in step 5); image moved by `scp`, no registry |
| Exposed dashboard | only Caddy listens publicly (80/443); port 8000 bound to 127.0.0.1; strong `ADMIN_PASSWORD`; login lock-out after repeated wrong passwords; UFW allows only 22/80/443; SSH keys only |
| Disk full | Docker log rotation (5 × 10 MB), 14-day backup pruning, 2 GB swap |

**Known limits:** the Zoho Mail API used here has no way to set custom headers, so emails carry the unsubscribe
link in the body (public `/u/<token>` page, no login, supports GET and POST) but no `List-Unsubscribe` header.
Emails go out in each **prospect's** business hours (9–17 their time, New York when unknown), not an IST window.
