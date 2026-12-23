"""Remove an account from the VPS command line.

Usage (on the VPS, as the vault user or root):
    cd /opt/vault-forward-bot && .venv/bin/python -m vault.remove_account <account_id>

Add --yes to skip the confirmation prompt. Stop the bot first if it is holding
the session file: sudo systemctl stop vault-forward-bot
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from vault.config import Settings
from vault.db import Database
from vault.removal import RemovalError, remove_account


async def _run(account_id: int, assume_yes: bool) -> int:
    settings = Settings.from_env()
    db = await Database.connect(settings.database_url)
    try:
        account = await db.get_account(account_id)
        if account is None:
            print(f"No account with id {account_id}.")
            return 1
        if not assume_yes:
            print(f"This deletes account {account_id} ({account.label}) and its task history.")
            if input("Type 'yes' to continue: ").strip().lower() != "yes":
                print("Cancelled.")
                return 1
        print(await remove_account(settings, db, account_id))
        return 0
    except RemovalError as exc:
        print(f"Not removed: {exc}")
        return 1
    finally:
        await db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Remove a Telegram account.")
    parser.add_argument("account_id", type=int)
    parser.add_argument("--yes", action="store_true", help="skip confirmation")
    args = parser.parse_args()
    sys.exit(asyncio.run(_run(args.account_id, args.yes)))


if __name__ == "__main__":
    main()
