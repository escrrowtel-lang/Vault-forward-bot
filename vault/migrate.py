"""Apply SQL migrations in order, recording each in schema_migrations.

Usage:  python -m vault.migrate
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import asyncpg

from vault.config import Settings

log = logging.getLogger("vault.migrate")
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[tuple[str, str]]:
    """Return (name, sql) pairs sorted by filename."""
    files = sorted(directory.glob("*.sql"))
    return [(f.name, f.read_text(encoding="utf-8")) for f in files]


async def apply_migrations(database_url: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    conn = await asyncpg.connect(database_url)
    applied_now: list[str] = []
    try:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                name       TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        done = {row["name"] for row in await conn.fetch("SELECT name FROM schema_migrations")}
        for name, sql in discover_migrations(directory):
            if name in done:
                continue
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
            applied_now.append(name)
            log.info("applied migration %s", name)
    finally:
        await conn.close()
    return applied_now


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings.from_env()
    applied = asyncio.run(apply_migrations(settings.database_url))
    print(f"Migrations applied: {', '.join(applied) if applied else 'none (up to date)'}")


if __name__ == "__main__":
    main()
