"""PostgreSQL repository layer (asyncpg)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg


@dataclass
class Account:
    id: int
    label: str
    phone: str
    session_file: str
    telegram_user_id: int | None
    is_authorized: bool


@dataclass
class Task:
    id: int
    account_id: int
    source_ref: str
    source_chat_id: int
    source_title: str
    destination_ref: str
    destination_chat_id: int
    destination_title: str
    mode: str
    status: str
    total_analyzed: int
    total_eligible: int
    sent_count: int
    failed_count: int
    skipped_count: int
    last_message_id: int
    last_error: str | None
    status_chat_id: int | None
    status_message_id: int | None
    created_at: datetime
    finished_at: datetime | None


def _pick(row: asyncpg.Record, cls: type) -> Any:
    """Map a row onto a dataclass, ignoring columns the dataclass does not declare
    (for example updated_at), so SELECT * stays safe as the schema grows."""
    return cls(**{name: row[name] for name in cls.__dataclass_fields__})


def _account(row: asyncpg.Record) -> Account:
    return _pick(row, Account)


def _task(row: asyncpg.Record) -> Task:
    return _pick(row, Task)


class Database:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> "Database":
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10)
        return cls(pool)

    async def close(self) -> None:
        await self.pool.close()

    # ---------- accounts ----------

    async def count_accounts(self) -> int:
        return await self.pool.fetchval("SELECT count(*) FROM accounts")

    async def create_account(self, label: str, phone: str, session_file: str) -> Account:
        row = await self.pool.fetchrow(
            """
            INSERT INTO accounts (label, phone, session_file)
            VALUES ($1, $2, $3)
            RETURNING id, label, phone, session_file, telegram_user_id, is_authorized
            """,
            label, phone, session_file,
        )
        return _account(row)

    async def mark_account_authorized(self, account_id: int, telegram_user_id: int) -> None:
        await self.pool.execute(
            "UPDATE accounts SET is_authorized = TRUE, telegram_user_id = $2 WHERE id = $1",
            account_id, telegram_user_id,
        )

    async def get_account(self, account_id: int) -> Account | None:
        row = await self.pool.fetchrow(
            "SELECT id, label, phone, session_file, telegram_user_id, is_authorized "
            "FROM accounts WHERE id = $1",
            account_id,
        )
        return _account(row) if row else None

    async def list_accounts(self) -> list[Account]:
        rows = await self.pool.fetch(
            "SELECT id, label, phone, session_file, telegram_user_id, is_authorized "
            "FROM accounts ORDER BY id"
        )
        return [_account(r) for r in rows]

    async def delete_account(self, account_id: int) -> None:
        await self.pool.execute("DELETE FROM accounts WHERE id = $1", account_id)

    # ---------- bot admins ----------

    async def list_bot_admins(self) -> list[int]:
        rows = await self.pool.fetch("SELECT user_id FROM bot_admins ORDER BY user_id")
        return [r["user_id"] for r in rows]

    async def add_bot_admin(self, user_id: int, added_by: int) -> None:
        await self.pool.execute(
            "INSERT INTO bot_admins (user_id, added_by) VALUES ($1, $2) "
            "ON CONFLICT (user_id) DO NOTHING",
            user_id, added_by,
        )

    async def remove_bot_admin(self, user_id: int) -> bool:
        result = await self.pool.execute("DELETE FROM bot_admins WHERE user_id = $1", user_id)
        return result.endswith(" 1")

    # ---------- tasks ----------

    async def create_task(
        self,
        account_id: int,
        source_ref: str,
        source_chat_id: int,
        source_title: str,
        destination_ref: str,
        destination_chat_id: int,
        destination_title: str,
        total_analyzed: int,
        total_eligible: int,
        status_chat_id: int | None,
        status_message_id: int | None,
    ) -> Task:
        row = await self.pool.fetchrow(
            """
            INSERT INTO tasks (
                account_id, source_ref, source_chat_id, source_title,
                destination_ref, destination_chat_id, destination_title,
                total_analyzed, total_eligible, status_chat_id, status_message_id
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
            RETURNING *
            """,
            account_id, source_ref, source_chat_id, source_title,
            destination_ref, destination_chat_id, destination_title,
            total_analyzed, total_eligible, status_chat_id, status_message_id,
        )
        return _task(row)

    async def get_task(self, task_id: int) -> Task | None:
        row = await self.pool.fetchrow("SELECT * FROM tasks WHERE id = $1", task_id)
        return _task(row) if row else None

    async def list_tasks(self, account_id: int | None = None, statuses: Iterable[str] | None = None,
                         limit: int = 20) -> list[Task]:
        clauses, args = [], []
        if account_id is not None:
            args.append(account_id)
            clauses.append(f"account_id = ${len(args)}")
        if statuses is not None:
            args.append(list(statuses))
            clauses.append(f"status = ANY(${len(args)})")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(limit)
        rows = await self.pool.fetch(
            f"SELECT * FROM tasks {where} ORDER BY id DESC LIMIT ${len(args)}", *args
        )
        return [_task(r) for r in rows]

    async def set_task_status(self, task_id: int, status: str, last_error: str | None = None) -> None:
        finished = status in ("completed", "failed", "stopped")
        await self.pool.execute(
            """
            UPDATE tasks
               SET status = $2,
                   last_error = COALESCE($3, last_error),
                   updated_at = now(),
                   finished_at = CASE WHEN $4 THEN now() ELSE finished_at END
             WHERE id = $1
            """,
            task_id, status, last_error, finished,
        )

    async def set_status_message(self, task_id: int, chat_id: int, message_id: int) -> None:
        await self.pool.execute(
            "UPDATE tasks SET status_chat_id = $2, status_message_id = $3 WHERE id = $1",
            task_id, chat_id, message_id,
        )

    async def update_task_progress(self, task_id: int, last_message_id: int, sent: int,
                                   failed: int, skipped: int) -> None:
        await self.pool.execute(
            """
            UPDATE tasks
               SET last_message_id = $2, sent_count = $3, failed_count = $4,
                   skipped_count = $5, updated_at = now()
             WHERE id = $1
            """,
            task_id, last_message_id, sent, failed, skipped,
        )

    async def get_task_counts(self, task_id: int) -> dict[str, int]:
        rows = await self.pool.fetch(
            "SELECT status, count(*) AS n FROM processed_items WHERE task_id = $1 GROUP BY status",
            task_id,
        )
        return {r["status"]: r["n"] for r in rows}

    # ---------- processed items (duplicate protection) ----------

    async def already_recorded_ids(self, task_id: int, source_chat_id: int,
                                   message_ids: Iterable[int]) -> set[int]:
        """IDs that already have any outcome recorded for this task. Such messages
        are never attempted again, which keeps delivery unique across restarts."""
        rows = await self.pool.fetch(
            """
            SELECT source_message_id FROM processed_items
             WHERE task_id = $1 AND source_chat_id = $2
               AND source_message_id = ANY($3::bigint[])
            """,
            task_id, source_chat_id, list(message_ids),
        )
        return {r["source_message_id"] for r in rows}

    async def mark_pending(self, task_id: int, source_chat_id: int,
                           message_ids: Iterable[int]) -> None:
        """Reserve IDs before sending. Duplicate reservations are ignored."""
        await self.pool.executemany(
            """
            INSERT INTO processed_items (task_id, source_chat_id, source_message_id, status, attempts)
            VALUES ($1, $2, $3, 'pending', 0)
            ON CONFLICT (task_id, source_chat_id, source_message_id) DO NOTHING
            """,
            [(task_id, source_chat_id, mid) for mid in message_ids],
        )

    async def mark_result(self, task_id: int, source_chat_id: int, message_id: int, status: str,
                          reason: str | None = None,
                          destination_message_id: int | None = None) -> None:
        await self.pool.execute(
            """
            INSERT INTO processed_items (
                task_id, source_chat_id, source_message_id, status, reason,
                destination_message_id, attempts
            ) VALUES ($1,$2,$3,$4,$5,$6,1)
            ON CONFLICT (task_id, source_chat_id, source_message_id) DO UPDATE
               SET status = EXCLUDED.status,
                   reason = EXCLUDED.reason,
                   destination_message_id = COALESCE(EXCLUDED.destination_message_id,
                                                     processed_items.destination_message_id),
                   attempts = processed_items.attempts + 1,
                   updated_at = now()
            """,
            task_id, source_chat_id, message_id, status, reason, destination_message_id,
        )

    async def mark_interrupted_as_review(self, task_id: int) -> list[int]:
        """Pending rows left by a crash are ambiguous: the send may or may not have
        happened. They are flagged for manual review and never re-sent automatically,
        which prevents duplicate delivery after an interruption."""
        rows = await self.pool.fetch(
            """
            UPDATE processed_items
               SET status = 'needs_review',
                   reason = 'interrupted during send; not re-sent automatically',
                   updated_at = now()
             WHERE task_id = $1 AND status = 'pending'
            RETURNING source_message_id
            """,
            task_id,
        )
        return [r["source_message_id"] for r in rows]

    # ---------- statistics ----------

    async def account_stats(self, account_id: int) -> dict[str, Any]:
        row = await self.pool.fetchrow(
            """
            SELECT count(*) AS tasks,
                   count(*) FILTER (WHERE status = 'completed') AS completed,
                   count(*) FILTER (WHERE status = 'running') AS running,
                   COALESCE(sum(sent_count), 0) AS sent,
                   COALESCE(sum(failed_count), 0) AS failed,
                   COALESCE(sum(skipped_count), 0) AS skipped
              FROM tasks WHERE account_id = $1
            """,
            account_id,
        )
        return dict(row)
