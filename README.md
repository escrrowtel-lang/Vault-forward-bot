# Vault Forward Bot

A multi-account **Original Forward** task system for Telegram, built on Telethon (MTProto) with PostgreSQL task history, a button-driven control panel, and Ubuntu/systemd deployment.

It forwards messages from a **public or otherwise accessible** source group or channel that a connected account can already read, into a destination you choose, using Telegram's native forwarding. Captions, original sender and source attribution are preserved by Telegram itself.

## What it does

- **Up to 4 Telegram accounts**, each with its own MTProto session file, source, destination, tasks, logs and statistics.
- **Manual account selection** before every task.
- **Analysis first**: counts total, forwardable, media, text-only and service messages before anything is sent.
- **Original Forward** via `forwardMessages`, in batches of up to 100 IDs, in message order.
- **Live progress** in one status message that is edited in place, with Pause, Resume and Stop buttons.
- **Duplicate protection**: every source message is recorded per task with a unique constraint; recorded messages are never sent twice.
- **Crash and restart safety**: running tasks resume automatically when the service restarts; messages caught mid-send are flagged `needs_review` instead of being re-sent.
- **FloodWait and rate limits**: waits the exact time Telegram asks, respects slow mode, backs off on transient RPC errors, and pauses between batches.
- **Restrictions are respected, not bypassed**: sources that forbid forwarding are skipped and reported with the reason.
- **Logs** per account (`logs/accounts/account_<id>.log`) and per task (`logs/tasks/task_<id>.log`).

### Not included

Clean Media Copy mode (stripping captions/attribution and re-posting media) is intentionally not implemented. Forwarding is done only through Telegram's native forward function.

### Limits you should know about

- Only chats the connected account can already see can be read. A private or invite-only chat the account has not joined cannot be used. The bot does not join chats on your behalf.
- Telegram's own limits apply to forwarding: restricted sources and destinations that forbid posting will be reported, not worked around.
- Keep request volume reasonable. The default delay between batches is 2 seconds; raise `DELAY_BETWEEN_BATCHES` for large jobs.
- Use this only with content you have the right to forward and in line with Telegram's Terms of Service.

## Project structure

```
vault/
  main.py          entry point (python -m vault.main)
  config.py        environment-based settings
  db.py            PostgreSQL repository (asyncpg)
  migrate.py       ordered SQL migrations (python -m vault.migrate)
  accounts.py      Telethon sessions and interactive login (max 4)
  tasks.py         Original Forward engine, progress, pause/resume/stop, restore
  bot_ui.py        control panel (inline buttons)
  batching.py      pure: 100-ID batching
  policy.py        pure: eligibility and skip reasons
  logging_setup.py account and task log files
migrations/        001_init.sql
deploy/            systemd unit, Ubuntu installer, update script
tests/             pytest suite (pure logic and config)
.github/workflows/ CI tests and SSH deploy on push to main
```

## Environment variables

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `TG_API_ID` | yes | - | API ID from https://my.telegram.org |
| `TG_API_HASH` | yes | - | API hash from https://my.telegram.org |
| `BOT_TOKEN` | yes | - | Control bot token from @BotFather |
| `ADMIN_USER_IDS` | yes | - | Comma-separated Telegram user IDs allowed to use the panel |
| `DATABASE_URL` | yes | - | `postgresql://user:pass@host:5432/db` |
| `SESSIONS_DIR` | no | `data/sessions` | Where account session files are stored (mode 700) |
| `LOG_DIR` | no | `logs` | Account and task logs |
| `MAX_ACCOUNTS` | no | `4` | Account limit (hard maximum 4) |
| `BATCH_SIZE` | no | `100` | IDs per forward call (hard maximum 100) |
| `DELAY_BETWEEN_BATCHES` | no | `2.0` | Seconds to wait between read batches |
| `PROGRESS_UPDATE_INTERVAL` | no | `10.0` | Seconds between status-message edits |
| `MAX_RETRIES_PER_BATCH` | no | `5` | Retries for transient RPC errors per batch |
| `LOG_LEVEL` | no | `INFO` | Logging level |

Copy `.env.example` to `.env` and fill it in. `.env` is git-ignored and must never be committed.

## PostgreSQL

Tables created by `migrations/001_init.sql`:

- `accounts`: one row per Telegram account (label, phone, session file, authorization state).
- `tasks`: one row per forwarding task (account, source, destination, status, counters, resume cursor, status message).
- `processed_items`: one row per source message per task, with `UNIQUE (task_id, source_chat_id, source_message_id)`. This is the duplicate-protection guarantee.
- `schema_migrations`: records applied migrations.

Create the role and database manually if you are not using the installer:

```bash
sudo -u postgres psql -c "CREATE ROLE vault LOGIN PASSWORD 'choose-a-strong-password';"
sudo -u postgres createdb -O vault vault_forward
python -m vault.migrate
```

## Local development

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env         # then edit it
python -m vault.migrate
python -m pytest -q
python -m vault.main
```

## VPS installation (Ubuntu 22.04 / 24.04)

Requirements: Ubuntu with root access, Python 3.12 or newer, and a Telegram API ID/hash plus a control bot token.

```bash
# 1. Fetch the repository and run the installer (creates the vault user, venv, PostgreSQL DB, .env, systemd unit)
sudo apt-get update && sudo apt-get install -y git
sudo git clone https://github.com/escrrowtel-lang/Vault-forward-bot.git /opt/vault-forward-bot
sudo bash /opt/vault-forward-bot/deploy/install_ubuntu.sh

