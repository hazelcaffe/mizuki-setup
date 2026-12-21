#!/usr/bin/env bash
# Install the Mizuki Discord listener on a Debian/Ubuntu LXC or VM.
# Idempotent: safe to re-run. Never embeds a token; you place it yourself.
set -euo pipefail

INSTALL_DIR=/opt/mizuki-discord
STATE_DIR=/var/lib/mizuki-discord
TOKEN_PATH=/root/.discord-token
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "run as root" >&2
  exit 1
fi

echo "==> apt deps"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip ffmpeg >/dev/null

echo "==> dirs"
mkdir -p "$INSTALL_DIR" "$STATE_DIR/attachments"

echo "==> files"
install -m 644 "$SCRIPT_DIR/listener.py" "$INSTALL_DIR/listener.py"
install -m 755 "$SCRIPT_DIR/claim.py" "$INSTALL_DIR/claim.py"

echo "==> venv + discord.py-self"
# Always the library. A hand-rolled gateway client gets the session
# killed and the token invalidated. See docs/operations.md.
if [ ! -x "$INSTALL_DIR/venv/bin/python" ]; then
  python3 -m venv "$INSTALL_DIR/venv"
fi
"$INSTALL_DIR/venv/bin/pip" install -q --upgrade pip
"$INSTALL_DIR/venv/bin/pip" install -q "discord.py-self==2.1.0"

echo "==> config"
if [ ! -f "$STATE_DIR/config.json" ]; then
  read -r -p "Owner Discord user ID: " OWNER_ID
  printf '{"owner_id": %s}\n' "$OWNER_ID" > "$STATE_DIR/config.json"
  echo "wrote $STATE_DIR/config.json"
else
  echo "config.json exists, leaving it"
fi
if [ ! -f "$STATE_DIR/rules.json" ]; then
  cp "$SCRIPT_DIR/rules.example.json" "$STATE_DIR/rules.json"
  echo "copied rules.example.json to $STATE_DIR/rules.json, edit it with real IDs"
fi

echo "==> token"
if [ ! -f "$TOKEN_PATH" ]; then
  echo "No token at $TOKEN_PATH yet."
  echo "Create the Discord account, extract its token, then run:"
  echo "  umask 077 && cat > $TOKEN_PATH   # paste token, Ctrl-D"
  echo "Then re-run this script to start the service."
else
  chmod 600 "$TOKEN_PATH"
  echo "token present (mode 600)"
fi

echo "==> systemd"
install -m 644 "$SCRIPT_DIR/mizuki-discord.service" /etc/systemd/system/mizuki-discord.service
systemctl daemon-reload
systemctl enable mizuki-discord >/dev/null
if [ -f "$TOKEN_PATH" ]; then
  systemctl restart mizuki-discord
  sleep 3
  systemctl --no-pager --lines=5 status mizuki-discord || true
  echo "listener started; check: journalctl -u mizuki-discord -f"
else
  echo "service enabled but not started (no token yet)"
fi
