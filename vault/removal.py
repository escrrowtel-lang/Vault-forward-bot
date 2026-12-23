"""Remove a Telegram account: its session files and its database row.

Shared by the control bot (/removeaccount) and the VPS command line
(python -m vault.remove_account), so both behave the same way.

Removing an account also deletes its task history (tasks and processed_items
cascade). Accounts with a running or paused task are refused.
"""

from __future__ import annotations

from vault.config import Settings
from vault.db import Database


class RemovalError(RuntimeError):
    pass


async def remove_account(settings: Settings, db: Database, account_id: int) -> str:
    account = await db.get_account(account_id)
    if account is None:
        raise RemovalError(f"No account with id {account_id}.")

    active = await db.list_tasks(account_id=account_id, statuses=["running", "paused"], limit=1)
    if active:
        raise RemovalError(
            f"Account {account_id} has a running or paused task. Stop it first."
        )

    await db.delete_account(account_id)

    removed_files = 0
    for path in settings.sessions_dir.glob(f"account_{account_id}.session*"):
        path.unlink(missing_ok=True)
        removed_files += 1
    return f"Removed account {account_id} ({account.label}). Deleted {removed_files} session file(s)."
