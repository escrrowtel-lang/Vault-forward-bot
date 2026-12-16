#!/usr/bin/env bash
# Update an existing installation to the latest commit on main.
# Run on the VPS as root:  sudo bash /opt/vault-forward-bot/deploy/deploy.sh
set -euo pipefail

APP_USER="vault"
APP_DIR="/opt/vault-forward-bot"
BRANCH="main"

cd "$APP_DIR"
echo "==> Pulling $BRANCH"
sudo -u "$APP_USER" git -C "$APP_DIR" fetch origin "$BRANCH"
sudo -u "$APP_USER" git -C "$APP_DIR" reset --hard "origin/$BRANCH"

echo "==> Updating dependencies"
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "==> Applying migrations"
sudo -u "$APP_USER" bash -c "cd $APP_DIR && .venv/bin/python -m vault.migrate"

echo "==> Restarting service"
systemctl restart vault-forward-bot
sleep 3
systemctl is-active --quiet vault-forward-bot && echo "vault-forward-bot is active" || {
  echo "Service failed to start. Recent logs:" >&2
  journalctl -u vault-forward-bot -n 50 --no-pager >&2
  exit 1
}
