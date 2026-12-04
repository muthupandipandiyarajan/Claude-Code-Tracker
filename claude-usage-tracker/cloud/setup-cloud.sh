#!/usr/bin/env bash
# =============================================================================================
#  Claude usage tracker - cloud server setup (Ubuntu 22.04+ / Debian 12+, x86_64 or arm64)
#
#  Normally started for you by upload-to-cloud.ps1 on the admin PC. Manual use, from the
#  uploaded folder on the server:
#      sudo bash cloud/setup-cloud.sh                    # free address: https://<ip-with-dashes>.sslip.io
#      sudo bash cloud/setup-cloud.sh usage.example.com  # your own domain (its DNS A record -> this server)
#
#  What it does: installs Python 3 + Caddy, runs the app as a service on 127.0.0.1 only, puts
#  Caddy in front for automatic HTTPS, opens ports 80/443, enables a nightly backup, and checks
#  everything. Safe to run again: it updates the app files and keeps the existing data.
# =============================================================================================
set -euo pipefail

APP_DIR=/opt/claude-usage
SVC_USER=claudeusage
SERVICE=claude-usage
PORT=8787
BACKUP_DIR=/var/backups/claude-usage
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # the uploaded app folder
DOMAIN="${1:-${DOMAIN:-}}"
APP_FILES="server.py dashboard.html agent.py install-template.ps1 uninstall-template.ps1 README.md"

step() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m%s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m%s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Run as root: sudo bash $0 $*"
for f in server.py dashboard.html agent.py; do
  [ -f "$SRC_DIR/$f" ] || die "Missing $SRC_DIR/$f - run this from the uploaded claude-usage folder."
done
command -v apt-get >/dev/null || die "This script needs Ubuntu or Debian (apt-get not found)."

# --------------------------------------------------------------------------------------------
step "1/7  Installing Python 3 and Caddy"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 curl ca-certificates gnupg >/dev/null
if ! command -v caddy >/dev/null; then
  # official Caddy package repository (https://caddyserver.com/docs/install#debian-ubuntu-raspbian)
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
    > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq
  apt-get install -y -qq caddy >/dev/null
fi
python3 -c 'import sys; assert sys.version_info >= (3, 8)' || die "Python 3.8+ is required."
ok "Python $(python3 -c 'import platform; print(platform.python_version())'), $(caddy version | cut -d' ' -f1)"

