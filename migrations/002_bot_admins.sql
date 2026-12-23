-- Extra control-panel admins added at runtime with /addadmin.
-- The owners in ADMIN_USER_IDS are always admins and cannot be removed here.

CREATE TABLE IF NOT EXISTS bot_admins (
    user_id     BIGINT      PRIMARY KEY,
    added_by    BIGINT      NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
