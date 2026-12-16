"""Per-account and per-task log files, plus a console handler."""

from __future__ import annotations

import logging
from pathlib import Path

_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_configured_files: set[str] = set()


def setup_root(log_dir: Path, level: str = "INFO") -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("vault")
    root.setLevel(level)
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
               for h in root.handlers):
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter(_FORMAT))
        root.addHandler(console)
    root.propagate = False


def _attach_file(logger_name: str, path: Path, log_dir_level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger(logger_name)
    logger.setLevel(log_dir_level)
    key = str(path)
    if key not in _configured_files:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(logging.Formatter(_FORMAT))
        logger.addHandler(handler)
        _configured_files.add(key)
    return logger


def account_logger(log_dir: Path, account_id: int) -> logging.Logger:
    """Logger writing to logs/accounts/account_<id>.log and the console."""
    logger = _attach_file(
        f"vault.account.{account_id}",
        log_dir / "accounts" / f"account_{account_id}.log",
    )
    return logger


def task_logger(log_dir: Path, task_id: int, account_id: int) -> logging.Logger:
    """Logger writing to logs/tasks/task_<id>.log and the owning account's log."""
    logger = _attach_file(
        f"vault.task.{task_id}",
        log_dir / "tasks" / f"task_{task_id}.log",
    )
    parent = account_logger(log_dir, account_id)
    # Propagate task events into the account log as well, without duplicating
    # handlers on the root logger.
    logger.parent = parent
    return logger