# --------------------------------------------------------------------------------------------
step "2/7  Public address"
if [ -z "$DOMAIN" ]; then
  IP="$(curl -4 -fsS --max-time 10 https://api.ipify.org || true)"
  [ -n "$IP" ] || IP="$(hostname -I | awk '{print $1}')"
  [[ "$IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "Could not find this server's public IPv4 address. Pass a domain: sudo bash $0 usage.example.com"
  DOMAIN="${IP//./-}.sslip.io"          # free hostname that always points to $IP
fi
[[ "$DOMAIN" =~ ^[A-Za-z0-9.-]+$ ]] || die "Invalid domain: $DOMAIN"
URL="https://$DOMAIN"
ok "$URL"

# --------------------------------------------------------------------------------------------
step "3/7  App files ($APP_DIR)"
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$SVC_USER"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 750 "$APP_DIR"
for f in $APP_FILES; do
  if [ -f "$SRC_DIR/$f" ]; then
    install -o "$SVC_USER" -g "$SVC_USER" -m 640 "$SRC_DIR/$f" "$APP_DIR/$f"
  fi
done
if [ -f "$APP_DIR/usage.db" ]; then
  ok "Keeping the existing data in $APP_DIR/usage.db"
elif [ -f "$SRC_DIR/usage-migrate.db" ]; then
  install -o "$SVC_USER" -g "$SVC_USER" -m 600 "$SRC_DIR/usage-migrate.db" "$APP_DIR/usage.db"
  ok "Imported the data from the admin PC (machines, usage history, admin login)"
else
  warn "No existing data uploaded - you will create the admin login in the browser."
fi
printf '{\n  "public_url": "%s",\n  "trust_proxy": true\n}\n' "$URL" > "$APP_DIR/settings.json"
chown "$SVC_USER:$SVC_USER" "$APP_DIR/settings.json"; chmod 640 "$APP_DIR/settings.json"

# --------------------------------------------------------------------------------------------
step "4/7  Service (starts at boot, restarts if it stops)"
cat > "/etc/systemd/system/$SERVICE.service" <<EOF
[Unit]
Description=Claude Code usage tracker
After=network-online.target
Wants=network-online.target

[Service]
User=$SVC_USER
Group=$SVC_USER
WorkingDirectory=$APP_DIR
# 127.0.0.1 only: the internet reaches it through Caddy (HTTPS), never directly
ExecStart=/usr/bin/python3 -u -B $APP_DIR/server.py --host 127.0.0.1 --port $PORT
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$APP_DIR

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1
systemctl restart "$SERVICE"
for _ in $(seq 1 30); do
  curl -fsS --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1 \
  || die "The app did not start. See: journalctl -u $SERVICE -n 50"
ok "App running on 127.0.0.1:$PORT"

# --------------------------------------------------------------------------------------------
step "5/7  HTTPS with Caddy"
CADDYFILE=/etc/caddy/Caddyfile
if [ -f "$CADDYFILE" ] && ! grep -q "managed by claude-usage setup" "$CADDYFILE"; then
  cp "$CADDYFILE" "$CADDYFILE.bak.$(date +%Y%m%d%H%M%S)"   # keep any previous configuration
fi
cat > "$CADDYFILE" <<EOF
# managed by claude-usage setup (re-running setup-cloud.sh rewrites this file)
$DOMAIN {
	encode gzip
	reverse_proxy 127.0.0.1:$PORT
}
EOF
caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null 2>&1 || die "Caddy configuration is invalid."
systemctl enable caddy >/dev/null 2>&1
systemctl restart caddy
ok "Caddy serves $URL (certificate is requested automatically)"

# --------------------------------------------------------------------------------------------
step "6/7  Firewall and nightly backup"
# (grep without -q: with pipefail, -q can make the pipeline fail when it stops reading early)
if command -v ufw >/dev/null && ufw status 2>/dev/null | grep "Status: active" >/dev/null; then
  ufw allow OpenSSH >/dev/null; ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null
  ok "ufw: allowed SSH, 80 and 443"
fi
# Oracle Cloud's Ubuntu images reject everything except SSH with iptables rules
if command -v iptables >/dev/null && iptables -S INPUT 2>/dev/null | grep -- "-j REJECT" >/dev/null; then
  pos="$(iptables -L INPUT --line-numbers -n | awk '/REJECT/ {print $1; exit}')"
  for p in 443 80; do
    iptables -C INPUT -p tcp --dport "$p" -m state --state NEW -j ACCEPT 2>/dev/null \
      || iptables -I INPUT "$pos" -p tcp --dport "$p" -m state --state NEW -j ACCEPT
  done
  if command -v netfilter-persistent >/dev/null; then netfilter-persistent save >/dev/null 2>&1 || true; fi
  ok "iptables: opened 80 and 443"
fi

install -d -o "$SVC_USER" -g "$SVC_USER" -m 750 "$BACKUP_DIR"
cat > /usr/local/bin/claude-usage-backup <<'EOF'
#!/bin/sh
# Consistent copy of the usage database; keeps the last 14 days.
set -e
python3 - <<'PY'
import datetime, sqlite3
src = sqlite3.connect("file:/opt/claude-usage/usage.db?mode=ro", uri=True)
dst = sqlite3.connect("/var/backups/claude-usage/usage-%s.db" % datetime.date.today().isoformat())
src.backup(dst)
dst.close(); src.close()
PY
ls -1t /var/backups/claude-usage/usage-*.db 2>/dev/null | tail -n +15 | xargs -r rm -f
EOF
chmod 755 /usr/local/bin/claude-usage-backup
cat > "/etc/systemd/system/$SERVICE-backup.service" <<EOF
[Unit]
Description=Backup of the Claude usage data
[Service]
Type=oneshot
User=$SVC_USER
ExecStart=/usr/local/bin/claude-usage-backup
EOF
cat > "/etc/systemd/system/$SERVICE-backup.timer" <<EOF
[Unit]
Description=Daily backup of the Claude usage data
[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=1h
[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now "$SERVICE-backup.timer" >/dev/null 2>&1
if [ -f "$APP_DIR/usage.db" ]; then
  systemctl start "$SERVICE-backup.service" && ok "Backup made in $BACKUP_DIR (daily from now on)"
fi

# --------------------------------------------------------------------------------------------
step "7/7  Checking $URL"
HTTPS_OK=0
for _ in $(seq 1 45); do
  if curl -fsS --max-time 5 "$URL/api/health" >/dev/null 2>&1; then HTTPS_OK=1; break; fi
  sleep 2
done
if [ "$HTTPS_OK" = 1 ]; then
  ok "HTTPS works: $URL"
else
  warn "HTTPS is not answering yet. Usually the certificate just needs another minute."
  warn "If it stays down: open ports 80 and 443 in your cloud provider's firewall / security list,"
  warn "then run: sudo systemctl restart caddy   (logs: journalctl -u caddy -n 50)"
fi

KEY="$(journalctl -u "$SERVICE" --no-pager -n 200 2>/dev/null | grep -o 'Setup key: [A-F0-9]*' | tail -n 1 || true)"

echo
ok "================  Done  ================"
echo "  Dashboard:   $URL"
if [ -n "$KEY" ]; then
  echo "  First login: open the dashboard and create the admin login. $KEY"
else
  echo "  Login:       same admin username and password as before"
fi
echo
echo "  Useful commands on this server:"
echo "    status:   systemctl status $SERVICE caddy"
echo "    logs:     journalctl -u $SERVICE -f"
echo "    backups:  ls $BACKUP_DIR"
echo "    update:   upload the new files and run this script again"
echo
echo "PUBLIC_URL=$URL"
