"""Entry point: python -m vault.main"""

from __future__ import annotations

import asyncio
import logging
import signal

from vault.accounts import AccountManager
from vault.bot_ui import ControlBot
from vault.config import Settings
from vault.db import Database
from vault.logging_setup import setup_root
from vault.tasks import TaskManager

log = logging.getLogger("vault.main")


async def run() -> None:
    settings = Settings.from_env()
    setup_root(settings.log_dir, settings.log_level)
    log.info("starting Vault Forward Bot")

    db = await Database.connect(settings.database_url)
    accounts = AccountManager(settings, db)
    await accounts.load_all()

    bot = ControlBot(settings, db, accounts)
    tasks = TaskManager(
        settings, db,
        client_for=accounts.get_client,
        label_for=bot._label,
        on_update=bot.on_progress,
    )
    bot.tasks = tasks
    await bot.start()

    restored = await tasks.restore_on_startup(set(accounts.clients))
    if restored:
        log.info("resumed %d interrupted task(s): %s", len(restored), restored)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - Windows
            pass

    bot_done = asyncio.ensure_future(bot.client.run_until_disconnected())
    stop_wait = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({bot_done, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        log.info("shutting down: tasks will resume on next start")
        await tasks.shutdown()
        await bot.stop()
        await accounts.shutdown()
        await db.close()
        log.info("shutdown complete")


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
