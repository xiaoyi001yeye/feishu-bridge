#!/usr/bin/env bash
# Install feishu-bridge on a systemd host (idempotent).
#
# Run from the unpacked package root as root:
#     sudo ./deploy/install.sh
#
# Layout:
#   /opt/feishu-bridge            code + venv
#   /etc/feishu-bridge/bridge.env secrets (you create this, root 0600)
#   /var/lib/feishu-bridge        sqlite state + multica CLI home
#   /var/log/feishu-bridge        log file rotated by logrotate
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR=/opt/feishu-bridge
ETC_DIR=/etc/feishu-bridge
STATE_DIR=/var/lib/feishu-bridge
LOG_DIR=/var/log/feishu-bridge
USER_NAME=feishu-bridge

if [[ $EUID -ne 0 ]]; then
  echo "must run as root" >&2
  exit 1
fi

id -u "$USER_NAME" >/dev/null 2>&1 || useradd --system --create-home --home-dir "$STATE_DIR" --shell /usr/sbin/nologin "$USER_NAME"

install -d -m 0755 "$APP_DIR"
install -d -m 0750 -o "$USER_NAME" -g "$USER_NAME" "$STATE_DIR" "$LOG_DIR"
install -d -m 0700 "$ETC_DIR"
install -m 0640 "$SRC_DIR/requirements.txt" "$APP_DIR/requirements.txt"
rm -rf "$APP_DIR/bridge"
cp -r "$SRC_DIR/bridge" "$APP_DIR/bridge"
install -m 0644 "$SRC_DIR/deploy/feishu-bridge.service" /etc/systemd/system/feishu-bridge.service
install -m 0644 "$SRC_DIR/deploy/logrotate-feishu-bridge.conf" /etc/logrotate.d/feishu-bridge

if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
  if ! python3 -m venv "$APP_DIR/.venv"; then
    echo "python3 -m venv failed: install python3-venv (apt install python3-venv) and re-run" >&2
    exit 1
  fi
fi
"$APP_DIR/.venv/bin/pip" install --upgrade pip >/dev/null
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

if [[ ! -f "$ETC_DIR/bridge.env" ]]; then
  install -m 0600 -o root -g root "$SRC_DIR/config.example.env" "$ETC_DIR/bridge.env"
  echo "created $ETC_DIR/bridge.env from the example -- fill in the real values" >&2
fi

touch "$LOG_DIR/bridge.log"
chown "$USER_NAME:$USER_NAME" "$LOG_DIR/bridge.log"
chmod 0600 "$LOG_DIR/bridge.log"

systemctl daemon-reload
systemctl enable feishu-bridge.service

echo
echo "next steps:"
echo "  1. edit $ETC_DIR/bridge.env (app secret, bot open_id, MULTICA_CLI_PATH, ...)"
echo "     required too: MULTICA_WORKSPACE_ID -- --assignee <name> cannot resolve without it"
echo "  2. make sure '$USER_NAME' has a working multica CLI session:"
echo "       sudo -u $USER_NAME HOME=$STATE_DIR multica login --token 'mul_xxx'   # first time"
echo "       sudo -u $USER_NAME HOME=$STATE_DIR multica auth status               # self-check"
echo "  3. systemctl restart feishu-bridge && sudo tail -f /var/log/feishu-bridge/bridge.log"
echo "  4. curl -s 127.0.0.1:8080/healthz"
