-- MyAPI SQLite schema.
-- Times are Unix seconds. Money is stored as integer "quota":
--   quota_per_unit (default 1,000,000) quota == 1 CNY.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS options (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name  TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL DEFAULT '',
    role          INTEGER NOT NULL DEFAULT 1,       -- 100 = administrator, 1 = member
    status        INTEGER NOT NULL DEFAULT 1,       -- 1 = enabled, 2 = disabled
    group_name    TEXT NOT NULL DEFAULT 'default',
    quota         INTEGER NOT NULL DEFAULT 0,
    used_quota    INTEGER NOT NULL DEFAULT 0,
    email         TEXT NOT NULL DEFAULT '',
    note          TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL,
    last_login_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_users_group ON users(group_name);
CREATE INDEX IF NOT EXISTS idx_users_role_status ON users(role, status);

CREATE TABLE IF NOT EXISTS tokens (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id              INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    key                  TEXT NOT NULL UNIQUE,
    name                 TEXT NOT NULL DEFAULT '',
    status               INTEGER NOT NULL DEFAULT 1,  -- 1 = enabled, 2 = disabled
    allow_ips            TEXT NOT NULL DEFAULT '',
    model_limits_enabled INTEGER NOT NULL DEFAULT 0,
    model_limits         TEXT NOT NULL DEFAULT '',
    group_name           TEXT NOT NULL DEFAULT 'default',
    unlimited_quota      INTEGER NOT NULL DEFAULT 1,
    remain_quota         INTEGER NOT NULL DEFAULT 0,
    used_quota           INTEGER NOT NULL DEFAULT 0,
    expires_at           INTEGER NOT NULL DEFAULT 0,  -- 0 = never
    auto_disabled        INTEGER NOT NULL DEFAULT 0,  -- disabled by a budget mod
    created_at           INTEGER NOT NULL,
    updated_at           INTEGER NOT NULL,
    accessed_at          INTEGER
);

CREATE INDEX IF NOT EXISTS idx_tokens_user ON tokens(user_id);
CREATE INDEX IF NOT EXISTS idx_tokens_status ON tokens(status);
CREATE INDEX IF NOT EXISTS idx_tokens_updated ON tokens(updated_at);

CREATE TABLE IF NOT EXISTS channels (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL UNIQUE,
    provider            TEXT NOT NULL DEFAULT 'generic-openai',
    base_url            TEXT NOT NULL DEFAULT '',
    key                 TEXT NOT NULL DEFAULT '',
    models              TEXT NOT NULL DEFAULT '',      -- comma-separated public model names
    model_mapping       TEXT NOT NULL DEFAULT '{}',    -- JSON: public -> upstream model
    priority            INTEGER NOT NULL DEFAULT 0,
    weight              INTEGER NOT NULL DEFAULT 0,
    status              INTEGER NOT NULL DEFAULT 1,    -- 1 = enabled, 2 = disabled
    auto_ban            INTEGER NOT NULL DEFAULT 0,
    failure_count       INTEGER NOT NULL DEFAULT 0,
    auto_banned_until   INTEGER NOT NULL DEFAULT 0,    -- epoch seconds; 0 = not banned
    config              TEXT NOT NULL DEFAULT '{}',    -- provider-specific settings
    last_error          TEXT NOT NULL DEFAULT '',
    last_used_at        INTEGER,
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_channels_status_priority ON channels(status, priority);

CREATE TABLE IF NOT EXISTS models (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    model_name   TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    description  TEXT NOT NULL DEFAULT '',
    enabled      INTEGER NOT NULL DEFAULT 1,
    visible      INTEGER NOT NULL DEFAULT 1,
    created_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS subscription_plans (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    amount_total INTEGER NOT NULL,
    reset_period TEXT NOT NULL DEFAULT 'day',
    price_cents  INTEGER NOT NULL DEFAULT 0,
    description  TEXT NOT NULL DEFAULT '',
    enabled      INTEGER NOT NULL DEFAULT 1,
    created_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS user_subscriptions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    plan_id           INTEGER REFERENCES subscription_plans(id) ON DELETE SET NULL,
    amount_total      INTEGER NOT NULL,
    amount_used       INTEGER NOT NULL DEFAULT 0,
    quota_reset_period TEXT NOT NULL DEFAULT 'day',
    status            INTEGER NOT NULL DEFAULT 1,
    start_time        INTEGER NOT NULL,
    end_time          INTEGER NOT NULL DEFAULT 0,       -- 0 = no end
    last_reset_at     INTEGER NOT NULL DEFAULT 0,
    next_reset_at     INTEGER NOT NULL DEFAULT 0,
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_subs_user_status ON user_subscriptions(user_id, status);

-- v1.4.5: flexible usage budgets.  A rule is either a per-member cap
-- (scope='member', user_id=member id) or a site-wide total cap
-- (scope='global', user_id=0), for one of three periods:
--   '5h' = rolling last 5 hours, '1d' = local natural day, '1m' = local natural month.
-- amount_quota is in billing quota units (same as logs.quota); reset_at is an
-- optional admin "reset usage" marker (effective window start = max(natural
-- window start, reset_at)).  Legacy user_subscriptions remain as a fallback for
-- rows/members without flexible rules; see myapi/budgets.py.
CREATE TABLE IF NOT EXISTS budget_rules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL DEFAULT 'member',      -- member | global
    user_id      INTEGER NOT NULL DEFAULT 0,          -- member user id; 0 for global
    period       TEXT NOT NULL,                       -- 5h | 1d | 1m
    amount_quota INTEGER NOT NULL DEFAULT 0,          -- cap in quota units
    reset_at     INTEGER NOT NULL DEFAULT 0,          -- manual usage-reset marker
    created_at   INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL,
    UNIQUE(scope, user_id, period)
);
CREATE INDEX IF NOT EXISTS idx_budget_rules_scope ON budget_rules(scope, user_id);

CREATE TABLE IF NOT EXISTS logs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id              INTEGER NOT NULL,
    token_id             INTEGER,
    channel_id           INTEGER,
    model_name           TEXT NOT NULL DEFAULT '',
    upstream_model       TEXT NOT NULL DEFAULT '',
    prompt_tokens        INTEGER NOT NULL DEFAULT 0,
    completion_tokens    INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens    INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    quota                INTEGER NOT NULL DEFAULT 0,
    use_time             REAL NOT NULL DEFAULT 0,      -- seconds
    first_token_ms       INTEGER,                      -- milliseconds
    status               INTEGER NOT NULL DEFAULT 1,   -- 1 = success, 0 = failed
    error_code           TEXT NOT NULL DEFAULT '',
    error_message        TEXT NOT NULL DEFAULT '',
    endpoint             TEXT NOT NULL DEFAULT '',
    stream               INTEGER NOT NULL DEFAULT 0,
    tier                 TEXT NOT NULL DEFAULT '',
    request_id           TEXT NOT NULL DEFAULT '',
    other                TEXT NOT NULL DEFAULT '{}',
    legacy_id            INTEGER UNIQUE,               -- original legacy gateway log id, idempotent import
    created_at           INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_logs_created ON logs(created_at);
CREATE INDEX IF NOT EXISTS idx_logs_user_created ON logs(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_token_created ON logs(token_id, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_channel_created ON logs(channel_id, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_model_created ON logs(model_name, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_status_created ON logs(status, created_at);
-- v1.4.4: model-card 近期性能 samples the latest successful streaming calls per
-- model (falling back to non-stream).  Without this composite index the planner
-- picks idx_logs_status_created and walks every successful log row for models
-- with no/low streaming traffic (measured ~15-25 ms per such model on 90k
-- rows); (model_name, status, stream, created_at, id) turns both probes into
-- tiny index range scans (~0.1 ms in total, verified on a production-sized
-- copy).  Created automatically on existing databases by init_schema().
CREATE INDEX IF NOT EXISTS idx_logs_model_status_stream_created ON logs(
    model_name, status, stream, created_at, id
);
-- Covering indexes for the admin analytics on large imported histories
-- (e.g. 88k legacy gateway logs / 190 MB DB on a Celeron deployment host).  Without these every
-- dashboard aggregate table-scans all log rows (including the large `other`
-- JSON) and the dashboard can take tens of seconds on HDD storage.  They also
-- make logs summary/filter queries index-only; relay writes keep their small
-- existing indexes for lookups.
CREATE INDEX IF NOT EXISTS idx_logs_analytics ON logs(
    created_at, user_id, token_id, channel_id, model_name, status, quota,
    prompt_tokens, completion_tokens, cache_read_tokens, use_time, first_token_ms
);
CREATE INDEX IF NOT EXISTS idx_logs_user_analytics ON logs(
    user_id, created_at, token_id, channel_id, model_name, status, quota,
    prompt_tokens, completion_tokens, cache_read_tokens, use_time, first_token_ms
);

-- In-flight budget holds (relay P0 TOCTOU fix). A row reserves `amount` quota
-- for a user while one upstream request is in flight; it is deleted after the
-- actual charge is written to logs/subscription, or expires by TTL if the
-- process dies. amount_used itself only ever reflects actual settled charges.
CREATE TABLE IF NOT EXISTS quota_reservations (
    request_id  TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    amount      INTEGER NOT NULL,
    bound       INTEGER NOT NULL DEFAULT 0,
    expires_at  INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quota_reservations_user ON quota_reservations(user_id, expires_at);
CREATE INDEX IF NOT EXISTS idx_quota_reservations_expires ON quota_reservations(expires_at);

CREATE TABLE IF NOT EXISTS audit_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id    INTEGER,
    actor_name  TEXT NOT NULL DEFAULT '',
    action      TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT '',
    target_id   TEXT NOT NULL DEFAULT '',
    summary     TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '{}',
    ip          TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at);

CREATE TABLE IF NOT EXISTS mods (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    description     TEXT NOT NULL DEFAULT '',
    kind            TEXT NOT NULL DEFAULT 'declarative',  -- declarative | javascript | builtin
    enabled         INTEGER NOT NULL DEFAULT 1,
    priority        INTEGER NOT NULL DEFAULT 100,
    trigger         TEXT NOT NULL DEFAULT 'request',      -- request | schedule | both
    schedule_every  INTEGER NOT NULL DEFAULT 0,           -- seconds; 0 = use cron or manual only
    cron_expr       TEXT NOT NULL DEFAULT '',
    scope           TEXT NOT NULL DEFAULT 'request',      -- request | tokens | channels | subscriptions
    when_json       TEXT NOT NULL DEFAULT '{}',
    then_json       TEXT NOT NULL DEFAULT '[]',
    script          TEXT NOT NULL DEFAULT '',
    config_json     TEXT NOT NULL DEFAULT '{}',
    builtin_key     TEXT NOT NULL DEFAULT '',
    last_run_at     INTEGER,
    last_status     TEXT NOT NULL DEFAULT '',
    last_message    TEXT NOT NULL DEFAULT '',
    last_duration_ms INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mods_enabled ON mods(enabled, priority);

CREATE TABLE IF NOT EXISTS mod_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mod_id      INTEGER NOT NULL,
    trigger     TEXT NOT NULL DEFAULT 'request',
    status      TEXT NOT NULL DEFAULT 'ok',               -- ok | skipped | error
    summary     TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '{}',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mod_runs_mod_created ON mod_runs(mod_id, created_at);
CREATE INDEX IF NOT EXISTS idx_mod_runs_created ON mod_runs(created_at);

-- Tombstones for hard-deleted employees / API keys / channels.
-- Deleting an entity removes the real row (credentials stop working at once,
-- unique names/keys are freed for reuse, ON DELETE CASCADE still runs) and
-- only stores a display snapshot here.  Historical usage records resolve the
-- missing id through this table to show "名称（已删除）" instead of a blank or
-- a bare numeric id.  `extra` holds the original username (employee), the
-- masked API key (token) or the provider (channel); no usable secret is kept.
-- `parent_id` is the owner employee id for tokens (0 otherwise).
CREATE TABLE IF NOT EXISTS deleted_entities (
    entity_type TEXT NOT NULL,          -- employee | token | channel
    entity_id   INTEGER NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    extra       TEXT NOT NULL DEFAULT '',
    parent_id   INTEGER NOT NULL DEFAULT 0,
    deleted_at  INTEGER NOT NULL DEFAULT 0,
    deleted_by  INTEGER,
    PRIMARY KEY (entity_type, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_deleted_entities_type ON deleted_entities(entity_type, deleted_at);

PRAGMA user_version = 1;
