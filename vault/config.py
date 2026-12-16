"""Environment-based configuration. Standard library only so it is easy to test."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # Optional: load a local .env file when python-dotenv is installed.
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

MAX_ACCOUNTS_HARD_LIMIT = 4
TELEGRAM_MAX_IDS_PER_CALL = 100


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def _parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.lstrip("-").isdigit():
            raise ConfigError(f"ADMIN_USER_IDS contains a non-numeric value: {part!r}")
        ids.add(int(part))
    return frozenset(ids)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str
    bot_token: str
    admin_user_ids: frozenset[int]
    database_url: str
    sessions_dir: Path
    log_dir: Path
    max_accounts: int = 4
    batch_size: int = 100
    delay_between_batches: float = 2.0
    progress_update_interval: float = 10.0
    max_retries_per_batch: int = 5
    log_level: str = "INFO"
    extra: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Settings":
        def required(name: str) -> str:
            value = os.getenv(name, "").strip()
            if not value:
                raise ConfigError(f"Missing required environment variable: {name}")
            return value

        max_accounts = _env_int("MAX_ACCOUNTS", 4)
        if not 1 <= max_accounts <= MAX_ACCOUNTS_HARD_LIMIT:
            raise ConfigError(f"MAX_ACCOUNTS must be between 1 and {MAX_ACCOUNTS_HARD_LIMIT}")

        batch_size = _env_int("BATCH_SIZE", TELEGRAM_MAX_IDS_PER_CALL)
        if not 1 <= batch_size <= TELEGRAM_MAX_IDS_PER_CALL:
            raise ConfigError(f"BATCH_SIZE must be between 1 and {TELEGRAM_MAX_IDS_PER_CALL}")

        return cls(
            api_id=_env_int("TG_API_ID", 0) or _missing("TG_API_ID"),
            api_hash=required("TG_API_HASH"),
            bot_token=required("BOT_TOKEN"),
            admin_user_ids=_parse_admin_ids(required("ADMIN_USER_IDS")),
            database_url=required("DATABASE_URL"),
            sessions_dir=Path(os.getenv("SESSIONS_DIR", "data/sessions")),
            log_dir=Path(os.getenv("LOG_DIR", "logs")),
            max_accounts=max_accounts,
            batch_size=batch_size,
            delay_between_batches=_env_float("DELAY_BETWEEN_BATCHES", 2.0),
            progress_update_interval=_env_float("PROGRESS_UPDATE_INTERVAL", 10.0),
            max_retries_per_batch=_env_int("MAX_RETRIES_PER_BATCH", 5),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        )


def _missing(name: str) -> int:
    raise ConfigError(f"Missing required environment variable: {name}")
