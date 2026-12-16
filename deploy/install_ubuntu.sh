#!/usr/bin/env bash
# First-time installation on Ubuntu 22.04 / 24.04.
# Run as root:  sudo bash deploy/install_ubuntu.sh
set -euo pipefail

APP_USER="vault"
APP_DIR="/opt/vault-forward-bot"
REPO_URL="https://github.com/escrrowtel-lang/Vault-forward-bot.git"
DB_NAME="vault_forward"
DB_USER="vault"

if [[ $EUID -ne 0 ]]; then
  echo "Run as root: sudo bash $0" >&2
  exit 1
fi

echo "==> Installing system packages"
apt-get update
apt-get install -y git python3 python3-venv python3-pip postgresql postgresql-contrib

PY_MINOR="$(python3 -c 'import sys; print(sys.version_info.minor)')"
PY_MAJOR="$(python3 -c 'import sys; print(sys.version_info.major)')"
if (( PY_MAJOR < 3 || (PY_MAJOR == 3 && PY_MINOR < 12) )); then
  echo "Python 3.12+ is required. Install python3.12 (deadsnakes PPA on older Ubuntu) and re-run." >&2
  exit 1
fi

echo "==> Creating service user"
id -u "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"

echo "==> Fetching code"
if [[ ! -d "$APP_DIR/.git" ]]; then
  git clone "$REPO_URL" "$APP_DIR"
fi
mkdir -p "$APP_DIR/data/sessions" "$APP_DIR/logs"

echo "==> Creating virtualenv and installing dependencies"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "==> Preparing PostgreSQL"
if [[ ! -f "$APP_DIR/.db_password" ]]; then
  openssl rand -hex 24 > "$APP_DIR/.db_password"
  chmod 600 "$APP_DIR/.db_password"
fi
DB_PASS="$(cat "$APP_DIR/.db_password")"
sudo -u postgres psql -v ON_ERROR_STOP=1 -tc "SELECT 1 FROM pg_roles WHERE rolname='${DB_USER}'" | grep -q 1 \
  || sudo -u postgres psql -v ON_ERROR_STOP=1 -c "CREATE ROLE ${DB_USER} LOGIN PASSWORD '${DB_PASS}'"
sudo -u postgres psql -v ON_ERROR_STOP=1 -tc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1 \
  || sudo -u postgres createdb -O "$DB_USER" "$DB_NAME"

if [[ ! -f "$APP_DIR/.env" ]]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  sed -i "s|^DATABASE_URL=.*|DATABASE_URL=postgresql://${DB_USER}:${DB_PASS}@127.0.0.1:5432/${DB_NAME}|" "$APP_DIR/.env"
  chmod 600 "$APP_DIR/.env"
  echo "Created $APP_DIR/.env from the template. EDIT IT NOW (API ID/HASH, BOT_TOKEN, ADMIN_USER_IDS)."
fi

chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 700 "$APP_DIR/data" "$APP_DIR/data/sessions"

echo "==> Applying database migrations"
sudo -u "$APP_USER" bash -c "cd $APP_DIR && .venv/bin/python -m vault.migrate"

echo "==> Installing systemd service"
cp "$APP_DIR/deploy/vault-forward-bot.service" /etc/systemd/system/vault-forward-bot.service
systemctl daemon-reload
systemctl enable vault-forward-bot.service

echo
echo "Installation finished. Next:"
echo "  1. Edit $APP_DIR/.env with your Telegram credentials."
echo "  2. sudo systemctl start vault-forward-bot"
echo "  3. sudo journalctl -u vault-forward-bot -f"
