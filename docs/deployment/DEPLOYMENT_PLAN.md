# Outbound Engine v2 — Draft deployment and operations plan (Vultr)

**Status:** draft prepared 18 Dec 2026 for Saurabh Panja. This is the human-readable plan behind `DEPLOY_PROMPT.md`. When Claude Code runs that prompt it creates the final scripts in `deploy/` and a final `DEPLOY.md`; treat this file as the reference for what they should do.

**Target:** Vultr Cloud Compute, Regular, 1 vCPU / 1 GB / 25 GB SSD, India region, Ubuntu 24.04, Auto Backups on.
**Domain:** `outbound.partners.zephico.com` · **Mailbox:** `saurabh@partners.zephico.com` (Zoho India DC)

Assumption: the SQLite file is `/app/data/outbound.db` — check the real name with `ls data/` and adjust.

---

## 1. Deployment

### Step 1 — Create the server
Vultr → Deploy → Cloud Compute → **Regular** → India region (Mumbai / Delhi / Bangalore) → **Ubuntu 24.04** → **1 GB** plan ($5; if unavailable use 1 GB High Performance, $6) → turn on **Auto Backups** → add your SSH key → deploy. Note the IP.

### Step 2 — Basic setup (as root)
```bash
ssh root@SERVER_IP
apt update && apt upgrade -y
timedatectl set-timezone Asia/Kolkata
adduser deploy
usermod -aG sudo deploy
rsync --archive --chown=deploy:deploy ~/.ssh /home/deploy
```
Add 2 GB swap:
```bash
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
```

### Step 3 — Firewall (only 22, 80, 443)
```bash
ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw enable
ufw status
```

### Step 4 — Docker, log rotation, tools
```bash
curl -fsSL https://get.docker.com | sh
usermod -aG docker deploy
cat > /etc/docker/daemon.json <<'EOF'
{ "log-driver": "json-file", "log-opts": { "max-size": "10m", "max-file": "5" } }
EOF
systemctl restart docker
apt install -y sqlite3 rclone netcat-openbsd
mkdir -p /opt/outbound/data /opt/outbound/backups
chown -R deploy:deploy /opt/outbound
```
Log back in as `deploy`:
```bash
ssh deploy@SERVER_IP
```

### Step 5 — Check the server can reach Zoho
```bash
nc -vz smtppro.zoho.in 465; nc -vz smtppro.zoho.in 587; nc -vz imappro.zoho.in 993
```
All three must say `succeeded`.

### Step 6 — DNS A record for the dashboard
DNS for zephico.com appears to be on **Netlify** (nameservers `dns1–4.p05.nsone.net`). Confirm with:
```bash
dig NS zephico.com +short
```
In Netlify → Domains → zephico.com → DNS settings → **Add new record**:

| Field | Value |
|---|---|
| Record type | `A` |
| Name | `outbound.partners` (Netlify adds `.zephico.com`) |
| Value | Vultr server IP |
| TTL | default |

Do **not** touch the existing `partners` MX / TXT (SPF, Zoho verification) / `zmail._domainkey.partners` / `_dmarc.partners` records. Do not add an AAAA record unless IPv6 is set up on the server.

Wait 5–30 minutes, then all three must print the server IP:
```bash
dig +short outbound.partners.zephico.com
dig +short outbound.partners.zephico.com @1.1.1.1
dig +short outbound.partners.zephico.com @8.8.8.8
```
Fallback if DNS cannot be changed: use `SERVER-IP-WITH-DASHES.sslip.io` (e.g. `203-0-113-10.sslip.io`) as the domain — Caddy can still get a certificate.

### Step 7 — Build and copy the image (on the laptop)
```bash
docker build --platform linux/amd64 -t outbound-engine:v1 .
docker save outbound-engine:v1 | gzip > outbound-engine-v1.tar.gz
scp outbound-engine-v1.tar.gz docker-compose.prod.yml Caddyfile deploy@SERVER_IP:/opt/outbound/
```
No registry is needed and the image never becomes public. Copy `.env` separately (it is not in git) or create it on the server:
```bash
scp .env deploy@SERVER_IP:/opt/outbound/.env
```

