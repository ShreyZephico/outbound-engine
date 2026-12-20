#!/usr/bin/env bash
# One-time setup of a fresh Ubuntu 24.04 Vultr server for Outbound Engine v2. Run as root:
#   scp deploy/server-setup.sh root@SERVER_IP:/root/ && ssh root@SERVER_IP 'bash /root/server-setup.sh'
# Safe to run again: every step checks first.
set -euo pipefail

DEPLOY_USER="${DEPLOY_USER:-deploy}"
APP_DIR="/opt/outbound"
APP_UID=10001          # the engine container's user (see Dockerfile)

[ "$(id -u)" -eq 0 ] || { echo "Run as root."; exit 1; }
say() { printf '\n==> %s\n' "$*"; }

say "System updates (and automatic security updates from now on)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get upgrade -y
apt-get install -y unattended-upgrades sqlite3 rclone netcat-openbsd curl ca-certificates ufw
dpkg-reconfigure -f noninteractive unattended-upgrades

say "Timezone: Asia/Kolkata (the engine's daily jobs run on India time)"
timedatectl set-timezone Asia/Kolkata

say "2 GB swap (1 GB RAM servers need it)"
if ! grep -q '/swapfile' <<< "$(swapon --show)"; then
  [ -f /swapfile ] || fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
else
  echo "swap already on"
fi

say "Firewall: only SSH, HTTP, HTTPS"
ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable
ufw status verbose

say "Docker"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
fi
mkdir -p /etc/docker
if [ ! -f /etc/docker/daemon.json ]; then
  # cap container logs: 5 files x 10 MB each, so logs can never fill the disk
  cat > /etc/docker/daemon.json <<'JSON'
{ "log-driver": "json-file", "log-opts": { "max-size": "10m", "max-file": "5" } }
JSON
  systemctl restart docker
fi
systemctl enable --now docker

say "User '$DEPLOY_USER' (in the docker group, with root's SSH key)"
if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
  adduser --disabled-password --gecos "" "$DEPLOY_USER"
fi
usermod -aG docker "$DEPLOY_USER"
if [ -f /root/.ssh/authorized_keys ]; then
  install -d -m 700 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "/home/$DEPLOY_USER/.ssh"
  install -m 600 -o "$DEPLOY_USER" -g "$DEPLOY_USER" /root/.ssh/authorized_keys "/home/$DEPLOY_USER/.ssh/authorized_keys"
fi

say "App folder $APP_DIR"
mkdir -p "$APP_DIR/data" "$APP_DIR/backups" "$APP_DIR/config" "$APP_DIR/logs"
chown "$DEPLOY_USER:$DEPLOY_USER" "$APP_DIR" "$APP_DIR/config" "$APP_DIR/logs"
# data/ and backups/ belong to the container user, so the engine and Litestream can write there
chown -R "$APP_UID:$APP_UID" "$APP_DIR/data" "$APP_DIR/backups"
chmod 750 "$APP_DIR/data"
chmod 755 "$APP_DIR/backups"

say "SSH password login"
answer="y"
if [ -t 0 ]; then
  read -r -p "Turn off SSH password login (keys only)? [Y/n] " answer || true
  answer="${answer:-y}"
fi
case "$answer" in
  [Nn]*) echo "left as it is" ;;
  *)
    # sshd keeps the FIRST value it reads, and cloud images ship 50-cloud-init.conf with
    # "PasswordAuthentication yes": our file must sort before it, hence 01-
    rm -f /etc/ssh/sshd_config.d/99-keys-only.conf
    cat > /etc/ssh/sshd_config.d/01-keys-only.conf <<'CONF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
CONF
    sshd -t
    systemctl reload ssh || systemctl reload sshd
    if grep -qi '^passwordauthentication no' <<< "$(sshd -T)"; then
      echo "password login off (keys only)"
    else
      echo "WARNING: sshd still allows password login; check /etc/ssh/sshd_config.d/" >&2
    fi
    ;;
esac

say "Done. Next: log in as $DEPLOY_USER (ssh $DEPLOY_USER@<server-ip>) and run deploy/check-zoho.sh"
