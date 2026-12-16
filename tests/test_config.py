import pytest

from vault.config import ConfigError, Settings, _parse_admin_ids

REQUIRED = {
    "TG_API_ID": "12345",
    "TG_API_HASH": "hash",
    "BOT_TOKEN": "token",
    "ADMIN_USER_IDS": "111, 222",
    "DATABASE_URL": "postgresql://u:p@localhost/db",
}


@pytest.fixture
def env(monkeypatch, tmp_path):
    for key in list(REQUIRED) + ["MAX_ACCOUNTS", "BATCH_SIZE", "SESSIONS_DIR", "LOG_DIR"]:
        monkeypatch.delenv(key, raising=False)
    for key, value in REQUIRED.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("SESSIONS_DIR", str(tmp_path / "s"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "l"))
    return monkeypatch


def test_loads_valid_settings(env):
    s = Settings.from_env()
    assert s.api_id == 12345
    assert s.admin_user_ids == frozenset({111, 222})
    assert s.max_accounts == 4
    assert s.batch_size == 100


def test_missing_required_variable_fails(env):
    env.delenv("BOT_TOKEN")
    with pytest.raises(ConfigError, match="BOT_TOKEN"):
        Settings.from_env()


def test_max_accounts_capped_at_four(env):
    env.setenv("MAX_ACCOUNTS", "5")
    with pytest.raises(ConfigError, match="MAX_ACCOUNTS"):
        Settings.from_env()


def test_batch_size_capped_at_telegram_limit(env):
    env.setenv("BATCH_SIZE", "101")
    with pytest.raises(ConfigError, match="BATCH_SIZE"):
        Settings.from_env()


def test_admin_ids_reject_non_numeric():
    with pytest.raises(ConfigError):
        _parse_admin_ids("123, abc")
