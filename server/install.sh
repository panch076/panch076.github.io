#!/usr/bin/env bash
# Installs the upload server on a Linux Mint / Ubuntu / Debian computer and
# puts it on the internet with Tailscale Funnel.
#
#   curl -fsSL https://krishaypanchal.me/server/install.sh | sudo bash
#
# Safe to run again: it updates the program and keeps your upload key and files.
set -euo pipefail

SOURCE="https://krishaypanchal.me/server"
PORT=8090
APP_DIR=/opt/uploader
DATA_DIR=/srv/uploads
ENV_FILE=/etc/uploader.env

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this with sudo:  curl -fsSL $SOURCE/install.sh | sudo bash"
  exit 1
fi

say "Installing what the server needs"
need=()
command -v python3 >/dev/null || need+=(python3)
command -v curl >/dev/null || need+=(curl)
if [ ${#need[@]} -gt 0 ]; then
  apt-get update -qq
  apt-get install -y -qq "${need[@]}"
fi

say "Setting up the upload server"
id uploader >/dev/null 2>&1 || useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin uploader
mkdir -p "$APP_DIR" "$DATA_DIR"
curl -fsSL "$SOURCE/uploader.py?$(date +%s)" -o "$APP_DIR/uploader.py.new"
mv "$APP_DIR/uploader.py.new" "$APP_DIR/uploader.py"
chmod 755 "$APP_DIR/uploader.py"
chown uploader:uploader "$DATA_DIR"

if [ ! -f "$ENV_FILE" ]; then
  KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
  cat > "$ENV_FILE" <<EOF
UPLOAD_TOKEN=$KEY
PUBLIC_URL=
DATA_DIR=$DATA_DIR
PORT=$PORT
MAX_MB=500
ALLOWED_ORIGINS=https://krishaypanchal.me,https://www.krishaypanchal.me
EOF
fi
chmod 600 "$ENV_FILE"

cat > /etc/systemd/system/uploader.service <<EOF
[Unit]
Description=File upload server for krishaypanchal.me/upload
After=network-online.target
Wants=network-online.target

[Service]
User=uploader
Group=uploader
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/python3 $APP_DIR/uploader.py
Restart=always
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now uploader >/dev/null
systemctl restart uploader

say "Connecting to Tailscale (gives this computer a public https address)"
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
systemctl enable --now tailscaled >/dev/null 2>&1 || true

state() { tailscale status --json 2>/dev/null | python3 -c 'import sys,json; print(json.load(sys.stdin).get("BackendState",""))' 2>/dev/null || true; }
if [ "$(state)" != "Running" ]; then
  echo "Open the link Tailscale prints below and sign in (a free account is fine)."
  tailscale up
fi

say "Turning on Tailscale Funnel"
echo "If Tailscale prints a link to enable Funnel, open it, approve, and this will continue."
tailscale funnel --bg "$PORT"

HOST=$(tailscale status --json | python3 -c 'import sys,json; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
URL="https://$HOST"
sed -i "s#^PUBLIC_URL=.*#PUBLIC_URL=$URL#" "$ENV_FILE"
systemctl restart uploader

KEY=$(sed -n 's/^UPLOAD_TOKEN=//p' "$ENV_FILE")
sleep 2
if curl -fsS -o /dev/null -H "Authorization: Bearer $KEY" "http://127.0.0.1:$PORT/api/check"; then
  STATUS="running"
else
  STATUS="NOT responding. Check: sudo journalctl -u uploader -n 50"
fi

cat <<EOF

=====================================================================
 Upload server is $STATUS.

 Open https://krishaypanchal.me/upload/ and enter:

   Server address:  $URL
   Upload key:      $KEY

 Files are stored in $DATA_DIR on this computer.
 Links only work while this computer is on and awake.
 To see the key again:  sudo grep UPLOAD_TOKEN $ENV_FILE
=====================================================================
EOF
