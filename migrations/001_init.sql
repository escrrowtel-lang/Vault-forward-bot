-- Initial schema for Vault Forward Bot.
-- Applied once by vault/migrate.py and recorded in schema_migrations.

CREATE TABLE IF NOT EXISTS accounts (
    id            BIGSERIAL PRIMARY KEY,
    label         TEXT        NOT NULL,
    phone         TEXT        NOT NULL UNIQUE,
    session_file  TEXT        NOT NULL,
    telegram_user_id BIGINT,
    is_authorized BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS tasks (
    id                BIGSERIAL PRIMARY KEY,
    account_id        BIGINT      NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    source_ref        TEXT        NOT NULL,
    source_chat_id    BIGINT      NOT NULL,
    source_title      TEXT        NOT NULL,
    destination_ref   TEXT        NOT NULL,
    destination_chat_id BIGINT    NOT NULL,
    destination_title TEXT        NOT NULL,
    mode              TEXT        NOT NULL DEFAULT 'original_forward'
                      CHECK (mode IN ('original_forward')),
    status            TEXT        NOT NULL DEFAULT 'running'
                      CHECK (status IN ('running', 'paused', 'stopped', 'completed', 'failed')),
    total_analyzed    INTEGER     NOT NULL DEFAULT 0,
    total_eligible    INTEGER     NOT NULL DEFAULT 0,
    sent_count        INTEGER     NOT NULL DEFAULT 0,
    failed_count      INTEGER     NOT NULL DEFAULT 0,
    skipped_count     INTEGER     NOT NULL DEFAULT 0,
    last_message_id   BIGINT      NOT NULL DEFAULT 0,
    last_error        TEXT,
    status_chat_id    BIGINT,
    status_message_id BIGINT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at       TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS tasks_account_idx ON tasks(account_id);
CREATE INDEX IF NOT EXISTS tasks_status_idx ON tasks(status);

-- One row per source message per task. The UNIQUE constraint is the
-- duplicate-protection guarantee: a message can never be recorded twice
-- for the same task, even after crashes or restarts.
CREATE TABLE IF NOT EXISTS processed_items (
    id                 BIGSERIAL PRIMARY KEY,
    task_id            BIGINT      NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    source_chat_id     BIGINT      NOT NULL,
    source_message_id  BIGINT      NOT NULL,
    status             TEXT        NOT NULL
                       CHECK (status IN ('pending', 'sent', 'failed', 'skipped', 'needs_review')),
    reason             TEXT,
    destination_message_id BIGINT,
    attempts           INTEGER     NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (task_id, source_chat_id, source_message_id)
);

CREATE INDEX IF NOT EXISTS processed_items_status_idx ON processed_items(task_id, status);