# 2. Fill in credentials
sudo nano /opt/vault-forward-bot/.env
#   TG_API_ID, TG_API_HASH, BOT_TOKEN, ADMIN_USER_IDS

# 3. Start
sudo systemctl start vault-forward-bot
```

If `python3 --version` is below 3.12 on your Ubuntu release, install 3.12 first (for example via the deadsnakes PPA: `sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt-get install -y python3.12 python3.12-venv`) and adjust the installer's `python3` call accordingly.

## Deployment commands

Update to the latest `main` commit:

```bash
sudo bash /opt/vault-forward-bot/deploy/deploy.sh
```

This fetches and hard-resets to `origin/main`, updates dependencies, applies new migrations, and restarts the service. It discards local edits on the VPS, so keep changes in git.

## systemd

```bash
sudo systemctl start   vault-forward-bot   # start
sudo systemctl stop    vault-forward-bot   # stop (tasks resume on next start)
sudo systemctl restart vault-forward-bot   # restart
sudo systemctl enable  vault-forward-bot   # start automatically on boot
sudo systemctl status  vault-forward-bot   # status
```

The unit restarts automatically on failure (`Restart=always`, 5-second delay) and runs as the unprivileged `vault` user with filesystem hardening.

## Logs and status

```bash
sudo systemctl status vault-forward-bot --no-pager
sudo journalctl -u vault-forward-bot -f                      # live service log
sudo journalctl -u vault-forward-bot --since "1 hour ago"    # recent log
tail -f /opt/vault-forward-bot/logs/accounts/account_1.log   # one account
tail -f /opt/vault-forward-bot/logs/tasks/task_1.log         # one task
```

Database checks:

```bash
sudo -u postgres psql vault_forward -c "SELECT id, status, sent_count, failed_count, skipped_count FROM tasks ORDER BY id DESC LIMIT 10;"
sudo -u postgres psql vault_forward -c "SELECT status, count(*) FROM processed_items GROUP BY status;"
sudo -u postgres psql vault_forward -c "SELECT * FROM processed_items WHERE status = 'needs_review' LIMIT 50;"
```

## Automatic deployment after GitHub pushes

The workflow `.github/workflows/deploy.yml` runs the test suite on every push to `main` and, if it passes, deploys to the VPS over SSH by running `deploy/deploy.sh`.

1. On the VPS, create a dedicated deploy key and authorize it for a sudo-capable user:

   ```bash
   ssh-keygen -t ed25519 -f ~/vault_deploy_key -N ""
   cat ~/vault_deploy_key.pub >> ~/.ssh/authorized_keys
   ```

   Allow that user to run only the deploy script without a password prompt. Create `/etc/sudoers.d/vault-deploy` with `sudo visudo -f /etc/sudoers.d/vault-deploy` and this single line (replace `deploy-user`):

   ```
   deploy-user ALL=(root) NOPASSWD: /opt/vault-forward-bot/deploy/deploy.sh
   ```

   The workflow runs exactly that path with `sudo -n`, so no other commands are allowed.

2. In GitHub, go to **Settings → Environments → New environment** named `production`, then add these secrets:

   - `VPS_HOST`: the VPS IP or hostname
   - `VPS_USER`: the SSH user (for example `deploy-user`)
   - `VPS_SSH_KEY`: the contents of `~/vault_deploy_key` (the private key)

3. Push to `main`. The Actions tab shows the test and deploy jobs.

The deploy job runs `deploy/deploy.sh` on the VPS, which pulls the latest commit, updates packages, applies migrations and restarts the service. Keep secrets only in GitHub secrets and the VPS `.env`; neither is ever committed.

## Connecting Telegram accounts and forwarding

1. **Find your control bot** in Telegram (the username you created in @BotFather) and send `/menu`. Only user IDs in `ADMIN_USER_IDS` can use it.
2. **Add an account**: tap **Add Account**, send a label (for example `main`), then the phone number in international format (for example `+919812345678`), then the login code Telegram sends to that account, then the two-step verification password if the account has one. Send `/cancel` at any point to abort. The account limit is 4.
3. **Select the account**: tap **Select Account** and choose it. Every task uses the selected account.
4. **Create a task**: tap **New Task**, then:
   - **Add Source**: send a public `@username`, a `t.me/...` link, or a numeric ID. The selected account must be able to see it.
   - **Add Destination**: send the destination the same way. The account must be allowed to post there.
   - **Analyze**: counts every historical message and how many are forwardable. Nothing is sent yet.
   - **Start Processing**: starts the task. A status message appears with live progress and Pause, Resume and Stop buttons.
5. **Monitor**: **Active Tasks** lists running tasks; **Task History** shows recent ones; **Statistics** shows per-account totals.
6. **Pause, Resume, Stop**: use the buttons on the status message or in **Active Tasks**. Stop ends the task with status `stopped`; a paused or stopped task is never resumed automatically.

Restrictions: if Telegram forbids forwarding from a source, Analyze reports it and Start is disabled. If a single batch hits a restriction mid-run, those messages are skipped and the reason is recorded.

## Troubleshooting

- **"not connected"** after a restart: the account's session has expired. Check `account_<id>.log`; remove the account and add it again through the panel.
- **FloodWait**: the engine waits the requested time automatically; the status message shows it.
- **Messages in `needs_review`**: a crash happened while they were being sent. They are not re-sent automatically, to prevent duplicates. Check the destination and decide manually.
- **Service will not start**: `journalctl -u vault-forward-bot -n 100 --no-pager`. Common causes are a wrong `DATABASE_URL`, missing `.env` values, or migrations not applied (`python -m vault.migrate`).