### Step 8 — Load the image and lock down secrets (on the server)
```bash
cd /opt/outbound
docker load -i outbound-engine-v1.tar.gz
docker images | grep outbound
chmod 600 .env
nano .env
```
First-run values in `.env`:
```
DRY_RUN=true
MOCK_MODE=false
AUTO_REPLY_ENABLED=false
RUN_SCHEDULER=true
DOMAIN=outbound.partners.zephico.com
PUBLIC_BASE_URL=https://outbound.partners.zephico.com
ZOHO_SMTP_HOST=smtppro.zoho.in
ZOHO_SMTP_PORT=465
ZOHO_IMAP_HOST=imappro.zoho.in
ZOHO_IMAP_PORT=993
WARMUP_START=40
WARMUP_INCREMENT=5
WARMUP_INCREMENT_EVERY_DAYS=3
DAILY_CAP_MAX=55
```
(Use the variable names the code actually reads; the Zoho and warm-up names are added/confirmed by `DEPLOY_PROMPT.md` Tasks 4–5. Use a Zoho app-specific password.)

### Step 9 — Reference `docker-compose.prod.yml`
```yaml
services:
  engine:
    image: outbound-engine:v1
    container_name: outbound-engine        # Docker refuses a 2nd container with this name
    restart: unless-stopped
    environment:
      TZ: Asia/Kolkata
    volumes:
      - ./.env:/app/.env:ro
      - ./data:/app/data
    ports:
      - "127.0.0.1:8000:8000"              # server-only; never publish 8000 publicly
  caddy:
    image: caddy:2
    restart: unless-stopped
    depends_on: [engine]
    ports:
      - "80:80"
      - "443:443"
    environment:
      DOMAIN: ${DOMAIN:?DOMAIN must be set}
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data                   # keeps HTTPS certificates
      - caddy_config:/config
  litestream:
    image: litestream/litestream:latest    # pin a version in the final file
    restart: unless-stopped
    command: replicate
    env_file: litestream.env
    volumes:
      - ./data:/data
      - ./litestream.yml:/etc/litestream.yml:ro
volumes:
  caddy_data:
  caddy_config:
```
Caddyfile stays `{$DOMAIN} { reverse_proxy engine:8000 }`. Compose reads `DOMAIN` from the `.env` in the project folder for `${DOMAIN}`.

⚠️ Docker-published ports bypass UFW — never publish `8000:8000` without `127.0.0.1:`.

### Step 10 — Litestream (continuous SQLite copy to Cloudflare R2)
Create an R2 bucket `outbound-backups` and an R2 API token (Object Read & Write) in Cloudflare.

`/opt/outbound/litestream.yml`:
```yaml
dbs:
  - path: /data/outbound.db
    replicas:
      - type: s3
        bucket: outbound-backups
        path: litestream
        endpoint: https://YOUR_ACCOUNT_ID.r2.cloudflarestorage.com
        access-key-id: ${R2_ACCESS_KEY_ID}
        secret-access-key: ${R2_SECRET_ACCESS_KEY}
```
`/opt/outbound/litestream.env` (then `chmod 600 litestream.env`):
```
R2_ACCESS_KEY_ID=xxx
R2_SECRET_ACCESS_KEY=xxx
```

### Step 11 — Start and verify
```bash
docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs -f engine
docker compose -f docker-compose.prod.yml logs litestream
curl -s http://127.0.0.1:8000/health
curl -s https://outbound.partners.zephico.com/health
```
From the laptop this must **time out** (port 8000 not public):
```bash
curl -m 5 http://SERVER_IP:8000/health
```
If logs show `permission denied` on `/app/data`, give the folder to the container's user (often UID 1000 — check the Dockerfile):
```bash
sudo chown -R 1000:1000 data
```

### Step 12 — DRY_RUN-first rollout
1. **Day 1–2 (`DRY_RUN=true`)**: log in to the dashboard, let the 06:00 sourcing run, confirm "would send" logs, Slack alerts, inbox poll / reply detection, and today's cap = 40.
2. **mail-tester.com**: send one email from `saurabh@partners.zephico.com` to the given address — SPF, DKIM, DMARC pass; score ≥ 9/10.
3. **Real sending**:
   ```bash
   nano .env
   docker compose -f docker-compose.prod.yml up -d --force-recreate engine
   ```
   Set `DRY_RUN=false`. Always `--force-recreate` after editing `.env` (a bind-mounted single file can keep the old copy).
4. **Week 1**: keep `AUTO_REPLY_ENABLED=false`; enable it once reply classification looks right.

---

## 2. Operations

### Code settings for SQLite (in the SQLAlchemy engine setup)
```python
from sqlalchemy import create_engine, event

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})

@event.listens_for(engine, "connect")
def _sqlite_pragmas(conn, _):
    cur = conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL;")
    cur.execute("PRAGMA busy_timeout=5000;")
    cur.execute("PRAGMA synchronous=NORMAL;")
    cur.close()
```

### Nightly backup (second copy, alongside Litestream)
```bash
cat > /opt/outbound/backup.sh <<'EOF'
#!/bin/bash
set -euo pipefail
cd /opt/outbound
TS=$(date +%F-%H%M)
sqlite3 data/outbound.db ".backup 'backups/outbound-$TS.db'"
sqlite3 "backups/outbound-$TS.db" "PRAGMA integrity_check;"
gzip "backups/outbound-$TS.db"
find backups -name '*.db.gz' -mtime +14 -delete
rclone copy backups offsite:outbound-backups/nightly --max-age 25h
EOF
chmod 700 /opt/outbound/backup.sh
rclone config          # create a remote named "offsite" (Cloudflare R2 via S3, or Google Drive)
/opt/outbound/backup.sh && ls -lh /opt/outbound/backups/
```
`sqlite3 .backup` is safe while the engine writes; plain `cp` is not.

Monthly restore test:
```bash
gunzip -k backups/LATEST.db.gz && sqlite3 backups/LATEST.db "PRAGMA integrity_check;"
```

### Health watchdog + Slack
```bash
cat > /opt/outbound/watchdog.sh <<'EOF'
#!/bin/bash
# SLACK_WEBHOOK_URL is read from ops.env (chmod 600), never hardcoded
source /opt/outbound/ops.env
if ! curl -fsS -m 10 http://127.0.0.1:8000/health > /dev/null; then
  sleep 30
  if ! curl -fsS -m 10 http://127.0.0.1:8000/health > /dev/null; then
    curl -s -X POST -H 'Content-type: application/json' \
      --data '{"text":":rotating_light: Outbound Engine /health failed twice - restarting"}' "$SLACK_WEBHOOK_URL"
    cd /opt/outbound && docker compose -f docker-compose.prod.yml restart engine
  fi
fi
EOF
chmod 700 /opt/outbound/watchdog.sh
```
Cron (`crontab -e`):
```
*/5 * * * * /opt/outbound/watchdog.sh
0 3 * * * /opt/outbound/backup.sh >> /opt/outbound/backups/backup.log 2>&1
```
03:00 IST avoids the 00:05 and 06:00 jobs. Also add a free **UptimeRobot** check on `https://outbound.partners.zephico.com/health` every 5 minutes (email/Slack) — it still alerts if the whole server is down.

### Updating to a new version
Laptop:
```bash
docker build --platform linux/amd64 -t outbound-engine:v2 .
docker save outbound-engine:v2 | gzip > outbound-engine-v2.tar.gz
scp outbound-engine-v2.tar.gz deploy@SERVER_IP:/opt/outbound/
```
Server:
```bash
cd /opt/outbound
./backup.sh
docker load -i outbound-engine-v2.tar.gz
sed -i 's/outbound-engine:v1/outbound-engine:v2/' docker-compose.prod.yml
docker compose -f docker-compose.prod.yml up -d
curl -s http://127.0.0.1:8000/health
```
Compose stops the old container before starting the new one, so two never run together.

### Rollback
Code only:
```bash
sed -i 's/outbound-engine:v2/outbound-engine:v1/' docker-compose.prod.yml
docker compose -f docker-compose.prod.yml up -d
```
If v2 changed the DB schema, also restore the pre-update backup:
```bash
docker compose -f docker-compose.prod.yml stop engine
gunzip -c backups/PRE-UPDATE-FILE.db.gz > data/outbound.db
docker compose -f docker-compose.prod.yml up -d
```

### Restore from Litestream (e.g. new server)
```bash
docker run --rm --env-file litestream.env -v ./data:/data -v ./litestream.yml:/etc/litestream.yml:ro \
  litestream/litestream restore -o /data/outbound.db /data/outbound.db
```

---

## 3. Risks and prevention

| Risk | Prevention |
|---|---|
| Duplicate instances | `container_name`, scheduler file lock, never `--scale`, `workers=1`, local copies run with `RUN_SCHEDULER=false` or `MOCK_MODE=true` |
| Duplicate email after crash | Commit `sending` before SMTP; never auto-resend `sending`; unique constraint per lead + step |
| Lost DB | Litestream (seconds) + nightly backups (14 days, off-site) + Vultr Auto Backups; monthly restore test |
| Deliverability | Zoho sends (VPS IP irrelevant); SPF/DKIM/DMARC pass on `partners.`; verified leads only; cap 40→55; circuit breaker; mail-tester before go-live |
| Secrets leakage | `.env` in `.gitignore` + `.dockerignore`; env files `chmod 600` on the server; image only moved by `scp`; check `/app` in the image has no `.env` |
| Exposed dashboard | Only Caddy on 80/443; strong `ADMIN_PASSWORD`; optional IP allow-list in Caddy |
| Disk full | Docker log cap, 14-day backup pruning, `df -h` |
